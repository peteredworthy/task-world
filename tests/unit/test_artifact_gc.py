import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from pydantic import BaseModel

from orchestrator.artifacts import (
    ArtifactGarbageCollectionError,
    ArtifactRootLock,
    FilesystemArtifactStore,
    StoredArtifactRef,
)
from orchestrator.artifacts.gc import (
    ArtifactGarbageCollector,
    collect_artifact_refs,
    sweep_artifacts,
)
from orchestrator.graph import Actor, ActorKind, EventEnvelope, boundary_manifest_hash
from tests.unit.graph_test_utils import canonical_event_payload


class NestedEvidence(BaseModel):
    ref: StoredArtifactRef | None = None
    children: list[object] = []


@pytest.mark.asyncio
async def test_collects_only_typed_stored_artifact_references(tmp_path: Path) -> None:
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    retained = await store.put(b"retained", media_type="text/plain")
    untyped_hash = "sha256:" + "f" * 64

    graph_event = EventEnvelope(
        event_id="output-1",
        run_id="run-1",
        position=1,
        event_type="output_record_accepted",
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=canonical_event_payload(
            "output_record_accepted",
            {
                "record_id": "check-1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-node",
                "port": "check_result",
                "schema": "CheckResult",
                "candidate_id": "candidate-1",
                "task_region_id": "region-1",
                "attempt_number": 1,
                "value": {
                    "status": "passed",
                    "classification": "passed",
                    "command_id": "check",
                    "command_text": "true",
                    "command": {"id": "check", "cmd": "true", "timeout_seconds": 1},
                    "worktree_path": "/tmp/worktree",
                    "base_snapshot_id": "snapshot-1",
                    "execution_id": "execution-1",
                    "duration_ms": 1,
                    "stdout_tail": "tail",
                    "stdout_ref": retained.model_dump(mode="json"),
                    "stderr_tail": "",
                    "stderr_ref": None,
                    "stdout_truncated": True,
                    "stderr_truncated": False,
                    "timeout_seconds": 1,
                    "environment_policy": {"cwd": "/tmp/worktree", "env": "inherited"},
                },
            },
        ),
    )

    refs = collect_artifact_refs(
        [NestedEvidence(ref=retained, children=[{"content_hash": untyped_hash}]), graph_event]
    )

    assert refs == frozenset({retained.content_hash})


@pytest.mark.asyncio
async def test_staged_callback_artifact_is_a_typed_gc_root(tmp_path: Path) -> None:
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    callback_ref = await store.put(b"{}", media_type="application/json", encoding="utf-8")
    tree_sha = "a" * 40
    staged = EventEnvelope(
        event_id="staged-1",
        run_id="run-1",
        position=1,
        event_type="runner_submission_staged",
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload={
            "execution_id": "execution-1",
            "node_id": "worker-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
            "idempotency_key": "callback-1",
            "payload_ref": callback_ref.model_dump(mode="json"),
            "payload_hash": callback_ref.content_hash,
            "payload_size_bytes": callback_ref.size_bytes,
            "staged_snapshot_id": "snapshot-1",
            "staged_snapshot_ref": "refs/orchestrator/snapshots/snapshot-1",
            "staged_commit_sha": "b" * 40,
            "staged_tree_sha": tree_sha,
            "boundary_hash": boundary_manifest_hash(tree_sha, []),
            "boundary_entries": [],
            "base_snapshot_id": "base-1",
            "observed_graph_position": 1,
            "is_mutating": True,
            "complete_node": True,
            "new_state": "completed",
            "owns_file_state_snapshot": True,
        },
    )

    assert collect_artifact_refs([staged]) == frozenset({callback_ref.content_hash})


@pytest.mark.asyncio
async def test_sweep_preserves_retained_and_grace_period_blobs_and_ignores_malformed_paths(
    tmp_path: Path,
) -> None:
    root = tmp_path / "artifacts"
    store = FilesystemArtifactStore(root)
    retained = await store.put(b"retained", media_type="text/plain")
    young = await store.put(b"young", media_type="text/plain")
    old = await store.put(b"old", media_type="text/plain")
    now = datetime(2026, 1, 2, tzinfo=UTC)
    for ref, age in (
        (retained, timedelta(days=2)),
        (young, timedelta(days=1)),
        (old, timedelta(days=2)),
    ):
        path = root / "sha256" / ref.content_hash[7:9] / ref.content_hash[9:]
        timestamp = (now - age).timestamp()
        path.touch()
        path.chmod(0o600)
        os.utime(path, (timestamp, timestamp))
    malformed = root / "sha256" / "zz" / "not-a-digest"
    malformed.parent.mkdir(parents=True)
    malformed.write_bytes(b"leave me")

    deleted = await sweep_artifacts(root, now, frozenset({retained.content_hash}))
    repeated = await sweep_artifacts(root, now, frozenset({retained.content_hash}))

    assert deleted == frozenset({old.content_hash})
    assert repeated == frozenset()
    assert await store.read(retained) == b"retained"
    assert await store.read(young) == b"young"
    assert malformed.exists()


