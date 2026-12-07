"""A restarted driver must fence an interrupted semantic checkout cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
from sqlalchemy import select, update

from orchestrator.config import AgentRunnerType, GlobalConfig, load_routine_from_path
from orchestrator.db import (
    EventV2Model,
    GraphOutboxModel,
    RunModel,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    PatchCommandContext,
    execution_attempts_view,
    leases_view,
    node_states_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphRunLifecycleService,
    GraphWorktreePreparer,
    OutboxDispatcher,
    ProcessQuiescenceError,
    RunnerOwnedProcessRegistry,
    recover,
    read_graph_lifecycle_view,
)
from orchestrator.runners import (
    AgentRunnerInfo,
    RunnerRuntimeObservationCapability,
    seed_default_agents,
)
from orchestrator.state import create_run_from_routine
from orchestrator.workflow import (
    EventSignalTransport,
    SignalConsumer,
    WorkflowService,
    WorkflowSignal,
)
from orchestrator.workflow.errors import RunFinalizationError
from orchestrator.workflow.graph_finalization import GraphRunFinalizer
from orchestrator.workflow.graph_driver import GraphRunDriver, UuidIdGenerator
from tests.integration.test_graph_run_driver import AgentFactory, _create_service
from tests.integration.test_graph_runner_e2e import FixedClock, GradingAgent, _init_repo
from tests.integration.test_graph_submission_quality_gate import (
    HostileReadOnlySemanticAgent,
    _seed_read_only_discovery,
)

RUN_ID = "semantic-cleanup-real-process-probe"
pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


def _child_environment() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": os.pathsep.join((str(Path.cwd()), os.environ.get("PYTHONPATH", ""))),
    }


class SlowSemantic(HostileReadOnlySemanticAgent):
    def __init__(self, marker: Path, *, slow: bool = True) -> None:
        super().__init__()
        self.marker = marker
        self.slow = slow

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> Any:
        checkout = Path(context.working_dir)
        self.marker.write_text(str(checkout), encoding="utf-8")
        if self.slow:
            slow_dir = checkout / ".ignored-cleanup-probe"
            slow_dir.mkdir()
            for group in range(100):
                folder = slow_dir / str(group)
                folder.mkdir()
                for index in range(200):
                    (folder / str(index)).touch()
        return await super().execute(context, *args, **kwargs)


class ObserveVerifier(GradingAgent):
    def __init__(self, marker: Path) -> None:
        super().__init__("A")
        self.marker = marker
        self.started = asyncio.Event()

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> Any:
        self.marker.write_text(context.working_dir, encoding="utf-8")
        self.started.set()
        await asyncio.Event().wait()


class HoldingSemantic(HostileReadOnlySemanticAgent):
    """Hold a real reported child through a controlled cancellation boundary."""

    def __init__(self) -> None:
        super().__init__()
        self.stopping = asyncio.Event()
        self.release = asyncio.Event()
        self.child: asyncio.subprocess.Process | None = None

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            name="controlled-semantic-child",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="host_process", reason="reports its real owned child"
            ),
        )

    async def execute(
        self,
        context: Any,
        on_checklist_update: Any,
        on_submit: Any,
        on_output: Any = None,
        on_grade: Any = None,
        on_agent_metadata: Any = None,
        on_escalation: Any = None,
    ) -> Any:
        del on_checklist_update, on_submit, on_output, on_grade, on_escalation
        self.working_dir = Path(context.working_dir)
        self.child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
        )
        await on_agent_metadata({"pid": self.child.pid})
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.stopping.set()
            await self.release.wait()
            raise
        finally:
            if self.child.returncode is None:
                self.child.terminate()
            await self.child.wait()


async def setup(root: Path) -> None:
    repo = root / "repo"
    _init_repo(repo)
    (repo / ".gitignore").write_text(".ignored-*\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "ignore probe residue",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    engine = create_engine(root / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await seed_default_agents(session)
        routine = load_routine_from_path(Path("routines/dynamic-graph-feature/routine.yaml"))
        run = create_run_from_routine(
            routine,
            repo_name=repo.name,
            source_branch="main",
            config={"feature_spec_path": "docs/spec.md", "acceptance_command": "exit 97"},
        )
        run.id = RUN_ID
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.worktree_path = str(repo)
        run.agent_runner_type = AgentRunnerType.CODEX_SERVER
        async with sessions() as session:
            await WorkflowService(session).create_run(run)
        clock = FixedClock()
        ids = UuidIdGenerator()
        controller = await _seed_read_only_discovery(sessions, run_id=RUN_ID, clock=clock, ids=ids)
        position = await controller.current_position(RUN_ID)
        result = await controller.handle_command(
            RUN_ID,
            position,
            "submit_patch",
            {
                "patch_id": "probe-successor",
                "base_graph_position": position,
                "macro_invocations": [
                    {
                        "macro": "create_plan_verification",
                        "args": {
                            "region_id": "discovery",
                            "verifier_id": "verifier-probe",
                            "artifact_source_node_id": "worker-discovery",
                            "semantic_schema_id": "reliable-plan-implementation-plan",
                            "semantic_schema_version": 1,
                            "objective": "Validate the discovery result.",
                            "acceptance": ["discovery is valid"],
                            "rubric": ["the discovery is valid"],
                            "requirement_source_node_ids": [
                                "requirement-dynamic-feature-acceptance"
                            ],
                        },
                    }
                ],
            },
            context=PatchCommandContext(
                run_id=RUN_ID,
                current_graph_position=position,
                actor=Actor(kind=ActorKind.CONTROLLER, id="planner-s-01", role="planner"),
                actor_role="planner",
                proposed_by_node_id="planner-s-01",
            ),
        )
        if not any(event.event_type == "graph_patch_accepted" for event in result.events):
            raise RuntimeError(f"successor patch rejected: {result.events}")
        projection = await controller.read_projection(RUN_ID)
        assert node_states_view(projection)["verifier-probe"] == "planned"
    finally:
        await engine.dispose()


async def owner(root: Path, *, slow: bool = True, cancellable: bool = False) -> None:
    engine = create_engine(root / "graph.db")
    sessions = create_session_factory(engine)
    clock = FixedClock()
    controller = GraphController(sessions, clock, UuidIdGenerator(), auto_dispatch=False)
    runner = SlowSemantic(root / "semantic-checkout", slow=slow)
    from orchestrator.artifacts import ArtifactRootResolver, ArtifactStoreResolver
    from orchestrator.graph_runtime import GraphRunLifecycleService

    async with sessions() as session:
        run = await GraphRunLifecycleService(session).get_run(RUN_ID)
    artifacts = await ArtifactStoreResolver(ArtifactRootResolver()).for_run(run)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": runner}, []),
        worktree_path=root / "repo",
        artifact_store=artifacts,
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    if cancellable:
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, executor.cancel_all)
    try:
        result = await controller.handle_command(
            RUN_ID,
            await controller.current_position(RUN_ID),
            "schedule_tick",
            {
                "lease_seconds": 3600,
                "max_grants": 1,
                "base_snapshot_id": "baseline",
                "priorities": {"worker-discovery": 100},
            },
        )
        assert any(
            event.event_type == "agent_dispatch_requested"
            and event.payload.get("node_id") == "worker-discovery"
            for event in result.events
        )
        await dispatcher.dispatch_pending(run_id=RUN_ID)
        await executor.wait_for_all()
        (root / "owner-returned").write_text("owner completed before child observation")
    finally:
        await engine.dispose()


async def inspect(root: Path) -> dict[str, Any]:
    engine = create_engine(root / "graph.db")
    sessions = create_session_factory(engine)
    try:
        controller = GraphController(sessions, FixedClock(), UuidIdGenerator(), auto_dispatch=False)
        projection = await controller.read_projection(RUN_ID)
        attempts = execution_attempts_view(projection)
        discovery = next(
            value for value in attempts.values() if value.node_id == "worker-discovery"
        )
        return {
            "attempt_state": discovery.state,
            "execution_id": discovery.execution_id,
            "lease_state": leases_view(projection)[discovery.lease_id].state,
            "worker_state": node_states_view(projection)["worker-discovery"],
            "successor_state": node_states_view(projection)["verifier-probe"],
        }
    finally:
        await engine.dispose()


async def semantic_receipts(root: Path) -> list[dict[str, Any]]:
    """Reopen and validate the durable workflow stream, then read its receipts."""
    engine = create_engine(root / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            rows = await session.scalars(
                select(EventV2Model)
                .where(
                    EventV2Model.aggregate_id == RUN_ID,
                    EventV2Model.event_type == "graph_semantic_workspace_observed",
                )
                .order_by(EventV2Model.position)
            )
            return [json.loads(row.payload) for row in rows]
    finally:
        await engine.dispose()


async def assert_direct_restart_is_fenced(root: Path) -> None:
    """Neither direct reconciliation nor recovery may dispatch pending Git."""
    engine = create_engine(root / "graph.db")
    sessions = create_session_factory(engine)
    clock = FixedClock()
    controller = GraphController(sessions, clock, UuidIdGenerator(), auto_dispatch=False)
    from orchestrator.artifacts import FilesystemArtifactStore

    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({}, []),
        worktree_path=root / "repo",
        artifact_store=FilesystemArtifactStore(root / "direct-artifacts"),
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    try:
        async with sessions() as session:
            rows = (
                await session.scalars(
                    select(GraphOutboxModel).where(GraphOutboxModel.run_id == RUN_ID)
                )
            ).all()
            before = {row.outbox_id: (row.kind, row.status) for row in rows}
        assert any(status == "pending" for _, status in before.values())
        with pytest.raises(ProcessQuiescenceError, match="semantic workspace.*interrupted"):
            await executor.reconcile_execution_attempts(RUN_ID)
        with pytest.raises(ProcessQuiescenceError, match="semantic workspace.*interrupted"):
            await recover(sessions, dispatcher, run_id=RUN_ID, defer_agent_dispatch=True)
        with pytest.raises(RunFinalizationError, match="semantic workspace.*not settled"):
            await GraphRunFinalizer(sessions).ensure_receipt(RUN_ID)
        async with sessions() as session:
            rows = (
                await session.scalars(
                    select(GraphOutboxModel).where(GraphOutboxModel.run_id == RUN_ID)
                )
            ).all()
            after = {row.outbox_id: (row.kind, row.status) for row in rows}
        assert after == before
    finally:
        await engine.dispose()


async def process_pause(root: Path, *, expect_fenced: bool) -> tuple[str, str | None]:
    engine = create_engine(root / "graph.db")
    sessions = create_session_factory(engine)
    clock = FixedClock()
    driver = GraphRunDriver(sessions, _create_service, clock=clock, id_gen=UuidIdGenerator())
    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_safe_effect_drainer=driver.quiesce_run,
        graph_semantic_workspace_reconciler=driver.reconcile_semantic_workspaces,
        liveness_clock=clock,
    )
    try:
        async with sessions() as session:
            await GraphRunLifecycleService(session).pause_run(RUN_ID, reason="operator_pause")
        if expect_fenced:
            with pytest.raises(ProcessQuiescenceError, match="semantic workspace.*not settled"):
                await driver.quiesce_run(RUN_ID, "operator_pause", True)
        await consumer._process_run(RUN_ID)
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, RUN_ID)
        return view.status, view.last_error
    finally:
        await engine.dispose()


async def assert_resume_fenced_before_worktree_preparation(root: Path) -> None:
    """A resumed run must fence old cleanup before its real preparer can run."""
    engine = create_engine(root / "graph.db")
    sessions = create_session_factory(engine)
    clock = FixedClock()
    driver = GraphRunDriver(sessions, _create_service, clock=clock, id_gen=UuidIdGenerator())
    preparer = GraphWorktreePreparer(
        sessions,
        _create_service,
        GlobalConfig.model_validate(
            {"paths": {"repos_dir": str(root), "worktrees_dir": str(root / "worktrees")}}
        ),
    )
    called = False

    async def observed_preparer(run_id: str, payload: dict[str, Any] | None) -> bool:
        nonlocal called
        called = True
        return await preparer.prepare(run_id, payload)

    consumer = SignalConsumer(
        sessions,
        _create_service,
        workflow_preparer=observed_preparer,
        graph_semantic_workspace_reconciler=driver.reconcile_semantic_workspaces,
        liveness_clock=clock,
    )
    try:
        async with sessions() as session:
            await session.execute(
                update(RunModel)
                .where(RunModel.id == RUN_ID)
                .values(worktree_path=str(root / "missing-worktree"), worktree_enabled=True)
            )
            await session.commit()
            service = await _create_service(session)
            with pytest.raises(ProcessQuiescenceError, match="semantic workspace"):
                await consumer._handle_resume(
                    RUN_ID, {"resume_strategy": "continue"}, session, service
                )
        assert not called
        assert not (root / "worktrees").exists()
    finally:
        async with sessions() as session:
            await session.execute(
                update(RunModel)
                .where(RunModel.id == RUN_ID)
                .values(worktree_path=str(root / "repo"))
            )
            await session.commit()
        await engine.dispose()


async def restart(root: Path, git_child: psutil.Process) -> dict[str, Any]:
    engine = create_engine(root / "graph.db")
    sessions = create_session_factory(engine)
    verifier = ObserveVerifier(root / "successor-started")
    executors: list[GraphDispatchExecutor] = []

    def builder(
        factory: Any,
        clock: Any,
        ids: Any,
        *,
        worktree_path: Any,
        runner_type: Any,
        runner_config: Any,
        artifact_store: Any,
    ) -> Any:
        controller = GraphController(factory, clock, ids, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            factory,
            controller,
            AgentFactory({"verifier": verifier}, []),
            worktree_path=worktree_path,
            artifact_store=artifact_store,
        )
        executors.append(executor)
        return controller, executor

    driver = GraphRunDriver(
        sessions,
        _create_service,
        clock=FixedClock(),
        id_gen=UuidIdGenerator(),
        runtime_builder=builder,
    )
    task = asyncio.create_task(driver.run(RUN_ID))
    try:
        waiter = asyncio.create_task(verifier.started.wait())
        done, _ = await asyncio.wait(
            {task, waiter}, timeout=20, return_when=asyncio.FIRST_COMPLETED
        )
        if waiter in done and verifier.started.is_set():
            return {
                "successor_started": True,
                "successor_worktree": (root / "successor-started").read_text(),
                "git_child_status_at_successor_start": git_child.status(),
                "git_child_birth_at_successor_start": git_child.create_time(),
            }
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        if task.done():
            return {"successor_started": False, "driver_result": str(task.result())}
        return {"successor_started": False, "driver_result": "timed out waiting for successor"}
    finally:
        # Let the exact cleanup child finish before cancelling the successor owner.
        if git_child.is_running() and git_child.status() == psutil.STATUS_STOPPED:
            git_child.resume()
        try:
            await asyncio.to_thread(git_child.wait, 10)
        except (psutil.TimeoutExpired, psutil.NoSuchProcess):
            pass
        for executor in executors:
            executor.cancel_all()
        if not task.done():
            task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 15)
        except TimeoutError:
            pass
        for executor in executors:
            try:
                await asyncio.wait_for(executor.wait_for_all(), 15)
            except (Exception, asyncio.CancelledError):
                pass
        await engine.dispose()


def exact_process(pid: int, birth: float) -> psutil.Process | None:
    try:
        process = psutil.Process(pid)
        if process.create_time() != birth or process.status() == psutil.STATUS_ZOMBIE:
            return None
        return process
    except psutil.NoSuchProcess:
        return None


def _observe_cleanup_spawn(root: Path) -> None:
    """Observe only this dedicated process's real Git child, without replacing Git."""

    def observe(frame: Any, event: str, arg: Any) -> Any:
        if event != "return" or frame.f_code is not subprocess.Popen.__init__.__code__:
            return observe
        process = frame.f_locals.get("self")
        if not isinstance(process, subprocess.Popen) or not isinstance(process.args, list):
            return observe
        args = process.args
        if "worktree" not in args or "remove" not in args or "--force" not in args:
            return observe
        checkout = Path(str(args[-1]))
        if not checkout.parent.name.startswith("orchestrator-submission-gate-"):
            return observe
        owned = psutil.Process(process.pid)
        marker = root / "cleanup-child"
        pending = root / "cleanup-child.tmp"
        pending.write_text(
            json.dumps(
                {"pid": process.pid, "birth": owned.create_time(), "checkout": str(checkout)}
            )
        )
        pending.replace(marker)
        os.kill(process.pid, signal.SIGSTOP)
        (root / "cleanup-paused").write_text("paused")
        return observe

    # The cleanup runs in asyncio's worker thread. This hook is scoped to the
    # dedicated child interpreter and merely observes Popen's real return.
    threading.setprofile(observe)


