"""Durable semantic workspace ownership preserves exact recovery evidence."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text

from orchestrator.db import (
    EventV2Model,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph_runtime import (
    SEMANTIC_WORKSPACE_OWNER_LIMIT,
    ProcessQuiescenceError,
    SemanticWorkspaceOwnership,
    has_unsettled_semantic_workspaces,
    latest_semantic_workspace,
    latest_semantic_workspaces,
)
from orchestrator.workflow import GraphSemanticWorkspaceObserved

pytestmark = pytest.mark.graph_qualification
_TIME = datetime(2026, 1, 1, tzinfo=UTC)


def _event(owner: str, state: str) -> GraphSemanticWorkspaceObserved:
    return GraphSemanticWorkspaceObserved.model_validate(
        {
            "timestamp": _TIME,
            "run_id": "semantic-owner-history",
            "node_id": f"node-{owner}",
            "execution_id": f"execution-{owner}",
            "lease_id": f"lease-{owner}",
            "lease_generation": 1,
            "ownership_id": owner,
            "state": state,
            "workspace_root": f"/tmp/orchestrator-submission-gate-{owner}",
            "checkout": f"/tmp/orchestrator-submission-gate-{owner}/snapshot",
        }
    )


async def test_recovery_limit_counts_only_latest_unsettled_owners(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "history.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        events = [
            event
            for index in range(SEMANTIC_WORKSPACE_OWNER_LIMIT + 1)
            for event in (
                _event(f"settled-{index}", "workspace_preparing"),
                _event(f"settled-{index}", "workspace_settled"),
            )
        ]
        events.extend(
            [
                _event("open", "workspace_preparing"),
                _event("open", "workspace_ready"),
                _event("closed-later", "workspace_preparing"),
                _event("closed-later", "workspace_settled"),
            ]
        )
        async with sessions() as session:
            await create_wired_event_store_v2(session, include_outbox=False).append(events)
            await commit_with_event_outbox(session)
        unresolved = await latest_semantic_workspaces(sessions, "semantic-owner-history")
        assert [(event.ownership_id, event.state) for event in unresolved] == [
            ("open", "workspace_ready")
        ]
        assert await has_unsettled_semantic_workspaces(sessions)

        async with sessions() as session:
            await create_wired_event_store_v2(session, include_outbox=False).append(
                [
                    _event(f"unsettled-{index}", "workspace_preparing")
                    for index in range(SEMANTIC_WORKSPACE_OWNER_LIMIT)
                ]
            )
            await commit_with_event_outbox(session)
        with pytest.raises(ProcessQuiescenceError, match="exceeds the recovery bound"):
            await latest_semantic_workspaces(sessions, "semantic-owner-history")
    finally:
        await engine.dispose()


async def test_conflicting_owner_identity_does_not_prove_settlement(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "conflict.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        preparing = _event("collision", "workspace_preparing")
        unrelated = _event("collision", "workspace_settled").model_copy(
            update={"execution_id": "different-execution"}
        )
        async with sessions() as session:
            await create_wired_event_store_v2(session, include_outbox=False).append(
                [preparing, unrelated]
            )
            await commit_with_event_outbox(session)
        with pytest.raises(ProcessQuiescenceError, match="conflicting durable identities"):
            await latest_semantic_workspaces(sessions, "semantic-owner-history")
        with pytest.raises(ProcessQuiescenceError, match="conflicting durable identities"):
            await has_unsettled_semantic_workspaces(sessions)
    finally:
        await engine.dispose()


async def _check_query_snapshot_does_not_hide_conflicting_receipt(
    tmp_path: Path, *, global_query: bool
) -> None:
    engine = create_engine(tmp_path / "snapshot.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_snapshot() -> None:
        entered.set()
        await release.wait()

    preparing = _event("snapshot-owner", "workspace_preparing")
    conflict = _event("snapshot-owner", "workspace_settled").model_copy(
        update={"execution_id": "different-execution"}
    )
    task: asyncio.Task[Any] | None = None
    try:
        async with sessions() as session:
            await create_wired_event_store_v2(session, include_outbox=False).append(preparing)
            await commit_with_event_outbox(session)
        if global_query:
            task = asyncio.create_task(
                has_unsettled_semantic_workspaces(sessions, after_identity_check=hold_snapshot)
            )
        else:
            task = asyncio.create_task(
                latest_semantic_workspaces(
                    sessions, "semantic-owner-history", after_identity_check=hold_snapshot
                )
            )
        await asyncio.wait_for(entered.wait(), 5)
        async with sessions() as writer:
            await create_wired_event_store_v2(writer, include_outbox=False).append(conflict)
            await commit_with_event_outbox(writer)
        release.set()
        observed = await asyncio.wait_for(task, 5)
        if global_query:
            assert observed is True
        else:
            assert len(observed) == 1 and observed[0].state == "workspace_preparing"
        with pytest.raises(ProcessQuiescenceError, match="conflicting durable identities"):
            await latest_semantic_workspaces(sessions, "semantic-owner-history")
        with pytest.raises(ProcessQuiescenceError, match="conflicting durable identities"):
            await has_unsettled_semantic_workspaces(sessions)
    finally:
        release.set()
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


async def test_run_owner_query_uses_one_sqlite_snapshot(tmp_path: Path) -> None:
    await _check_query_snapshot_does_not_hide_conflicting_receipt(tmp_path, global_query=False)


async def test_global_owner_query_uses_one_sqlite_snapshot(tmp_path: Path) -> None:
    await _check_query_snapshot_does_not_hide_conflicting_receipt(tmp_path, global_query=True)


async def test_committed_observer_failure_retries_exact_receipt_before_return(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "observer.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    failed = asyncio.Event()
    release = asyncio.Event()
    batches: list[tuple[tuple[int, str], ...]] = []

    async def observer(events: list[Any]) -> None:
        batches.append(tuple((event.position, event.payload) for event in events))
        if not release.is_set():
            failed.set()
            raise OSError("controlled secondary output failure")

    def store_factory(session: Any) -> Any:
        store = create_wired_event_store_v2(session, include_outbox=False)
        store.add_listener(observer)
        return store

    ownership = SemanticWorkspaceOwnership(
        sessions,
        run_id="secondary-output",
        node_id="discovery",
        execution_id="execution",
        lease_id="lease",
        lease_generation=1,
        now=lambda: _TIME,
        event_store_factory=store_factory,
    )
    root = tmp_path / "orchestrator-submission-gate-controlled"
    root.mkdir()
    task = asyncio.create_task(ownership.preparing(root))
    try:
        await asyncio.wait_for(failed.wait(), 5)
        async with sessions() as session:
            rows = (
                await session.scalars(
                    select(EventV2Model).where(EventV2Model.aggregate_id == "secondary-output")
                )
            ).all()
        assert len(rows) == 1
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0.15)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert len(batches) >= 2 and all(batch == batches[0] for batch in batches)
        await ownership.settled_without_git()
        async with sessions() as session:
            rows = (
                await session.scalars(
                    select(EventV2Model)
                    .where(EventV2Model.aggregate_id == "secondary-output")
                    .order_by(EventV2Model.position)
                )
            ).all()
        assert [
            GraphSemanticWorkspaceObserved.model_validate_json(row.payload).state for row in rows
        ] == ["workspace_preparing", "workspace_settled"]
        assert all(
            GraphSemanticWorkspaceObserved.model_validate_json(row.payload).timestamp == _TIME
            for row in rows
        )
    finally:
        release.set()
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


async def test_stale_attention_cannot_resurrect_a_settled_owner(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "concurrent.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    owner = SemanticWorkspaceOwnership(
        sessions,
        run_id="concurrent",
        node_id="discovery",
        execution_id="execution",
        lease_id="lease",
        lease_generation=1,
        now=lambda: _TIME,
    )
    root = tmp_path / "orchestrator-submission-gate-concurrent"
    try:
        await owner.preparing(root)
        await owner.ready()
        ready = (await latest_semantic_workspaces(sessions, "concurrent"))[0]
        stale = SemanticWorkspaceOwnership(
            sessions,
            run_id=ready.run_id,
            node_id=ready.node_id,
            execution_id=ready.execution_id,
            lease_id=ready.lease_id,
            lease_generation=ready.lease_generation,
            now=lambda: _TIME,
            initial=ready,
        )
        async with sessions() as writer:
            await writer.execute(text("BEGIN IMMEDIATE"))
            attention = asyncio.create_task(stale.unconfirmed("stale restart observation"))
            await asyncio.sleep(0.05)
            cleanup = ready.model_copy(update={"state": "workspace_cleanup"})
            settled = ready.model_copy(update={"state": "workspace_settled"})
            await create_wired_event_store_v2(writer, include_outbox=False).append(
                [cleanup, settled]
            )
            await commit_with_event_outbox(writer)
        assert not await asyncio.wait_for(attention, 5)
        current = await latest_semantic_workspace(sessions, "concurrent", ready.ownership_id)
        assert current is not None and current.state == "workspace_settled"
        assert current.operator_attention_required is False
    finally:
        await engine.dispose()


async def test_attention_annotation_does_not_prevent_the_owner_settling(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "annotation.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    owner = SemanticWorkspaceOwnership(
        sessions,
        run_id="annotation",
        node_id="discovery",
        execution_id="execution",
        lease_id="lease",
        lease_generation=1,
        now=lambda: _TIME,
    )
    try:
        await owner.preparing(tmp_path / "orchestrator-submission-gate-annotation")
        await owner.ready()
        await owner.cleanup()
        cleanup = (await latest_semantic_workspaces(sessions, "annotation"))[0]
        observer = SemanticWorkspaceOwnership(
            sessions,
            run_id=cleanup.run_id,
            node_id=cleanup.node_id,
            execution_id=cleanup.execution_id,
            lease_id=cleanup.lease_id,
            lease_generation=cleanup.lease_generation,
            now=lambda: _TIME,
            initial=cleanup,
        )
        assert await observer.unconfirmed("operator should inspect")
        await owner.settled()
        current = await latest_semantic_workspace(sessions, "annotation", cleanup.ownership_id)
        assert current is not None and current.state == "workspace_settled"
        assert current.operator_attention_required is False
    finally:
        await engine.dispose()


async def test_duplicate_owner_id_is_rejected_atomically(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "duplicate-owner.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    owners = [
        SemanticWorkspaceOwnership(
            sessions,
            run_id="duplicate-owner",
            node_id=f"node-{index}",
            execution_id=f"execution-{index}",
            lease_id=f"lease-{index}",
            lease_generation=1,
            now=lambda: _TIME,
            ownership_id_factory=lambda: "same-owner",
        )
        for index in range(2)
    ]
    try:
        results = await asyncio.gather(
            *(
                owner.preparing(tmp_path / f"orchestrator-submission-gate-{index}")
                for index, owner in enumerate(owners)
            ),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, ProcessQuiescenceError) for result in results) == 1
        unresolved = await latest_semantic_workspaces(sessions, "duplicate-owner")
        assert len(unresolved) == 1 and unresolved[0].ownership_id == "same-owner"
    finally:
        await engine.dispose()
