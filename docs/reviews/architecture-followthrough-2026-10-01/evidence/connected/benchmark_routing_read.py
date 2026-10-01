"""Measure the optional narrow read, not an implemented endpoint optimization.

Temporary real SQLite, current repository hydration, identical visibility
predicate, interleaved warm reads and fresh sessions. Does not measure HTTP,
artifact authorization, Git/filesystem resolution, blob hashing or production
request frequency. Run while the checkout is stable; stdout is JSON evidence.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import statistics
import tempfile
import time

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
import yaml

from orchestrator.db import RunModel, RunRepository, create_engine, create_session_factory, init_db
from orchestrator.db.retirement_policy import operational_run_predicate


class RoutingValue(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    repo_name: str
    worktree_path: str | None


async def main() -> None:
    records = []
    with tempfile.TemporaryDirectory(prefix="architecture-routing-read-", dir="/private/tmp") as raw:
        engine = create_engine(Path(raw) / "probe.db")
        await init_db(engine)
        sessions = create_session_factory(engine)
        try:
            for source in (
                Path("tests/fixtures/routines/valid_simple.yaml"),
                Path("tests/fixtures/routines/valid_complete.yaml"),
            ):
                content = source.read_bytes()
                embedded = yaml.safe_load(content)
                run_id = source.stem
                now = datetime.now(UTC)
                async with sessions() as session:
                    session.add(RunModel(
                        id=run_id, repo_name="probe", status="draft", execution_mode="graph",
                        routine_embedded=embedded, worktree_path="/private/tmp/probe-worktree",
                        created_at=now, updated_at=now,
                    ))
                    await session.commit()
                measurements: dict[str, list[float]] = {"full": [], "narrow": []}
                for iteration in range(220):
                    for mode in (("full", "narrow") if iteration % 2 == 0 else ("narrow", "full")):
                        async with sessions() as session:
                            start = time.perf_counter_ns()
                            if mode == "full":
                                run = await RunRepository(session).get(run_id)
                                value = RoutingValue(id=run.id, repo_name=run.repo_name, worktree_path=run.worktree_path)
                            else:
                                narrow_query = select(RunModel.id, RunModel.repo_name, RunModel.worktree_path).where(
                                    operational_run_predicate(), RunModel.id == run_id,
                                )
                                row = (await session.execute(narrow_query)).mappings().one()
                                value = RoutingValue.model_validate(dict(row))
                            elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000
                            assert value.id == run_id and value.repo_name == "probe"
                            if iteration >= 20:
                                measurements[mode].append(elapsed_ms)
                medians = {mode: statistics.median(values) for mode, values in measurements.items()}
                records.append({
                    "fixture": str(source), "fixture_sha256": hashlib.sha256(content).hexdigest(),
                    "embedded_json_bytes": len(json.dumps(embedded).encode()),
                    "samples_per_mode": 200, "warmup_per_mode": 20,
                    "median_ms": medians,
                    "p95_ms": {mode: sorted(values)[189] for mode, values in measurements.items()},
                    "median_saved_ms": medians["full"] - medians["narrow"],
                    "median_fraction_saved": 1 - medians["narrow"] / medians["full"],
                })
        finally:
            await engine.dispose()
    print(json.dumps({
        "method": __doc__, "implemented_change": False, "rows": records,
        "sql_queries_per_read": {"full": 1, "narrow": 1},
        "selected_columns": {"full": len(RunModel.__table__.columns), "narrow": 3},
        "source_sha256": {
            name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
            for name in ("src/orchestrator/db/access/repositories.py", "src/orchestrator/db/orm/models.py")
        },
    }, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
