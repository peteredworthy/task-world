"""Recovery owns server metadata separately from disposable runner caches."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest

from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, GlobalConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.git import WorktreeManager, restore_baseline_worktree, snapshot
from orchestrator.graph import (
    ReliablePlanScenarioManifest,
    canonical_decision_v1_reliable_plan_scenario_manifest,
    execution_attempts_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphRunLifecycleService,
    OutboxDispatcher,
    ReliablePlanJoinedCaseRun,
    ReliablePlanQualificationRun,
    StaticGraphAgentFactory,
    prepare_frozen_evaluation_repository,
    qualify_reliable_plan_joined_run,
    read_graph_lifecycle_view,
    validate_bound_evaluation_worktree,
)
from orchestrator.runners import (
    ExecutionResult,
    SubmissionInvocation,
    SubmissionRejectedError,
    seed_default_agents,
)
from orchestrator.workflow import GraphRunDriver, SignalConsumer, WorkflowService
from tests.integration.test_graph_runner_recovery_dispatch import (
    DelayedRealRecoveryRestorer,
    FixedClock,
    PostSubmissionWriterFactory,
    PostSubmissionWriterRunner,
    _CrashBeforeRecoveryRestore,
    _RecoveryBoundaryCrash,
    _active_worker_lease,
    _init_repo,
)
from tests.integration.test_graph_run_driver import _create_graph_run, _routine
from tests.integration.test_graph_runner_e2e import SequentialIds, _seed_active_run
from tests.qualification_selection import validated_joined_evidence


pytestmark = pytest.mark.graph_qualification


async def test_production_recovery_preserves_generated_metadata_and_cleans_runner_residue(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    _init_repo(source)
    run_id = "metadata-recovery"
    worktree = WorktreeManager(source, tmp_path / "worktrees").ensure_exists(run_id).path
    with (source / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write(".claude/runner-residue.json\n")
    metadata_names = (".worktree-manifest.json", ".claude/settings.local.json")
    metadata = {name: (worktree / name).read_bytes() for name in metadata_names}
    engine = create_engine(tmp_path / "state.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    restorer = DelayedRealRecoveryRestorer()
    try:
        lease_snapshot = snapshot(worktree, "lease base")
        controller, lease = await _active_worker_lease(sessions, lease_snapshot.id, run_id=run_id)

        def runner_residue(path: Path) -> None:
            (path / "README.md").write_text("rejected candidate\n")
            (path / "runner-created.txt").write_text("remove rejected work\n")
            (path / ".claude" / "runner-residue.json").write_text("{}\n")

        runner = PostSubmissionWriterRunner(worktree, after_submit=runner_residue)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            PostSubmissionWriterFactory(runner),
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            runner_recovery_restorer=_CrashBeforeRecoveryRestore(),
        )
        dispatcher = OutboxDispatcher(sessions, executor, FixedClock())
        await dispatcher.dispatch_pending(
            run_id=run_id, allowed_kinds=frozenset({"agent_dispatch"})
        )
        await asyncio.wait_for(runner.submission_staged.wait(), timeout=5)
        # A real crash boundary leaves the request and outbox effect durable;
        # a new runtime owns a fresh lock and must safely redeliver it.
        with pytest.raises(_RecoveryBoundaryCrash):
            await executor.wait_for_all(timeout_seconds=10)
        attempt = execution_attempts_view(await controller.read_projection(run_id))[
            str(lease["execution_id"])
        ]
        assert attempt.state == "recovery_requested"
        worktree_lock = asyncio.Lock()
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            PostSubmissionWriterFactory(runner),
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            runner_recovery_restorer=restorer,
            worktree_execution_lock=worktree_lock,
        )
        dispatcher = OutboxDispatcher(sessions, executor, FixedClock())
        await dispatcher.dispatch_pending(run_id=run_id, allowed_kinds=frozenset({"runner_close"}))
        await dispatcher.dispatch_pending(
            run_id=run_id, allowed_kinds=frozenset({"snapshot_publish"})
        )
        recovery = next(
            item
            for item in await dispatcher.pending_items(run_id=run_id)
            if item.kind == "runner_recovery"
        )
        cancelled_restore = asyncio.create_task(executor.dispatch(recovery))
        assert await asyncio.to_thread(restorer.started.wait, 2)
        cancelled_restore.cancel()
        await asyncio.sleep(0.02)
        assert worktree_lock.locked()
        assert not cancelled_restore.done()
        restorer.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled_restore, timeout=3)
        assert restorer.completed.is_set()
        assert {name: (worktree / name).read_bytes() for name in metadata_names} == metadata
        # Cancellation drained the physical operation; durable redelivery
        # completes the same restore from its exact originally owned baseline.
        await dispatcher.dispatch_pending(
            run_id=run_id, allowed_kinds=frozenset({"runner_recovery"})
        )

        assert {name: (worktree / name).read_bytes() for name in metadata_names} == metadata
        assert (worktree / "README.md").read_text() == "baseline\n"
        assert not (worktree / "runner-created.txt").exists()
        assert not (worktree / ".claude" / "runner-residue.json").exists()
        recovered = execution_attempts_view(await controller.read_projection(run_id))[
            str(lease["execution_id"])
        ]
        assert recovered.state == "recovered"
        # The same durable baseline also serves overflow recovery, which
        # replaces every owned checkout path rather than enumerating changes.
        runner_residue(worktree)
        await asyncio.to_thread(
            restore_baseline_worktree,
            worktree,
            attempt.baseline_snapshot_id,
            expected_tree_sha=attempt.baseline_tree_sha,
        )
        assert {name: (worktree / name).read_bytes() for name in metadata_names} == metadata
        assert (worktree / "README.md").read_text() == "baseline\n"
        assert not (worktree / "runner-created.txt").exists()
        assert not (worktree / ".claude" / "runner-residue.json").exists()
    finally:
        restorer.release.set()
        await engine.dispose()


class RejectedAnswerRunner(PostSubmissionWriterRunner):
    """A joined collaborator exhausts the actual bounded callback contract."""

    async def execute(self, context: Any, on_checklist_update: Any, on_submit: Any, **_: Any):
        del on_checklist_update
        assert context.submission_contract is not None
        output = next(output for output in context.submission_contract.outputs if output.required)
        rejection: SubmissionRejectedError | None = None
        for attempt in (1, 2):
            try:
                await on_submit(
                    SubmissionInvocation(
                        execution_id=context.execution_id,
                        answer_attempt_id=f"rejected-answer-{attempt}",
                        transport_channel="codex_dynamic_tool",
                        transport_session_id="joined-rejected-answer",
                        transport_request_id=str(attempt),
                        arguments={"outputs": {output.port: {}}},
                    )
                )
            except SubmissionRejectedError as error:
                rejection = error
            else:
                raise AssertionError("an empty required decision must be rejected")
        assert rejection is not None
        return ExecutionResult(success=False, error=str(rejection))


async def test_graph_blocked_pause_quiesces_driver_that_has_not_returned(
    tmp_path: Path,
) -> None:
    """A driver's own blocked pause may cancel it before its wrapper returns."""
    engine = create_engine(tmp_path / "blocked-pause.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "blocked-pause-repo"
    _init_repo(repo)
    run_id = "blocked-pause-pending-driver"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    pause_enqueued = asyncio.Event()
    driver_cancelled = asyncio.Event()

    async def create_service(session: Any) -> WorkflowService:
        return WorkflowService(session)

    async def graph_runner(received_run_id: str) -> None:
        async with sessions() as session:
            await GraphRunLifecycleService(session).pause_run(
                received_run_id, reason="graph_blocked", error_detail="blocked before return"
            )
        pause_enqueued.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            driver_cancelled.set()
            raise

    consumer = SignalConsumer(sessions, create_service, graph_runner=graph_runner)
    try:
        await consumer.start()
        assert await consumer.arm_graph_run(run_id)
        await asyncio.wait_for(pause_enqueued.wait(), timeout=30)
        await asyncio.wait_for(driver_cancelled.wait(), timeout=30)
        async with asyncio.timeout(30):
            while True:
                async with sessions() as session:
                    view = await read_graph_lifecycle_view(session, run_id)
                if view.status == "paused":
                    break
                await asyncio.sleep(0.01)
        assert not consumer.graph_driver_ownership(run_id).owned
        assert view.last_error == "blocked before return"
    finally:
        await consumer.stop()
        await engine.dispose()


@pytest.mark.slow
@pytest.mark.xdist_group("decision_v1_joined_run")
@pytest.mark.timeout(300)
async def test_prepared_evaluation_recovery_allows_resume_and_keeps_tamper_refusal(
    tmp_path: Path,
    decision_v1_joined_run: ReliablePlanJoinedCaseRun,
) -> None:
    config = GlobalConfig.model_validate(
        {
            "paths": {
                "repos_dir": str(tmp_path / "repos"),
                "worktrees_dir": str(tmp_path / "worktrees"),
            }
        }
    )
    app = create_app(db_path=str(tmp_path / "state.db"), routine_dirs=[], global_config=config)
    app.state.codex_models_fn = lambda: ["gpt-5.6-sol", "gpt-5.6-luna"]

    async def qualify_from_executed_evidence(
        manifest: ReliablePlanScenarioManifest, *, root: Path
    ) -> ReliablePlanQualificationRun:
        if manifest != canonical_decision_v1_reliable_plan_scenario_manifest():
            raise ValueError("expected the canonical decision-v1 scenario manifest")
        return await qualify_reliable_plan_joined_run(
            manifest, validated_joined_evidence(decision_v1_joined_run), root=root
        )

    app.state.reliable_plan_qualifier = qualify_from_executed_evidence
    await init_db(app.state.engine)
    sessions = app.state.session_factory
    async with sessions() as session:
        await seed_default_agents(session)
        await session.commit()

    async def create_service(session):
        return WorkflowService(session)

    def runtime_builder(session_factory, clock, id_gen, **kwargs):
        controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)
        runner = RejectedAnswerRunner(Path(kwargs["worktree_path"]))
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER, runner_builder=lambda *args, **kwargs: runner
            ),
            worktree_path=kwargs["worktree_path"],
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        return controller, executor

    driver = GraphRunDriver(sessions, create_service, runtime_builder=runtime_builder)
    outcomes = []
    runner_finished = asyncio.Event()
    blocked_pause_received = asyncio.Event()

    async def graph_runner(run_id: str) -> None:
        try:
            outcomes.append(await driver.run(run_id))
        finally:
            runner_finished.set()

    class OutcomeBeforeBlockedPauseConsumer(SignalConsumer):
        async def _handle_pause(
            self,
            run_id: str,
            payload: dict[str, Any] | None,
            session: Any,
            service: WorkflowService,
            signal_position: int | None = None,
        ) -> None:
            if payload is not None and payload.get("reason") == "graph_blocked":
                blocked_pause_received.set()
                # The driver enqueues this pause before its final Git check.
                # Observe its outcome first, then let the real consumer apply
                # the already-enqueued signal and quiesce the run.
                await runner_finished.wait()
            await super()._handle_pause(run_id, payload, session, service, signal_position)

    consumer = OutcomeBeforeBlockedPauseConsumer(
        sessions,
        create_service,
        graph_runner=graph_runner,
        graph_safe_effect_drainer=driver.quiesce_run,
        workflow_preparer=app.state.graph_worktree_preparer.prepare,
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://recovery-proof", timeout=300
        ) as client:
            card = (await client.get("/api/runs/reliable-plan-evaluation/manifest")).json()
            for fixture in card["fixtures"]:
                prepare_frozen_evaluation_repository(
                    tmp_path / "repos" / fixture["case_id"], fixture["case_id"]
                )
            preflight = await client.post(
                "/api/runs/reliable-plan-evaluation/preflight",
                json={
                    "card_sha256": card["card_sha256"],
                    "selected_runner_type": "codex_server",
                    "cases": [
                        {"case_id": case["case_id"], "repo_name": case["case_id"], "branch": "main"}
                        for case in card["fixtures"]
                    ],
                },
            )
            assert preflight.status_code == 201, preflight.text
            qualifications = {
                case["create_request"]["reliable_plan_qualification_reference"]
                for case in preflight.json()["case_requests"]
            }
            assert len(qualifications) == len(preflight.json()["case_requests"]) == 5
            created = await client.post(
                "/api/runs", json=preflight.json()["case_requests"][0]["create_request"]
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            assert await app.state.graph_worktree_preparer.prepare(run_id)
            detail = (await client.get(f"/api/runs/{run_id}")).json()
            worktree = Path(detail["worktree_path"])
            metadata = {
                name: (worktree / name).read_bytes()
                for name in (".worktree-manifest.json", ".claude/settings.local.json")
            }
            await consumer.start()
            started = await client.post(f"/api/runs/{run_id}/start", json={})
            assert started.status_code == 202, started.text
            await asyncio.wait_for(runner_finished.wait(), timeout=120)
            for _ in range(200):
                detail_response = await client.get(f"/api/runs/{run_id}")
                assert detail_response.status_code == 200, detail_response.text
                detail = detail_response.json()
                if detail["status"] == "paused":
                    break
                await asyncio.sleep(0.05)
            assert detail["status"] == "paused", detail
            await consumer.stop()
            assert blocked_pause_received.is_set()
            assert len(outcomes) == 1 and not outcomes[0].completed, outcomes
            assert "evaluation_binding_invalid" not in str(detail["last_error"])
            event_response = await client.get(
                f"/api/runs/{run_id}/graph/events", params={"limit": 100}
            )
            assert event_response.status_code == 200, event_response.text
            events = event_response.json()
            event_types = [event["event_type"] for event in events]
            assert event_types.count("runner_baseline_recorded") == 1
            assert event_types.count("decision_answer_rejected") == 2
            assert event_types.count("runner_recovery_completed") == 1
            assert {name: (worktree / name).read_bytes() for name in metadata} == metadata
            async with sessions() as session:
                assert await validate_bound_evaluation_worktree(
                    session, run_id=run_id, worktree_path=worktree, now=datetime.now(UTC)
                )

            for name, content in metadata.items():
                (worktree / name).write_bytes(content + b" ")
                refused = await client.post(f"/api/runs/{run_id}/resume", json={})
                assert refused.status_code == 422, refused.text
                assert "metadata changed" in refused.text
                (worktree / name).write_bytes(content)
            task = worktree / "CASE_SPEC.md"
            task_bytes = task.read_bytes()
            task.write_bytes(task_bytes + b"unfrozen mutation\n")
            refused = await client.post(f"/api/runs/{run_id}/resume", json={})
            assert refused.status_code == 422 and "inputs changed" in refused.text
            task.write_bytes(task_bytes)
            extra = worktree / ".claude" / "untrusted.json"
            extra.write_text("{}\n")
            refused = await client.post(f"/api/runs/{run_id}/resume", json={})
            assert refused.status_code == 422 and "unexpected input" in refused.text
            extra.unlink()
            resumed = await client.post(f"/api/runs/{run_id}/resume", json={})
            # 202 proves queued API admission with the unchanged binding. No
            # consumer applies this request or grants a fresh model execution.
            assert resumed.status_code == 202, resumed.text
    finally:
        # Release a waiting pause handler if another assertion or cancellation
        # exits the test before the driver has returned.
        runner_finished.set()
        await consumer.stop()
        await app.state.engine.dispose()