async def test_finalized_semantic_cleanup_fences_restart(tmp_path: Path) -> None:
    root = tmp_path
    owner_process: subprocess.Popen[bytes] | None = None
    owner_birth: float | None = None
    cleanup_child: psutil.Process | None = None
    birth: float | None = None
    checkout: Path | None = None
    try:
        await setup(root)
        with (root / "owner.log").open("wb") as log:
            owner_process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "owner", str(root)],
                cwd=Path.cwd(),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=_child_environment(),
            )
        owner_birth = psutil.Process(owner_process.pid).create_time()
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if owner_process.poll() is not None:
                raise RuntimeError(
                    f"owner exited {owner_process.returncode}: {(root / 'owner.log').read_text()}"
                )
            if (root / "cleanup-paused").exists():
                identity = json.loads((root / "cleanup-child").read_text())
                birth = identity["birth"]
                checkout = Path(identity["checkout"])
                cleanup_child = exact_process(identity["pid"], birth)
                break
            await asyncio.sleep(0.01)
        assert cleanup_child is not None, "did not capture the real Git cleanup child"
        assert checkout is not None and checkout.parent.name.startswith(
            "orchestrator-submission-gate-"
        )
        before = await inspect(root)
        assert before["attempt_state"] == "finalized"
        assert before["lease_state"] == "released"
        assert before["worker_state"] == "completed"
        assert before["successor_state"] == "planned"
        assert cleanup_child.status() == psutil.STATUS_STOPPED
        owner_process.kill()
        await asyncio.to_thread(owner_process.wait, 10)
        assert birth is not None and exact_process(cleanup_child.pid, birth) is not None
        await assert_direct_restart_is_fenced(root)
        assert cleanup_child.status() == psutil.STATUS_STOPPED
        result = await restart(root, cleanup_child)
        assert not result["successor_started"], result
        assert "workspace" in result["driver_result"].lower()
        receipts = await semantic_receipts(root)
        assert receipts[-1]["state"] == "workspace_cleanup"
        assert receipts[-1]["operator_attention_required"] is True
        assert receipts[-1]["checkout"] == str(checkout)
    finally:
        if owner_process is not None and owner_process.poll() is None:
            if (
                owner_birth is not None
                and exact_process(owner_process.pid, owner_birth) is not None
            ):
                os.killpg(owner_process.pid, signal.SIGKILL)
            await asyncio.to_thread(owner_process.wait, 10)
        # Even if setup/assertion fails after spawning, the receipt names only
        # the child that this test's owner actually launched.
        if (root / "cleanup-child").exists():
            identity = json.loads((root / "cleanup-child").read_text())
            checkout = Path(identity["checkout"])
            pid, birth = identity["pid"], identity["birth"]
            process = exact_process(pid, birth)
            if process is not None:
                try:
                    if process.status() == psutil.STATUS_STOPPED:
                        process.resume()
                    process.terminate()
                    try:
                        await asyncio.to_thread(process.wait, 5)
                    except psutil.TimeoutExpired:
                        process.kill()
                        await asyncio.to_thread(process.wait, 5)
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    pass
            assert exact_process(pid, birth) is None
        if checkout is not None and checkout.parent.name.startswith(
            "orchestrator-submission-gate-"
        ):
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)],
                cwd=root / "repo",
                capture_output=True,
                timeout=15,
                check=False,
            )
            shutil.rmtree(checkout.parent, ignore_errors=True)


