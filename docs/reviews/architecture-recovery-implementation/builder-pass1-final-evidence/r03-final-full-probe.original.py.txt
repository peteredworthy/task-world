from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import resource
import shutil
import subprocess
import sys
import time
from pathlib import Path
from sqlalchemy import text
from orchestrator.db import (
    ProjectionRegistry,
    RunStateProjector,
    bootstrap_from_jsonl,
    create_engine,
    create_session_factory,
    discover_journal_segments,
    init_db,
)


class ProbeStorageCapacityError(RuntimeError):
    pass


async def main(existing_journal=None):
    root = Path("/private/tmp/architecture-recovery-r03-full-" + str(int(time.time())))
    root.mkdir()
    source = Path.cwd() / "src"
    frozen = root / "source"
    shutil.copytree(source, frozen, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    digests = {
        str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in source.rglob("*.py")
    }
    (root / "source-digests.json").write_text(json.dumps(digests, indent=2))
    # Start a new interpreter so every orchestrator import comes from frozen source.
    child = subprocess.run(
        [sys.executable, __file__, str(root)]
        + ([str(existing_journal)] if existing_journal else []),
        env={**__import__("os").environ, "PYTHONPATH": str(frozen)},
    )
    print("probe_root=" + str(root), flush=True)
    raise SystemExit(child.returncode)


async def restore(root, existing_journal=None):
    original = (
        (existing_journal / "history.jsonl")
        if existing_journal
        else Path("/Users/peter/code/task-world/.orchestrator/state/history.jsonl")
    )
    paths = [segment.path for segment in discover_journal_segments(original)] + [original]
    journal_dir = root / "journal"
    journal_dir.mkdir()
    manifest = []
    for index, path in enumerate(paths):
        copied = journal_dir / path.name
        subprocess.run(["cp", "-c", str(path), str(copied)], check=True)
        digest = hashlib.sha256()
        largest_line = 0
        with copied.open("rb") as stream:
            for line in stream:
                digest.update(line)
                largest_line = max(largest_line, len(line))
        manifest.append(
            {
                "name": path.name,
                "bytes": copied.stat().st_size,
                "sha256": digest.hexdigest(),
                "largest_record_bytes": largest_line,
            }
        )
        print(
            json.dumps(
                {
                    "phase": "clone_hash",
                    "completed": index + 1,
                    "total": len(paths),
                    "bytes": manifest[-1]["bytes"],
                }
            ),
            flush=True,
        )
    (root / "corpus-manifest.json").write_text(json.dumps(manifest, indent=2))
    engine = create_engine(str(root / "restored.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    # Whole-process RSS measured; Python tracing disabled for full throughput.
    started = time.monotonic()
    peak_used = 0
    done = asyncio.Event()
    async with factory() as session:

        async def monitor():
            nonlocal peak_used
            while not done.is_set():
                free = shutil.disk_usage(root).free
                rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                peak_used = max(peak_used, rss)
                print(
                    json.dumps(
                        {
                            "phase": "restore",
                            "elapsed_seconds": round(time.monotonic() - started, 1),
                            "rss_peak_bytes": rss,
                            "free_bytes": free,
                            "python_peak_bytes": None,
                        }
                    ),
                    flush=True,
                )
                if free < 8 * 1024**3:
                    connection = await session.connection()
                    raw = await connection.get_raw_connection()
                    await raw.driver_connection.interrupt()
                    raise ProbeStorageCapacityError("Disposable restore stopped at 8GiB free floor")
                try:
                    await asyncio.wait_for(done.wait(), timeout=30)
                except TimeoutError:
                    pass

        async def rebuild():
            try:
                await bootstrap_from_jsonl(session, journal_dir / "history.jsonl", registry)
                await session.commit()
            finally:
                done.set()

        async with asyncio.TaskGroup() as group:
            group.create_task(monitor())
            group.create_task(rebuild())
        counts = (
            await session.execute(
                text("SELECT COUNT(*), MIN(position), MAX(position) FROM events_v2")
            )
        ).one()
        dispositions = (
            await session.execute(
                text("SELECT runner_type, status, COUNT(*) FROM runs GROUP BY runner_type, status")
            )
        ).all()
        retired = (
            await session.execute(
                text(
                    "SELECT id, status, runner_type FROM runs WHERE runner_type IN ('retired', 'claude_sdk') ORDER BY id"
                )
            )
        ).all()
        result = {
            "corpus_files": len(manifest),
            "corpus_bytes": sum(item["bytes"] for item in manifest),
            "canonical_events": list(counts),
            "run_dispositions": [list(row) for row in dispositions],
            "retired_runs": [list(row) for row in retired],
            "rss_peak_bytes": peak_used,
            "python_peak_bytes": None,
            "largest_record_bytes": max(item["largest_record_bytes"] for item in manifest),
            "batch_source_byte_limit": 1048576,
            "orm_replay_events_per_batch": 1,
            "elapsed_seconds": time.monotonic() - started,
            "status": "restored-policy-unchanged",
        }
        (root / "result.json").write_text(json.dumps(result, indent=2))
        print(json.dumps(result), flush=True)
    await engine.dispose()


logging.basicConfig(level=logging.WARNING)
if len(sys.argv) == 1:
    asyncio.run(main())
elif sys.argv[1] == "--reuse":
    asyncio.run(main(Path(sys.argv[2])))
else:
    asyncio.run(restore(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None))
