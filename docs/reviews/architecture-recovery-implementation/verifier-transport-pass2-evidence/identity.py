import asyncio
import json
import tempfile
import pathlib
import hashlib
import shutil
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    output_record_payloads_view,
    StoredArtifactRef,
    BoundaryValidationError,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    StaticGraphAgentFactory,
    GraphEventStore,
    GraphMcpExecutionRegistry,
)
from orchestrator.graph_runtime.rejection_evidence import (
    replay_decision_answer_receipt,
    resolve_orchestrator_source_root,
)
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType
from orchestrator.runners import CodexServerAgent, ExecutionResult
from tests.integration.test_graph_decision_runtime import (
    _init_repo,
    _ordered_work_result_seed_events,
    _events_for_runner,
    _handshake_and,
    _tool_call,
    _turn_completed,
    ScriptedJsonRpcTransport,
)


async def probe(root, mode):
    repo = root / "repo"
    _init_repo(repo)
    engine = create_engine(root / "state.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    clock = FakeClock()
    controller = GraphController(sessions, clock, SequentialIdGenerator(), auto_dispatch=False)
    run_id = "identity-" + mode
    seeds = [
        e.model_copy(update={"run_id": run_id, "payload": {**e.payload, "run_id": run_id}})
        for e in _events_for_runner(
            _ordered_work_result_seed_events(include_semantic_output=False),
            AgentRunnerType.CODEX_SERVER,
        )
    ]
    result = await controller.handle_command(run_id, 0, "seed_compiled_events", {"events": seeds})
    assert not any(e.event_type == "command_rejected" for e in result.events)
    for command, payload in [
        ("accept_run", {}),
        ("start", {}),
        (
            "schedule_tick",
            {
                "base_snapshot_id": "work-result-base",
                "max_grants": 1,
                "priorities": {"worker-core": 100},
                "lease_seconds": 60,
            },
        ),
    ]:
        result = await controller.handle_command(
            run_id, result.projection_position, command, payload
        )
    item = next(
        i
        for i in result.outbox_items
        if i.kind == "agent_dispatch" and i.payload.get("node_id") == "worker-core"
    )
    facts = {}

    class Runner:
        def __init__(self):
            self.agent = None

        @property
        def info(self):
            from orchestrator.runners import AgentRunnerInfo, RunnerRuntimeObservationCapability

            return AgentRunnerInfo(
                agent_runner_type=AgentRunnerType.CODEX_SERVER,
                name="identity-adapter-probe",
                runtime_observation=RunnerRuntimeObservationCapability(
                    mode="non_process_owning",
                    reason="real adapter scripted transport runs in owned awaited task",
                ),
            )

        @property
        def execution_close_capability(self):
            from orchestrator.runners import RunnerExecutionCloseCapability

            return RunnerExecutionCloseCapability(
                supported=True,
                timeout_seconds=180,
                scope="owned_turn",
                observation="terminal_notification",
            )

        async def execute(
            self,
            context,
            on_checklist_update,
            on_submit,
            on_output=None,
            on_grade=None,
            on_agent_metadata=None,
            on_escalation=None,
        ):
            # The callback belongs to the real leased dispatch; malicious identity is supplied only to the actual adapter.
            facts["dispatch_execution_id"] = context.execution_id
            if mode == "wrong_execution":
                context = context.model_copy(update={"execution_id": "fabricated-execution"})
            else:
                clock.advance(100000)
                facts["pre_expire_projection"] = str(
                    (await controller.read_projection(run_id)).scheduling
                )
                expired = await controller.handle_command(
                    run_id,
                    await controller.current_position(run_id),
                    "schedule_tick",
                    {"base_snapshot_id": "work-result-base", "max_grants": 0},
                )
                facts["expiration_events"] = [e.event_type for e in expired.events]
                assert any(e.event_type == "lease_expired" for e in expired.events), facts
            facts["adapter_execution_id"] = context.execution_id
            transport = ScriptedJsonRpcTransport(
                _handshake_and(
                    _tool_call(
                        7,
                        "submit",
                        {"outputs": {"decision": {"status": "ready", "summary": "identity probe"}}},
                    ),
                    _turn_completed(),
                )
            )
            self.agent = CodexServerAgent(api_key=None, _environ={}, _transport=transport)
            try:
                await self.agent.execute(
                    context,
                    on_checklist_update,
                    on_submit,
                    on_output,
                    on_grade,
                    on_agent_metadata,
                    on_escalation,
                )
            except Exception as e:
                facts["exception_type"] = type(e).__name__
                facts["exception"] = str(e)
            facts["tool_response"] = next((m for m in transport.sent if m.get("id") == 7), None)
            return ExecutionResult(success=False, error="probe rejected stale/identity ingress")

        async def request_execution_close(self, request):
            assert self.agent is not None
            return await self.agent.request_execution_close(request)

        async def cancel(self):
            if self.agent:
                await self.agent.cancel()

    runner = Runner()

    def build(*args, **kwargs):
        return runner

    store = FilesystemArtifactStore(root / "artifacts")
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER, runner_builder=build),
        graph_mcp_registry=GraphMcpExecutionRegistry(),
        worktree_path=repo,
        artifact_store=store,
    )
    await executor.dispatch(item)
    await executor.wait_for_all(timeout_seconds=10)
    async with sessions() as s:
        events = await GraphEventStore(s).read_run(run_id)
    projection = await controller.read_projection(run_id)
    forbidden = [
        e
        for e in events
        if e.event_type
        in ["runner_submission_staged", "runner_execution_finalized", "graph_patch_applied"]
    ]
    assert not forbidden, forbidden
    decisions = [
        r
        for r in output_record_payloads_view(projection).values()
        if r.record_type == "decision_answer"
    ]
    assert not decisions
    response = facts.get("tool_response")
    assert response is not None and (
        response.get("error") or response.get("result", {}).get("success") is False
    ), facts
    restarted = GraphController(sessions, clock, SequentialIdGenerator(), auto_dispatch=False)
    again = await restarted.read_projection(run_id)
    assert projection.model_dump() == again.model_dump()
    facts.update(
        {
            "mode": mode,
            "forbidden_mutation_events": [],
            "decision_records": 0,
            "durable_events": [
                {"event_type": e.event_type, "payload": e.payload}
                for e in events
                if e.event_type
                in ["command_rejected", "decision_answer_rejected", "runner_recovery_requested"]
            ],
            "artifacts": [
                str(p.relative_to(root)) for p in (root / "artifacts").rglob("*") if p.is_file()
            ],
            "restart_projection_equal": True,
            "model_calls": 0,
        }
    )
    receipt = next(
        (
            e.payload.get("decision_answer_receipt_ref")
            for e in events
            if e.event_type == "decision_answer_rejected"
            and e.payload.get("decision_answer_receipt_ref")
        ),
        None,
    )
    if receipt is not None:
        replay_engine = create_engine(root / "replay.db")
        await init_db(replay_engine)
        try:
            replay = await replay_decision_answer_receipt(
                artifact_store=store,
                evidence_ref=StoredArtifactRef.model_validate(receipt),
                authorization_session_factory=sessions,
                isolated_session_factory=create_session_factory(replay_engine),
                run_id=run_id,
                worktree_path=resolve_orchestrator_source_root(),
                clock=FakeClock(),
                id_gen=SequentialIdGenerator(),
            )
            facts["protected_receipt_replay"] = replay.model_dump(mode="json")
            assert replay.original_status == "rejected"
        except BoundaryValidationError as error:
            facts["protected_receipt_replay_error"] = {
                "type": type(error).__name__,
                "message": str(error),
            }
        finally:
            await replay_engine.dispose()
    evidence = (
        pathlib.Path.cwd()
        / "docs/reviews/architecture-recovery-implementation/verifier-transport-pass2-evidence"
        / "identity-artifacts"
        / mode
    )
    evidence.mkdir(parents=True, exist_ok=True)
    facts["artifact_digests"] = {}
    for path in (root / "artifacts").rglob("*"):
        if path.is_file():
            target = evidence / path.relative_to(root / "artifacts")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            facts["artifact_digests"][str(path.relative_to(root / "artifacts"))] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    await engine.dispose()
    return facts


async def main():
    results = []
    with tempfile.TemporaryDirectory(prefix="independent-adapter-identity-") as d:
        for mode in ["wrong_execution", "expired_lease"]:
            root = pathlib.Path(d).resolve() / mode
            root.mkdir()
            results.append(await probe(root, mode))
            print(json.dumps(results[-1], default=str), flush=True)
    pathlib.Path("/private/tmp/verifier-transport-identity.json").write_text(
        json.dumps(results, indent=2, default=str) + "\n"
    )
    print(json.dumps(results, indent=2, default=str))
    assert not any("protected_receipt_replay_error" in row for row in results), (
        "adapter rejection receipts must independently reproduce their rejected status"
    )


asyncio.run(main())