async def test_semantic_checkout_is_removed_on_normal_completion(tmp_path: Path) -> None:
    await setup(tmp_path)
    await owner(tmp_path, slow=False)
    checkout = Path((tmp_path / "semantic-checkout").read_text())
    try:
        after = await inspect(tmp_path)
        assert after["attempt_state"] == "finalized"
        assert after["lease_state"] == "released"
        assert not checkout.exists()
        receipts = await semantic_receipts(tmp_path)
        assert [receipt["state"] for receipt in receipts] == [
            "workspace_preparing",
            "workspace_ready",
            "workspace_cleanup",
            "workspace_settled",
        ]
        assert len({receipt["ownership_id"] for receipt in receipts}) == 1
        status, error = await process_pause(tmp_path, expect_fenced=False)
        assert status == "paused"
        assert error is None
    finally:
        if checkout.exists() and checkout.parent.name.startswith("orchestrator-submission-gate-"):
            try:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(checkout)],
                    cwd=tmp_path / "repo",
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
            finally:
                shutil.rmtree(checkout.parent, ignore_errors=True)


async def test_ready_semantic_owner_is_joined_before_restart_cleanup(tmp_path: Path) -> None:
    await setup(tmp_path)
    engine = create_engine(tmp_path / "graph.db")
    sessions = create_session_factory(engine)
    clock = FixedClock()
    controller = GraphController(sessions, clock, UuidIdGenerator(), auto_dispatch=False)
    registry = RunnerOwnedProcessRegistry()
    runner = HoldingSemantic()
    from orchestrator.artifacts import FilesystemArtifactStore

    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": runner}, []),
        worktree_path=tmp_path / "repo",
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=registry,
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    driver = GraphRunDriver(
        sessions, _create_service, clock=clock, id_gen=UuidIdGenerator(), process_registry=registry
    )
    reconciliation: asyncio.Task[None] | None = None
    consumer: SignalConsumer | None = None
    try:
        await controller.handle_command(
            RUN_ID,
            await controller.current_position(RUN_ID),
            "schedule_tick",
            {
                "lease_seconds": 3600,
                "max_grants": 1,
                "base_snapshot_id": "baseline",
                "priorities": {"worker-discovery": 100},
            },
        )
        await dispatcher.dispatch_pending(run_id=RUN_ID)
        await asyncio.wait_for(runner.started.wait(), 10)
        assert runner.working_dir is not None and runner.working_dir.exists()
        assert runner.child is not None and runner.child.returncode is None

        async def active_driver(_run_id: str) -> None:
            await asyncio.Event().wait()

        consumer = SignalConsumer(
            sessions,
            _create_service,
            graph_runner=active_driver,
            graph_semantic_workspace_reconciler=driver.reconcile_semantic_workspaces,
            liveness_clock=clock,
        )
        assert await consumer.arm_graph_run(RUN_ID)
        async with sessions() as session:
            await EventSignalTransport(create_wired_event_store_v2(session)).enqueue(
                RUN_ID, WorkflowSignal.RESUME, {"resume_strategy": "continue"}
            )
            await commit_with_event_outbox(session)
        await consumer._process_run(RUN_ID)
        assert not runner.stopping.is_set()
        assert runner.child.returncode is None and runner.working_dir.exists()
        await consumer._quiesce_graph_run(RUN_ID)

        reconciliation = asyncio.create_task(driver.reconcile_semantic_workspaces(RUN_ID))
        await asyncio.wait_for(runner.stopping.wait(), 10)
        assert not reconciliation.done()
        assert runner.child.returncode is None
        assert runner.working_dir.exists()
        runner.release.set()
        await asyncio.wait_for(reconciliation, 15)
        assert runner.child.returncode is not None
        assert not runner.working_dir.exists()
        assert (await semantic_receipts(tmp_path))[-1]["state"] == "workspace_settled"
        assert not registry.has_run_owners(RUN_ID)
    finally:
        if consumer is not None:
            await consumer._quiesce_graph_run(RUN_ID)
        runner.release.set()
        if reconciliation is not None and not reconciliation.done():
            reconciliation.cancel()
            await asyncio.gather(reconciliation, return_exceptions=True)
        executor.cancel_all()
        if runner.child is not None and runner.child.returncode is None:
            runner.child.kill()
            await runner.child.wait()
        try:
            await asyncio.wait_for(executor.wait_for_all(), 10)
        except (Exception, asyncio.CancelledError):
            pass
        if runner.working_dir is not None and runner.working_dir.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(runner.working_dir)],
                cwd=tmp_path / "repo",
                capture_output=True,
                timeout=15,
                check=False,
            )
            shutil.rmtree(runner.working_dir.parent, ignore_errors=True)
        await engine.dispose()