@pytest.mark.asyncio
async def test_sweep_ignores_symlinked_sha256_root_and_prefix_directories(tmp_path: Path) -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    root = tmp_path / "artifacts"
    outside_root = tmp_path / "outside-root"
    outside_root.mkdir()
    root.mkdir()
    root_sha256 = root / "sha256"
    root_sha256.symlink_to(outside_root, target_is_directory=True)
    root_blob = outside_root / "aa" / ("a" * 62)
    root_blob.parent.mkdir()
    root_blob.write_bytes(b"outside-root")
    old_timestamp = (now - timedelta(days=2)).timestamp()
    os.utime(root_blob, (old_timestamp, old_timestamp))

    assert await sweep_artifacts(root, now, frozenset()) == frozenset()
    assert root_blob.exists()

    root_sha256.unlink()
    root_sha256.mkdir()
    outside_prefix = tmp_path / "outside-prefix"
    outside_prefix.mkdir()
    prefix_blob = outside_prefix / ("b" * 62)
    prefix_blob.write_bytes(b"outside-prefix")
    os.utime(prefix_blob, (old_timestamp, old_timestamp))
    (root_sha256 / "bb").symlink_to(outside_prefix, target_is_directory=True)

    assert await sweep_artifacts(root, now, frozenset()) == frozenset()
    assert prefix_blob.exists()


@pytest.mark.asyncio
async def test_sweep_rejects_symlinked_or_non_directory_configured_root(tmp_path: Path) -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    outside = tmp_path / "outside"
    blob = outside / "sha256" / "dd" / ("d" * 62)
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"outside")
    old_timestamp = (now - timedelta(days=2)).timestamp()
    os.utime(blob, (old_timestamp, old_timestamp))
    symlink_root = tmp_path / "symlink-root"
    symlink_root.symlink_to(outside, target_is_directory=True)
    file_root = tmp_path / "file-root"
    file_root.write_bytes(b"not a directory")

    assert await sweep_artifacts(symlink_root, now, frozenset()) == frozenset()
    assert await sweep_artifacts(file_root, now, frozenset()) == frozenset()
    assert blob.exists()


