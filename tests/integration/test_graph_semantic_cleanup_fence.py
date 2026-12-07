"""A finalized semantic runner cannot hand off an unconfirmed checkout."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import execution_attempts_view, leases_view
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    ProcessQuiescenceError,
    RunnerOwnedProcessRegistry,
)
from orchestrator.runners import ExecutionContext, ExecutionResult, seed_default_agents
from tests.integration.test_graph_run_driver import (
    FixedClock,
    SequentialIds,
    SubmitAgent,
    _create_graph_run,
    _events,
    _graph_event,
    _init_repo,
    _routine,
    _workflow_events,
)

pytestmark = pytest.mark.graph_qualification


class _BrokenSemanticCheckout(SubmitAgent):
    """Submit normally after making real Git cleanup unable to find its link."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()
        self.checkout: Path | None = None
        self.git_link: bytes | None = None

    async def execute(
        self,
        context: ExecutionContext,
        _checklist: Any,
        on_submit: Any,
        *_args: Any,
        **_kwargs: Any,
    ) -> ExecutionResult:
        self.checkout = Path(context.working_dir)
        git_file = self.checkout / ".git"
        self.git_link = git_file.read_bytes()
        git_file.unlink()
        self.started.set()
        await self.proceed.wait()
        return await self._submit_and_result(on_submit)


class _QueuedSibling(SubmitAgent):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, *args: Any, **kwargs: Any) -> ExecutionResult:
        self.started.set()
        await self.release.wait()
        return await super().execute(*args, **kwargs)


class _Factory:
    def __init__(self, first: _BrokenSemanticCheckout, sibling: _QueuedSibling) -> None:
        self.first = first
        self.sibling = sibling

    def create_runner(self, context: GraphDispatchContext) -> SubmitAgent:
        return self.first if context.node_id == "semantic" else self.sibling


@pytest.mark.asyncio
async def test_finalized_semantic_cleanup_failure_fences_granted_sibling(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "semantic-cleanup-retains-owner"
    clock, ids = FixedClock(), SequentialIds()
    first = _BrokenSemanticCheckout()
    sibling = _QueuedSibling()
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=1)
    executor: GraphDispatchExecutor | None = None
    first_task: asyncio.Task[None] | None = None
    sibling_task: asyncio.Task[None] | None = None
    try:
        await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
        async with sessions() as session:
            await seed_default_agents(session)
            events = [
                _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
                _graph_event(
                    run_id,
                    2,
                    "node_created",
                    {
                        "node_id": "semantic",
                        "kind": "worker",
                        "role": "discovery",
                        "state": "planned",
                        "objective": "Read the source and report its state.",
                        "acceptance": ["The source was inspected."],
                        "access_mode": "read_only",
                        "effect_contract": "read_only_semantic",
                        "semantic_stage": "discovery",
                        "resource_claims": [
                            {"mode": "read", "scope": "repo", "paths": ["README.md"]}
                        ],
                    },
                ),
                _graph_event(
                    run_id,
                    3,
                    "node_created",
                    {
                        "node_id": "sibling",
                        "kind": "worker",
                        "role": "implementer",
                        "state": "planned",
                        "objective": "Write an unrelated file.",
                        "acceptance": ["The file was created."],
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "resource_claims": [
                            {"mode": "write", "scope": "repo", "paths": ["unrelated.txt"]}
                        ],
                    },
                ),
            ]
            await GraphEventStore(session).append_events(run_id, 0, events)
            await session.commit()
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"max_grants": 2, "base_snapshot_id": "baseline", "lease_seconds": 3600},
        )
        items = {
            str(item.payload["node_id"]): item
            for item in scheduled.outbox_items
            if item.kind == "agent_dispatch"
        }
        assert set(items) == {"semantic", "sibling"}
        first_execution = str(items["semantic"].payload["execution_id"])
        sibling_execution = str(items["sibling"].payload["execution_id"])
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            _Factory(first, sibling),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            process_registry=registry,
        )
        await executor.dispatch(items["semantic"])
        await asyncio.wait_for(first.started.wait(), timeout=15)
        first_task = executor._running[first_execution]
        assert first.checkout is not None and first.checkout.exists()
        await executor.dispatch(items["sibling"])
        sibling_task = executor._running[sibling_execution]
        await asyncio.sleep(0.05)
        assert not sibling.started.is_set()
        assert not sibling_task.done()
        assert executor._worktree_execution_lock.locked()
        assert (
            len(
                [
                    item
                    for item in leases_view(await controller.read_projection(run_id)).values()
                    if item.state == "active"
                ]
            )
            == 2
        )

        first.proceed.set()
        with pytest.raises(ProcessQuiescenceError, match="cleanup"):
            await asyncio.wait_for(asyncio.shield(first_task), timeout=20)

        projection = await controller.read_projection(run_id)
        assert execution_attempts_view(projection)[first_execution].state == "finalized"
        first_lease = leases_view(projection)[str(items["semantic"].payload["lease_id"])]
        assert first_lease.state != "active"
        assert any(
            event.event_type == "runner_execution_finalized"
            and event.payload.get("execution_id") == first_execution
            for event in await _events(sessions, run_id)
        )
        await asyncio.sleep(0.05)
        assert first.checkout.exists()
        assert executor._worktree_execution_lock.locked()
        assert registry.is_running(first_execution)
        assert registry.is_running(sibling_execution)
        assert not sibling.started.is_set()
        assert not sibling_task.done()
        diagnostics = await _workflow_events(sessions, run_id)
        errors = [
            item["payload"]
            for item in diagnostics
            if item["event_type"] == "agent_error"
            and item["payload"].get("execution_id") == first_execution
        ]
        assert errors
        assert "cleanup" in errors[-1]["error_message"]
        assert str(first.checkout) in errors[-1]["error_message"]
    finally:
        first.proceed.set()
        sibling.release.set()
        if sibling_task is not None and not sibling_task.done():
            sibling_task.cancel()
        if first_task is not None and not first_task.done():
            first_task.cancel()
        pending = [task for task in (first_task, sibling_task) if task is not None]
        if pending:
            done, still_pending = await asyncio.wait(pending, timeout=3)
            del done
            if (
                still_pending
                and executor is not None
                and executor._worktree_execution_lock.locked()
            ):
                executor._worktree_execution_lock.release()
            await asyncio.gather(*pending, return_exceptions=True)
        if first.checkout is not None and first.git_link is not None and first.checkout.exists():
            (first.checkout / ".git").write_bytes(first.git_link)
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(first.checkout)],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            shutil.rmtree(first.checkout.parent)
        await engine.dispose()