async def test_cancelled_semantic_cleanup_waits_for_git_and_records_settlement(
    tmp_path: Path,
) -> None:
    """Cancellation cannot detach the child or write a premature settlement."""
    await setup(tmp_path)
    process: subprocess.Popen[bytes] | None = None
    process_birth: float | None = None
    checkout: Path | None = None
    try:
        with (tmp_path / "owner.log").open("wb") as log:
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "cancellable-owner", str(tmp_path)],
                cwd=Path.cwd(),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=_child_environment(),
            )
        process_birth = psutil.Process(process.pid).create_time()
        deadline = time.monotonic() + 45
        while not (tmp_path / "cleanup-paused").exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError((tmp_path / "owner.log").read_text())
            await asyncio.sleep(0.01)
        assert (tmp_path / "cleanup-paused").exists()
        identity = json.loads((tmp_path / "cleanup-child").read_text())
        checkout = Path(identity["checkout"])
        child = exact_process(identity["pid"], identity["birth"])
        assert child is not None and child.status() == psutil.STATUS_STOPPED
        os.kill(process.pid, signal.SIGUSR1)
        await asyncio.sleep(0.2)
        assert process.poll() is None
        assert child.status() == psutil.STATUS_STOPPED
        receipts = await semantic_receipts(tmp_path)
        assert receipts[-1]["state"] == "workspace_cleanup"
        child.resume()
        assert await asyncio.to_thread(process.wait, 20) == 0
        assert exact_process(identity["pid"], identity["birth"]) is None
        receipts = await semantic_receipts(tmp_path)
        assert receipts[-1]["state"] == "workspace_settled"
        assert not checkout.exists()
    finally:
        if process is not None and process.poll() is None:
            if process_birth is not None and exact_process(process.pid, process_birth) is not None:
                os.killpg(process.pid, signal.SIGKILL)
            await asyncio.to_thread(process.wait, 10)
        if (tmp_path / "cleanup-child").exists():
            identity = json.loads((tmp_path / "cleanup-child").read_text())
            checkout = Path(identity["checkout"])
            child = exact_process(identity["pid"], identity["birth"])
            if child is not None:
                if child.status() == psutil.STATUS_STOPPED:
                    child.resume()
                child.kill()
                try:
                    await asyncio.to_thread(child.wait, 5)
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    pass
            assert exact_process(identity["pid"], identity["birth"]) is None
        if checkout is not None and checkout.parent.name.startswith(
            "orchestrator-submission-gate-"
        ):
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)],
                cwd=tmp_path / "repo",
                capture_output=True,
                timeout=15,
                check=False,
            )
            shutil.rmtree(checkout.parent, ignore_errors=True)