@pytest.mark.asyncio
async def test_sweep_ignores_nonregular_entry_at_valid_cas_path(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    candidate = root / "sha256" / "cc" / ("c" * 62)
    candidate.mkdir(parents=True)

    assert await sweep_artifacts(root, datetime(2026, 1, 2, tzinfo=UTC), frozenset()) == frozenset()
    assert candidate.is_dir()


@pytest.mark.asyncio
async def test_collector_rejects_unknown_and_malformed_graph_events_before_sweeping(
    tmp_path: Path,
) -> None:
    root = tmp_path / "artifacts"
    store = FilesystemArtifactStore(root)
    orphan = await store.put(b"orphan", media_type="text/plain")
    blob = root / "sha256" / orphan.content_hash[7:9] / orphan.content_hash[9:]
    old_timestamp = (datetime(2026, 1, 2, tzinfo=UTC) - timedelta(days=2)).timestamp()
    os.utime(blob, (old_timestamp, old_timestamp))
    unknown = EventEnvelope(
        event_id="unknown-1",
        run_id="run-1",
        position=1,
        event_type="unknown_event",
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload={},
    )
    malformed = unknown.model_copy(update={"event_type": "output_record_accepted", "payload": {}})
    collector = ArtifactGarbageCollector(root)

    for event in (unknown, malformed):
        with pytest.raises(ArtifactGarbageCollectionError):
            await collector.collect([event], datetime(2026, 1, 2, tzinfo=UTC))
        assert blob.exists()


@pytest.mark.asyncio
async def test_sweep_waits_for_deduplicated_publication_before_deleting_old_blob(
    tmp_path: Path,
) -> None:
    """The real filesystem lock spans put through durable event publication."""
    root = tmp_path / "artifacts"
    store = FilesystemArtifactStore(root)
    ref = await store.put(b"deduplicated output", media_type="text/plain")
    blob = root / "sha256" / ref.content_hash[7:9] / ref.content_hash[9:]
    now = datetime(2026, 1, 2, tzinfo=UTC)
    old_timestamp = (now - timedelta(days=2)).timestamp()
    os.utime(blob, (old_timestamp, old_timestamp))
    published: list[str] = []
    lock = ArtifactRootLock(root)

    async with lock.publish():
        assert await store.put(b"deduplicated output", media_type="text/plain") == ref
        sweep = asyncio.create_task(
            sweep_artifacts(root, now, frozenset({ref.content_hash}), grace_seconds=0)
        )
        await asyncio.sleep(0)
        assert not sweep.done()
        published.append(ref.content_hash)

    assert await sweep == frozenset()
    assert published == [ref.content_hash]
    assert await store.read(ref) == b"deduplicated output"


@pytest.mark.asyncio
async def test_failed_publication_releases_lock_and_orphan_is_eligible_for_sweep(
    tmp_path: Path,
) -> None:
    root = tmp_path / "artifacts"
    store = FilesystemArtifactStore(root)
    now = datetime(2026, 1, 2, tzinfo=UTC)
    lock = ArtifactRootLock(root)

    with pytest.raises(RuntimeError, match="append failed"):
        async with lock.publish():
            ref = await store.put(b"orphan after append failure", media_type="text/plain")
            blob = root / "sha256" / ref.content_hash[7:9] / ref.content_hash[9:]
            old_timestamp = (now - timedelta(days=2)).timestamp()
            os.utime(blob, (old_timestamp, old_timestamp))
            raise RuntimeError("append failed")

    assert await sweep_artifacts(root, now, frozenset(), grace_seconds=0) == frozenset(
        {ref.content_hash}
    )


@pytest.mark.asyncio
async def test_absent_root_uses_one_lock_through_publication_and_sweep(tmp_path: Path) -> None:
    root = tmp_path / "project" / ".orchestrator" / "artifacts"
    root.parent.parent.mkdir()
    store = FilesystemArtifactStore(root)
    lock = ArtifactRootLock(root)
    now = datetime.now(UTC) + timedelta(days=1)

    assert not root.exists()
    async with lock.publish():
        ref = await store.put(b"created after lock acquisition", media_type="text/plain")
        sweep = asyncio.create_task(sweep_artifacts(root, now, frozenset(), grace_seconds=0))
        await asyncio.sleep(0)
        assert not sweep.done()

    assert await sweep == frozenset({ref.content_hash})


@pytest.mark.asyncio
async def test_lock_rejects_symlinked_metadata_directory_without_mutating_target(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    marker = outside / "marker"
    marker.write_text("unchanged")
    metadata = project / ".orchestrator"
    metadata.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="metadata"):
        async with ArtifactRootLock(metadata / "artifacts").publish():
            pass

    assert marker.read_text() == "unchanged"
    assert outside.stat().st_mode & 0o777 == 0o755
    assert list(outside.iterdir()) == [marker]


@pytest.mark.asyncio
async def test_generic_lock_rejects_symlinked_parent_without_external_lock(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    marker = outside / "marker"
    marker.write_text("unchanged")
    linked = tmp_path / "linked"
    linked.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="generic"):
        async with ArtifactRootLock(linked / "artifacts").publish():
            pass

    assert marker.read_text() == "unchanged"
    assert outside.stat().st_mode & 0o777 == 0o755
    assert list(outside.iterdir()) == [marker]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("link_target", "locks_in"),
    [
        pytest.param(None, "tmp/project", id="directory, as on Linux"),
        pytest.param("private/tmp", "private/tmp/project", id="link of macOS"),
        pytest.param("elsewhere", None, id="link to another place"),
        pytest.param("./private/tmp", None, id="link spelled differently"),
    ],
)
async def test_generic_lock_follows_only_the_temporary_directory_link_of_macos(
    tmp_path: Path, link_target: str | None, locks_in: str | None
) -> None:
    system = tmp_path / "system"
    for name in ("private/tmp", "elsewhere"):
        (system / name / "project").mkdir(parents=True)
    temporary_directory = system / "tmp"
    if link_target is None:
        (temporary_directory / "project").mkdir(parents=True)
    else:
        temporary_directory.symlink_to(link_target, target_is_directory=True)
    root = temporary_directory / "project" / "artifacts"
    lock = ArtifactRootLock(root, temporary_directory=temporary_directory)

    if locks_in is None:
        with pytest.raises(ValueError, match="not a safe directory"):
            async with lock.publish():
                pass
    else:
        async with lock.publish():
            pass

    locks = {str(path.parent.relative_to(system)) for path in system.rglob("*.lock")}
    assert locks == ({locks_in} if locks_in else set())


@pytest.mark.asyncio
async def test_artifacts_can_be_stored_below_the_temporary_directory_of_this_platform() -> None:
    with TemporaryDirectory(dir="/tmp", prefix="orchestrator-artifacts-") as directory:
        store = FilesystemArtifactStore(Path(directory) / "artifacts")
        async with store.publication():
            ref = await store.put(b"output", media_type="text/plain")
        assert await store.read(ref) == b"output"

        (Path(directory) / "linked").symlink_to(directory, target_is_directory=True)
        with pytest.raises(ValueError, match="not a safe directory"):
            async with ArtifactRootLock(Path(directory) / "linked" / "artifacts").publish():
                pass
