"""Current journal recovery through the maintained restore product command."""

import json
import subprocess
import sys
from importlib import import_module
from pathlib import Path

from sqlalchemy import text

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.workflow import RunCreated


def _write_fixture_jsonl(path: Path) -> None:
    event = RunCreated(run_id="draft", repo_name="repo", timestamp="2026-10-27T10:00:00Z")
    path.write_text(
        json.dumps(
            {
                "format_version": 1,
                "position": 1,
                "aggregate_id": event.run_id,
                "event_type": event.event_type,
                "timestamp": event.timestamp.isoformat(),
                "payload": event.model_dump(mode="json"),
            }
        )
        + "\n"
    )


async def test_restore_script_restores_current_graph_draft_and_restarts(tmp_path: Path) -> None:
    module = import_module("scripts.restore_from_journal")
    journal = tmp_path / "history.jsonl"
    _write_fixture_jsonl(journal)
    db_path = tmp_path / "orchestrator.db"
    await module.restore_from_journal(db_path=db_path, journal_path=journal)
    # The same supported store opens again; no old-format adoption is required.
    engine = create_engine(db_path)
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 1
            assert (await session.execute(text("SELECT id, status FROM runs"))).one() == (
                "draft",
                "draft",
            )
    finally:
        await engine.dispose()


def test_standalone_database_initialization_supports_later_graph_seeding(tmp_path: Path) -> None:
    script = """
import asyncio
import sys
from pathlib import Path
from sqlalchemy import text
from orchestrator.db import create_engine, create_session_factory, init_db

async def main():
    engine = create_engine(Path(sys.argv[1]))
    try:
        # This is deliberately before importing graph_runtime or runners.
        await init_db(engine)
        from orchestrator.config import RoutineConfig
        from orchestrator.graph import FakeClock, SequentialIdGenerator
        from orchestrator.graph_runtime import seed_run
        factory = create_session_factory(engine)
        result = await seed_run(
            factory, RoutineConfig(id="graph", name="Graph", steps=[]),
            run_id="standalone", clock=FakeClock(), id_gen=SequentialIdGenerator(),
        )
        assert result.projection_position > 0
        async with factory() as session:
            assert await session.scalar(text("SELECT COUNT(*) FROM agent_configs")) == 3
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) > 0
        await init_db(engine)
        print("standalone graph seed and reopen succeeded")
    finally:
        await engine.dispose()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "standalone.db")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "standalone graph seed and reopen succeeded" in result.stdout