async def test_pause_signal_does_not_apply_while_cleanup_git_is_live(tmp_path: Path) -> None:
    await setup(tmp_path)
    process: subprocess.Popen[bytes] | None = None
    process_birth: float | None = None
    checkout: Path | None = None
    try:
        with (tmp_path / "owner.log").open("wb") as log:
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "owner", str(tmp_path)],
                cwd=Path.cwd(),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=_child_environment(),
            )
        process_birth = psutil.Process(process.pid).create_time()
        deadline = time.monotonic() + 45
        while not (tmp_path / "cleanup-paused").exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError((tmp_path / "owner.log").read_text())
            await asyncio.sleep(0.01)
        assert (tmp_path / "cleanup-paused").exists()
        identity = json.loads((tmp_path / "cleanup-child").read_text())
        checkout = Path(identity["checkout"])
        child = exact_process(identity["pid"], identity["birth"])
        assert child is not None and child.status() == psutil.STATUS_STOPPED
        process.kill()
        await asyncio.to_thread(process.wait, 10)
        await assert_resume_fenced_before_worktree_preparation(tmp_path)
        status, error = await process_pause(tmp_path, expect_fenced=True)
        assert status == "stopping"
        assert error is not None and "semantic workspace" in error
        assert child.status() == psutil.STATUS_STOPPED
        assert (await semantic_receipts(tmp_path))[-1]["operator_attention_required"] is True
    finally:
        if process is not None and process.poll() is None:
            if process_birth is not None and exact_process(process.pid, process_birth) is not None:
                os.killpg(process.pid, signal.SIGKILL)
            await asyncio.to_thread(process.wait, 10)
        if (tmp_path / "cleanup-child").exists():
            identity = json.loads((tmp_path / "cleanup-child").read_text())
            checkout = Path(identity["checkout"])
            child = exact_process(identity["pid"], identity["birth"])
            if child is not None:
                if child.status() == psutil.STATUS_STOPPED:
                    child.resume()
                child.kill()
                try:
                    await asyncio.to_thread(child.wait, 5)
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    pass
            assert exact_process(identity["pid"], identity["birth"]) is None
        if checkout is not None and checkout.parent.name.startswith(
            "orchestrator-submission-gate-"
        ):
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)],
                cwd=tmp_path / "repo",
                capture_output=True,
                timeout=15,
                check=False,
            )
            shutil.rmtree(checkout.parent, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in {"owner", "cancellable-owner"}:
        _observe_cleanup_spawn(Path(sys.argv[2]))
        asyncio.run(owner(Path(sys.argv[2]), cancellable=sys.argv[1] == "cancellable-owner"))
