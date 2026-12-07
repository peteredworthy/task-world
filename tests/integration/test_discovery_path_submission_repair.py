"""Join generated discovery inputs, real decision compilation and adapter repair."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    DecisionCompilation,
    FakeClock,
    SequentialIdGenerator,
    compile_decision,
    execution_attempts_view,
    node_states_view,
    output_record_payloads_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    GraphMcpExecutionRegistry,
    OutboxDispatcher,
    StaticGraphAgentFactory,
)
from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.graph_runtime.prompts import _prompt_for_node
from orchestrator.runners import (
    CodexServerAgent,
    AgentRunnerInfo,
    ExecutionContext,
    RunnerRuntimeObservationCapability,
    SubmissionAcknowledgement,
    SubmissionInvocation,
    SubmissionRejectedError,
    SubmissionRejectionEvidence,
    seed_default_agents,
)
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.integration.test_graph_decision_runtime import (
    _dispatch_named_decision_node,
    _events_for_runner,
    _init_repo,
)
from tests.unit.test_initial_planning_decision import _durable_initial_events, _initial_context


@pytest.mark.graph_qualification
async def test_discovery_path_rejection_is_corrected_in_same_native_execution(
    tmp_path: Path,
) -> None:
    graph_context = _initial_context()
    contract = _submission_contract(graph_context)
    assert contract is not None
    answer = {
        "questions": ["Which parser seam owns the feature?"],
        "rationale": "Read the supplied specification before choosing implementation boundaries.",
        "paths_to_inspect": ["Preserve every committed input file and change only single.txt."],
    }
    messages = [
        _tool_call(10, "submit", {"outputs": {"decision": answer}}),
        _tool_call(
            11,
            "submit",
            {"outputs": {"decision": {**answer, "paths_to_inspect": ["docs/spec.md"]}}},
        ),
    ]
    transport = ScriptedJsonRpcTransport(_handshake_and(*messages, _turn_completed()))
    runner = CodexServerAgent(api_key=None, _transport=transport, _environ={})
    starts: list[None] = []
    invocations: list[SubmissionInvocation] = []
    accepted: list[DecisionCompilation] = []

    async def admit_start() -> None:
        starts.append(None)
        assert len(starts) == 1

    async def checklist(*_args: Any) -> None:
        return None

    async def submit(invocation: SubmissionInvocation) -> None:
        invocations.append(invocation)
        try:
            compiled = compile_decision(
                graph_context.graph_projection,
                node_id=graph_context.node_id,
                decision_request_id="bounded-discovery-request",
                base_graph_position=graph_context.graph_position,
                answer=invocation.arguments["outputs"]["decision"],
            )
        except ValueError as error:
            raise SubmissionRejectedError(
                SubmissionAcknowledgement(
                    disposition="rejected",
                    message=str(error),
                    execution_id=invocation.execution_id,
                    rejection_category="submission_format_rejected",
                    rejection_evidence=SubmissionRejectionEvidence(
                        category="submission_format_rejected", final_diagnostic=str(error)
                    ),
                )
            ) from error
        accepted.append(compiled)

    execution = ExecutionContext(
        run_id=graph_context.run_id,
        task_id=graph_context.node_id,
        execution_id=graph_context.execution_id,
        working_dir=str(tmp_path),
        prompt=_prompt_for_node(graph_context),
        requirements=[],
        node_kind="planner",
        node_role="planner",
        submission_contract=contract,
        before_model_start=admit_start,
    )
    result = await runner.execute(
        context=execution, on_checklist_update=checklist, on_submit=submit
    )

    assert result.success is True
    assert len(starts) == 1
    assert len(accepted) == 1
    assert len(invocations) == 2
    assert {invocation.execution_id for invocation in invocations} == {graph_context.execution_id}
    assert len({invocation.transport_session_id for invocation in invocations}) == 1
    assert sum(message.get("method") == "turn/start" for message in transport.sent) == 1
    feedback = next(message["result"] for message in transport.sent if message.get("id") == 10)
    assert feedback["success"] is False
    assert "same execution" in feedback["contentItems"][0]["text"]
    prompt = next(message for message in transport.sent if message.get("method") == "turn/start")
    assert "Call **submit** once" not in str(prompt)
    assert "paths_to_inspect" in str(prompt)
    assert accepted[0].decision_record.value.answer["paths_to_inspect"] == ["docs/spec.md"]


class _InjectedNativeDiscoveryRunner(CodexServerAgent):
    """Run the production adapter with a disposable in-process JSON-RPC peer."""

    @property
    def info(self) -> AgentRunnerInfo:
        return super().info.model_copy(
            update={
                "runtime_observation": RunnerRuntimeObservationCapability(
                    mode="non_process_owning",
                    reason="the injected JSON-RPC peer runs in this test process",
                )
            }
        )


@pytest.mark.graph_qualification
async def test_native_discovery_rejection_recovery_preserves_cause_and_never_redispatches(
    tmp_path: Path,
) -> None:
    await _exercise_native_discovery_repair(tmp_path, correct_after_rejection=False)


@pytest.mark.graph_qualification
async def test_native_discovery_correction_is_accepted_without_another_execution(
    tmp_path: Path,
) -> None:
    await _exercise_native_discovery_repair(tmp_path, correct_after_rejection=True)


async def _exercise_native_discovery_repair(
    tmp_path: Path,
    *,
    correct_after_rejection: bool,
) -> None:
    worktree = tmp_path / "discovery-worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "discovery.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await seed_default_agents(session)
        controller = GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        )
        run_id = "native-discovery-repair"
        seed_events = [
            event.model_copy(
                update={
                    "run_id": run_id,
                    "payload": {**event.payload, "run_id": run_id},
                }
            )
            for event in _events_for_runner(_durable_initial_events(), AgentRunnerType.CODEX_SERVER)
        ]
        seeded = await controller.handle_command(
            run_id, 0, "seed_compiled_events", {"events": seed_events}
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        await controller.handle_command(run_id, accepted.projection_position, "start")
        answer = {
            "questions": ["Which parser seam owns the feature?"],
            "rationale": "Inspect the supplied specification before choosing boundaries.",
            "paths_to_inspect": ["Preserve every committed input file and change only single.txt."],
        }
        messages = [_tool_call(10, "submit", {"outputs": {"decision": answer}})]
        if correct_after_rejection:
            messages.append(
                _tool_call(
                    11,
                    "submit",
                    {"outputs": {"decision": {**answer, "paths_to_inspect": ["docs/spec.md"]}}},
                )
            )
        transport = ScriptedJsonRpcTransport(_handshake_and(*messages, _turn_completed()))
        runner = _InjectedNativeDiscoveryRunner(api_key=None, _transport=transport, _environ={})
        artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
        await _dispatch_named_decision_node(
            controller=controller,
            sessions=sessions,
            run_id=run_id,
            node_id="planner-plan",
            worktree=worktree,
            artifacts=artifacts,
            registry=GraphMcpExecutionRegistry(),
            runner_builder=lambda _execution_id: runner,
            expected_attempt_state=("finalized" if correct_after_rejection else "recovered"),
        )

        def build_runner(
            _runner_type: AgentRunnerType,
            _runner_config: dict[str, Any],
            *,
            run_id: str,
            phase: str,
        ) -> CodexServerAgent:
            del run_id, phase
            return runner

        recovery_executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER, runner_builder=build_runner),
            worktree_path=worktree,
            artifact_store=artifacts,
        )
        for kinds in ({"snapshot_publish"}, {"runner_recovery"}):
            await OutboxDispatcher(sessions, recovery_executor, FakeClock()).dispatch_pending(
                run_id=run_id, allowed_kinds=frozenset(kinds)
            )
        projection = await controller.read_projection(run_id)
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
        assert len(execution_attempts_view(projection)) == 1
        assert sum(message.get("method") == "turn/start" for message in transport.sent) == 1
        assert not any(event.event_type == "runtime_retry_scheduled" for event in events)
        rejected = [event for event in events if event.event_type == "decision_answer_rejected"]
        assert len(rejected) == 1
        rejection_response = next(
            message["result"] for message in transport.sent if message.get("id") == 10
        )
        assert rejection_response["success"] is False
        assert "same execution" in rejection_response["contentItems"][0]["text"]
        decisions = [
            record
            for record in output_record_payloads_view(projection).values()
            if record.record_type == "decision_answer"
        ]
        if correct_after_rejection:
            assert node_states_view(projection)["planner-plan"] == "completed"
            assert len(decisions) == 1
            assert decisions[0].value.answer["paths_to_inspect"] == ["docs/spec.md"]
        else:
            assert node_states_view(projection)["planner-plan"] == "failed"
            assert not decisions
            recovery_request = next(
                event for event in events if event.event_type == "runner_recovery_requested"
            )
            recovery_completed = next(
                event for event in events if event.event_type == "runner_recovery_completed"
            )
            assert recovery_request.position < recovery_completed.position
            assert recovery_request.payload["reason"] == "submission_format_rejected"
            terminal_failure = next(
                event
                for event in events
                if event.event_type == "node_state_changed"
                and event.payload.get("trigger") == "semantic_correction_not_authorized"
            )
            reason = terminal_failure.payload["reason"]
            assert "another execution is not authorized" in reason
            assert recovery_request.payload["error_detail"] in reason
    finally:
        await engine.dispose()
