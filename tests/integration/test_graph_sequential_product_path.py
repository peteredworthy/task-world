"""Default-collected joined qualification for the supported sequential graph path.

Unlike the historical dynamic-graph E2E module, this test enters through the
public run APIs and lets the durable signal consumer own activation and the
production graph driver own graph creation and dispatch.  Only model behaviour
is deterministic.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
import json
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from orchestrator.api import create_app
from orchestrator.api.deps import make_service_factory
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineSource, load_routine_from_path
from orchestrator.db import (
    EventV2Model,
    GraphOutboxModel,
    RunRepository,
    commit_with_event_outbox,
    init_db,
)
from orchestrator.graph import (
    CheckResultRecord,
    FakeClock,
    MAX_EVENT_ENVELOPE_BYTES,
    ReliablePlanEvaluationConfig,
    VerificationReportRecord,
    build_projection,
    completion_decision_passed,
    edges_view,
    effective_active_node_ids_view,
    execution_attempts_view,
    file_state_records_view,
    input_bindings_for_node_view,
    input_bindings_view,
    iter_final_invariant_blockers,
    leases_view,
    node_kinds_view,
    node_payload_view,
    node_states_view,
    non_gap_planner_completion_contract_satisfied,
    output_record_payloads_view,
    projection_from_checkpoint,
    projection_to_checkpoint,
    ready_nodes_view,
    reduce_event,
    SequentialIdGenerator,
    task_region_snapshot_authority_view,
    task_states_view,
    task_units_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    RunnerOwnedProcessRegistry,
    SelectedRunnerGraphToolCatalog,
    StaticGraphAgentFactory,
    issue_reliable_plan_qualification,
    run_reliable_plan_product_path_scenarios,
)
from orchestrator.runners import (
    AgentRunner,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    SubmissionRejectedError,
)
from orchestrator.runners.types import (
    AgentMetadataCallback,
    AgentRunnerInfo,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    RunnerRuntimeObservationCapability,
    SubmissionInvocation,
    SubmitCallback,
)
from orchestrator.workflow import GraphRunDriver, SignalConsumer, WorkflowService

from tests.integration.git_helpers import _init_repo


pytestmark = pytest.mark.slow


ROUTINE_PATH = (
    Path(__file__).resolve().parents[2] / "routines" / "dynamic-graph-feature" / "routine.yaml"
)
QUALIFICATION_FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "graph" / "reliable_plan_fff4f6b7.json"
)


class _FastForwardLivenessClock:
    """Observe the staged watchdog horizon without sleeping for its duration."""

    def now(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=360)


def _assert_reliable_plan_checkpoint_parity(events: list[Any]) -> None:
    """Every durable split must reconstruct the same execution semantics."""
    uninterrupted = build_projection(events)
    active_ids = set(effective_active_node_ids_view(uninterrupted))
    expected_active_edges = {
        edge_id: edge
        for edge_id, edge in edges_view(uninterrupted).items()
        if edge.from_node_id in active_ids and edge.to_node_id in active_ids
    }
    expected_planner_completion = {
        node_id: non_gap_planner_completion_contract_satisfied(uninterrupted, node_id)
        for node_id, kind in node_kinds_view(uninterrupted).items()
        if kind == "planner"
        and (node_payload_view(uninterrupted, node_id) or {}).get("role") != "gap_planner"
    }
    expected = (
        effective_active_node_ids_view(uninterrupted),
        expected_active_edges,
        input_bindings_view(uninterrupted),
        task_region_snapshot_authority_view(uninterrupted),
        ready_nodes_view(uninterrupted),
        expected_planner_completion,
        completion_decision_passed(uninterrupted),
        list(iter_final_invariant_blockers(events, uninterrupted)),
    )

    # Seeding is one atomic command, so a production checkpoint cannot split
    # its node declarations from the routine-snapshot record they reference.
    first_checkpoint_split = next(
        index + 1
        for index, graph_event in enumerate(events)
        if graph_event.event_type == "run_lifecycle_changed"
        and graph_event.payload.get("to_state") == "active"
    )
    for split in range(first_checkpoint_split, len(events) + 1):
        prefix = build_projection(events[:split])
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        replayed = restored
        for graph_event in events[split:]:
            replayed = reduce_event(replayed, graph_event)
        replayed_active_ids = set(effective_active_node_ids_view(replayed))
        observed = (
            effective_active_node_ids_view(replayed),
            {
                edge_id: edge
                for edge_id, edge in edges_view(replayed).items()
                if edge.from_node_id in replayed_active_ids
                and edge.to_node_id in replayed_active_ids
            },
            input_bindings_view(replayed),
            task_region_snapshot_authority_view(replayed),
            ready_nodes_view(replayed),
            {
                node_id: non_gap_planner_completion_contract_satisfied(replayed, node_id)
                for node_id, kind in node_kinds_view(replayed).items()
                if kind == "planner"
                and (node_payload_view(replayed, node_id) or {}).get("role") != "gap_planner"
            },
            completion_decision_passed(replayed),
            list(iter_final_invariant_blockers(events, replayed)),
        )
        assert replayed == uninterrupted, split
        assert observed == expected, split


@pytest_asyncio.fixture(scope="module")
async def canonical_qualification(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Run the expensive canonical qualification once; issue fresh grants per app."""
    evaluation = ReliablePlanEvaluationConfig.model_validate(
        json.loads(QUALIFICATION_FIXTURE.read_text())
    )
    qualification_run = await run_reliable_plan_product_path_scenarios(
        evaluation.scenario_manifest,
        root=tmp_path_factory.mktemp("sequential-canonical-qualification"),
    )
    assert qualification_run.qualification.qualified
    return qualification_run


async def _issue_qualification_reference(app: Any, qualification_run: Any) -> str:
    async with app.state.session_factory() as session:
        grant = await issue_reliable_plan_qualification(
            session,
            qualification_run.qualification.manifest,
            qualification_run.projection,
            qualification_run.accepted_receipt_record_id,
            reference_factory=lambda: secrets.token_urlsafe(32),
        )
        await commit_with_event_outbox(session)
    return grant.reference


class _ScriptedAgent:
    def __init__(
        self,
        execute: Callable[..., Awaitable[ExecutionResult]],
        execution_contexts: list[ExecutionContext],
        cancel_callback: Callable[[], None] | None = None,
        close_observations: list[tuple[str, str]] | None = None,
        silent_after_close: asyncio.Event | None = None,
        silence_entered: asyncio.Event | None = None,
    ) -> None:
        self._execute = execute
        self._execution_contexts = execution_contexts
        self._cancel_callback = cancel_callback
        self._close_observations = close_observations
        self._silent_after_close = silent_after_close
        self._silence_entered = silence_entered
        self._close_request: RunnerExecutionCloseRequest | None = None
        self._active_execution_id: str | None = None

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            name="sequential-product-path",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="scripted sequential product-path runner stays in the executor task",
            ),
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        self._execution_contexts.append(context)
        self._active_execution_id = context.execution_id
        self._close_request = None
        result = await self._execute(
            context,
            on_submit,
            on_grade,
        )
        if self._close_request is not None and self._silent_after_close is not None:
            if self._silence_entered is not None:
                self._silence_entered.set()
            await self._silent_after_close.wait()
            return ExecutionResult(success=False)
        if self._close_request is not None and result.success:
            result.completion_cause = "terminal_answer_completed"
            result.completion_close_request_id = self._close_request.close_request_id
        return result

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match this scripted execution")
        if self._close_request is not None and self._close_request != request:
            raise ValueError("scripted execution already has a different close request")
        self._close_request = request
        if self._close_observations is not None:
            self._close_observations.append((request.execution_id, request.close_request_id))
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"scripted:{request.execution_id}",
            disposition="stop_sent",
        )

    async def cancel(self) -> None:
        if self._cancel_callback is not None:
            self._cancel_callback()
        return None


class _DecisionScriptedAgent:
    """Submit one typed decision through the trusted production ingress."""

    def __init__(
        self,
        answer_factory: Callable[[ExecutionContext], Awaitable[dict[str, Any]]],
        execution_contexts: list[ExecutionContext],
        *,
        cancel_callback: Callable[[], None] | None = None,
        silent_after_close: asyncio.Event | None = None,
        silence_entered: asyncio.Event | None = None,
        close_observations: list[tuple[str, str]] | None = None,
    ) -> None:
        self._answer_factory = answer_factory
        self._execution_contexts = execution_contexts
        self._cancel_callback = cancel_callback
        self._silent_after_close = silent_after_close
        self._silence_entered = silence_entered
        self._close_observations = close_observations
        self.terminal_close_calls = 0
        self._active_execution_id: str | None = None
        self._close_request: RunnerExecutionCloseRequest | None = None

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            name="decision-sequential-product-path",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="scripted decision runner stays in the executor task",
            ),
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self._execution_contexts.append(context)
        self._active_execution_id = context.execution_id
        self._close_request = None
        invocation = SubmissionInvocation(
            execution_id=context.execution_id,
            answer_attempt_id=f"decision-attempt-{context.execution_id}",
            transport_channel="codex_dynamic_tool",
            transport_session_id=f"decision-session-{context.execution_id}",
            transport_request_id=f"decision-request-{context.execution_id}",
            arguments={"outputs": await self._answer_factory(context)},
        )
        acknowledgement = await on_submit(invocation)
        assert acknowledgement is not None
        assert acknowledgement.disposition == "durably_staged", acknowledgement
        if self._close_request is not None and self._silent_after_close is not None:
            if self._silence_entered is not None:
                self._silence_entered.set()
            await self._silent_after_close.wait()
            return ExecutionResult(success=False)
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request is not None else None
            ),
            completion_close_request_id=(
                self._close_request.close_request_id if self._close_request is not None else None
            ),
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match this decision execution")
        if self._close_request is not None and self._close_request != request:
            raise ValueError("decision execution already has a different close request")
        self._close_request = request
        self.terminal_close_calls += 1
        if self._close_observations is not None:
            self._close_observations.append((request.execution_id, request.close_request_id))
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"decision-scripted:{request.execution_id}",
            disposition="stop_sent",
        )

    async def request_terminal_answer_completion(self) -> None:
        self.terminal_close_calls += 1

    async def cancel(self) -> None:
        if self._cancel_callback is not None:
            self._cancel_callback()
        return None


class _RecordingFactory:
    def __init__(self, scenario: str = "happy") -> None:
        self.scenario = scenario
        self.contexts: list[GraphDispatchContext] = []
        self.execution_contexts: list[ExecutionContext] = []
        self.effective_configs: dict[str, dict[str, Any]] = {}
        self.latched = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.staged_close_silence_entered = asyncio.Event()
        self.discovery_attempts = 0
        self.environment_worker_executions = 0
        self.environment_worker_mutations = 0
        self.environment_rejection: Any | None = None
        self.close_observations: list[tuple[str, str]] = []
        self._building_context: GraphDispatchContext | None = None
        self._tool_catalog = SelectedRunnerGraphToolCatalog(
            AgentRunnerType.CODEX_SERVER,
            {"model": "controller-base-model", "reasoning_effort": "low"},
        )
        self._static = StaticGraphAgentFactory(
            AgentRunnerType.CODEX_SERVER,
            {"model": "controller-base-model", "reasoning_effort": "low"},
            graph_tool_catalog=self._tool_catalog,
            runner_builder=self._build_runner,
        )

    def preflight(
        self,
        _context: GraphDispatchContext,
        execution_context: ExecutionContext,
        *,
        graph_mcp_available: bool,
    ) -> None:
        self._static.preflight(
            _context,
            execution_context,
            graph_mcp_available=graph_mcp_available,
        )

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        self.contexts.append(context)
        self._building_context = context
        try:
            return self._static.create_runner(context)
        finally:
            self._building_context = None

    def _build_runner(
        self,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any],
        *,
        run_id: str,
        phase: str,
    ) -> AgentRunner:
        del run_id, phase
        assert runner_type == AgentRunnerType.CODEX_SERVER
        context = self._building_context
        assert context is not None
        self.effective_configs[context.node_id] = dict(runner_config)
        if context.node_kind == "planner":
            silence_after_close = (
                self.cancelled
                if self.scenario == "silent_close" and context.node_id == "planner-h1"
                else None
            )
            return _ScriptedAgent(
                partial(
                    _plan_reliable_horizon,
                    base_graph_position=context.graph_position,
                    dispatch_context=context,
                    scenario=self.scenario,
                ),
                self.execution_contexts,
                close_observations=self.close_observations,
                cancel_callback=(self.cancelled.set if silence_after_close is not None else None),
                silent_after_close=silence_after_close,
                silence_entered=(
                    self.staged_close_silence_entered if silence_after_close is not None else None
                ),
            )
        if context.node_kind == "worker":
            if context.node_payload.get("semantic_stage") == "discovery":
                if self.scenario == "oversized":
                    return _ScriptedAgent(
                        partial(_discover_oversized, factory=self),
                        self.execution_contexts,
                    )
                return _ScriptedAgent(_discover, self.execution_contexts)
            if (
                self.scenario in {"cancel", "restart_latch"}
                and context.node_id == "worker-batch-1"
                and not self.cancelled.is_set()
            ):
                return _ScriptedAgent(
                    partial(_latch, factory=self),
                    self.execution_contexts,
                    cancel_callback=self.cancelled.set,
                )
            if self.scenario == "environment_blockage" and context.node_id == "worker-batch-1":
                return _ScriptedAgent(
                    partial(_build_across_environment_blockage, factory=self),
                    self.execution_contexts,
                )
            return _ScriptedAgent(_build, self.execution_contexts)
        if context.node_kind == "verifier":
            return _ScriptedAgent(
                partial(_verify, scenario=self.scenario),
                self.execution_contexts,
            )
        raise AssertionError(f"unexpected model-backed node: {context.node_kind}")


def _scripted_decision_evidence(prompt: str, *, verifier: bool) -> dict[str, Any]:
    """Read only the selectors offered in the rendered decision packet."""
    marker = "Verification decision packet:\n" if verifier else "Decision packet:\n"
    packet, _ = json.JSONDecoder().raw_decode(prompt.split(marker, maxsplit=1)[1])
    return packet["bound_evidence"]


class _DecisionRecordingFactory(_RecordingFactory):
    """Deterministic decision-v1 behavior for the joined production driver."""

    def __init__(self, case: str) -> None:
        self.decision_v1 = True
        self.decision_case = case
        self.amendment_requested = False
        self.batch_verifications: dict[str, int] = {}
        super().__init__(f"decision-{case}")

    def _build_runner(
        self,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any],
        *,
        run_id: str,
        phase: str,
    ) -> AgentRunner:
        del run_id, phase
        assert runner_type == AgentRunnerType.CODEX_SERVER
        context = self._building_context
        assert context is not None
        self.effective_configs[context.node_id] = dict(runner_config)
        stage = context.node_payload.get("semantic_stage")
        silence_after_close = (
            self.cancelled
            if self.decision_case == "silent_close" and stage == "successor_planning"
            else None
        )
        return _DecisionScriptedAgent(
            partial(self._answer, stage=stage, batch=context.node_payload.get("declared_batch_id")),
            self.execution_contexts,
            cancel_callback=self.cancelled.set if silence_after_close is not None else None,
            silent_after_close=silence_after_close,
            silence_entered=(
                self.staged_close_silence_entered if silence_after_close is not None else None
            ),
            close_observations=self.close_observations,
        )

    async def _answer(
        self, context: ExecutionContext, *, stage: object, batch: object
    ) -> dict[str, Any]:
        if stage == "initial_planning":
            return {
                "decision": {
                    "questions": ["Which bounded implementation plan should be verified?"],
                    "rationale": "The runtime supplied the feature scope and requirement.",
                    "paths_to_inspect": ["docs/dynamic-smoke.md"],
                }
            }
        if stage == "discovery":
            return {
                "semantic_artifact": {
                    "summary": "A bounded implementation plan.",
                    "batches": self._plan_batches(),
                }
            }
        if stage == "successor_planning":
            return {"decision": self._successor_answer()}
        if stage in {"effectful_batch", "corrective_work"} and context.node_kind == "worker":
            output = Path(context.working_dir) / "docs/graph-approach/decision-smoke-output.txt"
            output.parent.mkdir(parents=True, exist_ok=True)
            prior = output.read_text(encoding="utf-8") if output.exists() else ""
            output.write_text(f"{prior}{context.node_id}: decision-smoke\n", encoding="utf-8")
            return {
                "decision": {
                    "status": "ready",
                    "summary": "The committed batch candidate is ready.",
                }
            }
        if stage in {"plan_verification", "final_audit"} or context.node_kind == "verifier":
            bound_evidence = _scripted_decision_evidence(context.prompt, verifier=True)
            aliases = [item["alias"] for item in bound_evidence["obligations"]]
            assert aliases, context.prompt
            fail_first_core = False
            if (
                self.decision_case in {"unit_revision", "mixed-recovery"}
                and stage == "effectful_batch"
            ):
                count = self.batch_verifications.get(context.node_id, 0) + 1
                self.batch_verifications[context.node_id] = count
                fail_first_core = batch == "core" and count == 1
            fail_first_audit = (
                self.decision_case == "mixed-recovery"
                and stage == "final_audit"
                and not any(
                    prior.node_payload.get("semantic_stage") == "gap_planning"
                    for prior in self.contexts
                )
            )
            failed = fail_first_core or fail_first_audit
            return {
                "decision": {
                    "findings": [
                        {
                            "obligation": alias,
                            "grade": "F" if failed else "A",
                            "reason": (
                                "The exact bound evidence fails this obligation."
                                if failed
                                else "The exact bound evidence satisfies the obligation."
                            ),
                            "evidence": [],
                        }
                        for alias in aliases
                    ]
                }
            }
        if stage == "gap_planning" and self.decision_case == "mixed-recovery":
            bound_evidence = _scripted_decision_evidence(context.prompt, verifier=False)
            evidence = sorted(bound_evidence["evidence_aliases"])
            scope = sorted(item["alias"] for item in bound_evidence["scope_item_choices"])
            assert evidence and scope, context.prompt
            return {
                "decision": {
                    "disposition": "corrective_work",
                    "diagnosis": "The run-wide audit rejected the first landing evidence.",
                    "remedy": "Repair the audited output within the approved scope.",
                    "scope_items_to_repair": scope,
                    "evidence": evidence,
                }
            }
        raise AssertionError(f"unexpected decision-v1 stage: {stage!r}")

    def _plan_batches(self) -> list[dict[str, Any]]:
        batches = [
            {
                "key": "core",
                "objective": "Implement the bounded core change.",
                "scope": ["docs/graph-approach/decision-smoke-output.txt"],
                "requirements": ["r1"],
                "acceptance": ["The core candidate is present."],
                "checks": [
                    {
                        "name": "core check",
                        "command_definition": {"argv": ["sh", "-c", "true"]},
                    }
                ],
            }
        ]
        if self.decision_case in {"dependent", "unit_revision"}:
            batches.append(
                {
                    "key": "api",
                    "objective": "Complete the dependent API change.",
                    "scope": ["docs/graph-approach/decision-smoke-output.txt"],
                    "requirements": ["r1"],
                    "depends_on": ["core"],
                    "acceptance": ["The dependent candidate is present."],
                    "checks": [
                        {
                            "name": "api check",
                            "command_definition": {"argv": ["sh", "-c", "true"]},
                        }
                    ],
                }
            )
        return batches

    def _successor_answer(self) -> dict[str, Any]:
        if self.decision_case == "amendment" and not self.amendment_requested:
            self.amendment_requested = True
            return {
                "disposition": "revise_plan",
                "reason": "Add the dependent API batch before execution.",
                "amendment": {
                    "additional_batches": [
                        {
                            "key": "api",
                            "objective": "Complete the dependent API change.",
                            "scope": ["docs/graph-approach/decision-smoke-output.txt"],
                            "requirements": ["r1"],
                            "depends_on": ["core"],
                            "acceptance": ["The amended dependent candidate is present."],
                            "checks": [
                                {
                                    "name": "api check",
                                    "command_definition": {"argv": ["sh", "-c", "true"]},
                                }
                            ],
                        }
                    ]
                },
            }
        return {"disposition": "proceed", "implementation_notes": "Execute the bound batch."}


class _FinalAuditSourceFactory(_DecisionRecordingFactory):
    """Introduce source drift after the final check and before auditor execution."""

    def __init__(self, *, drift: bool) -> None:
        super().__init__("one-batch")
        self.drift = drift
        self.audit_node_id: str | None = None
        self.accepted_bytes: bytes | None = None
        self.auditor_bytes: bytes | None = None
        self.accepted_tree: str | None = None
        self.branch_tree: str | None = None

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        if (
            context.node_payload.get("semantic_stage") == "final_audit"
            and self.audit_node_id is None
        ):
            projection = context.graph_projection
            binding = input_bindings_for_node_view(projection, context.node_id)[
                "dynamic_feature_acceptance"
            ]
            assert len(binding.record_ids) == 1
            check = output_record_payloads_view(projection)[binding.record_ids[0]]
            assert isinstance(check, CheckResultRecord)
            assert check.value.status == check.value.classification == "passed"
            assert check.value.execution_snapshot_id == context.base_snapshot_id
            files = file_state_records_view(projection)
            states = [
                files[record_id]
                for record_id in check.file_state_record_ids
                if record_id in files and files[record_id].snapshot_id == context.base_snapshot_id
            ]
            assert len(states) == 1
            state = states[0]
            assert state.git is not None
            assert state.git.commit_sha is not None
            assert state.git.tree_sha is not None
            expected = subprocess.run(
                ["git", "show", f"{state.git.commit_sha}:README.md"],
                cwd=context.worktree_path,
                check=True,
                capture_output=True,
            ).stdout
            target = Path(context.worktree_path) / "README.md"
            assert target.read_bytes() == expected
            self.audit_node_id = context.node_id
            self.accepted_bytes = expected
            self.accepted_tree = state.git.tree_sha
            self.branch_tree = subprocess.run(
                ["git", "rev-parse", "HEAD^{tree}"],
                cwd=context.worktree_path,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            if self.drift:
                target.write_bytes(expected + b"\nDRIFT AFTER FINAL CHECK\n")
        return super().create_runner(context)

    async def _answer(
        self, context: ExecutionContext, *, stage: object, batch: object
    ) -> dict[str, Any]:
        if stage == "final_audit":
            self.auditor_bytes = (Path(context.working_dir) / "README.md").read_bytes()
        return await super()._answer(context, stage=stage, batch=batch)


def _batch_macro(horizon: int, *, check_command: str = "true") -> dict[str, Any]:
    return {
        "macro": "create_effectful_batch",
        "args": {
            "region_id": f"batch-{horizon}",
            "batch_id": f"batch-{horizon}",
            "plan_source_node_id": "worker-discovery",
            "plan_verification_source_node_id": "verifier-plan",
            "worker_id": f"worker-batch-{horizon}",
            "verifier_id": f"verifier-batch-{horizon}",
            "semantic_schema_id": "reliable-plan-implementation-plan",
            "semantic_schema_version": 1,
            "objective": f"Implement declared batch {horizon}.",
            "acceptance": [f"batch {horizon} independently passes"],
            "requirement_source_node_ids": ["requirement-dynamic-feature-acceptance"],
            "checks": [
                {
                    "check_id": f"check-batch-{horizon}",
                    "command_definition": {
                        "id": f"check-batch-{horizon}",
                        "cmd": check_command,
                    },
                }
            ],
            "rubric": ["dynamic_feature_acceptance is satisfied"],
            "planning_horizon": horizon,
        },
    }


def _final_audit_and_gate_ops(
    *, batch_one_verifier: str = "verifier-batch-1"
) -> list[dict[str, Any]]:
    batch_inputs = [
        {
            "port": f"verification_report_batch_{batch}",
            "direction": "input",
            "schema": "VerificationReport",
            "required": True,
        }
        for batch in (1, 2)
    ]
    ops: list[dict[str, Any]] = [
        {
            "op": "create_node",
            "node": {
                "node_id": "final-acceptance",
                "kind": "check",
                "role": "acceptance_gate",
                "state": "planned",
                "semantic_stage": "final_acceptance",
                "task_region_id": "batch-2",
                "command_binding": "dynamic_feature_acceptance",
                "inputs": batch_inputs,
                "outputs": [
                    {
                        "port": "check_result",
                        "direction": "output",
                        "schema": "CheckResult",
                        "required": True,
                    }
                ],
            },
        },
        {
            "op": "create_node",
            "node": {
                "node_id": "final-audit",
                "kind": "verifier",
                "role": "verifier",
                "state": "planned",
                "semantic_stage": "final_audit",
                "task_region_id": "batch-2",
                "inputs": [
                    *batch_inputs,
                    {
                        "port": "dynamic_feature_acceptance",
                        "direction": "input",
                        "schema": "CheckResult",
                        "required": True,
                    },
                ],
                "outputs": [
                    {
                        "port": "verification_report",
                        "direction": "output",
                        "schema": "VerificationReport",
                        "required": True,
                    }
                ],
            },
        },
        {
            "op": "create_node",
            "node": {
                "node_id": "final-gate",
                "kind": "final_gate",
                "role": "final_gate",
                "state": "planned",
                "task_region_id": "batch-2",
                "declared_batch_ids": ["batch-1", "batch-2"],
                "inputs": [
                    *batch_inputs,
                    {
                        "port": "dynamic_feature_acceptance",
                        "direction": "input",
                        "schema": "CheckResult",
                        "required": True,
                    },
                    {
                        "port": "verification_report_final_audit",
                        "direction": "input",
                        "schema": "VerificationReport",
                        "required": True,
                    },
                ],
            },
        },
    ]
    for batch in (1, 2):
        source = batch_one_verifier if batch == 1 else f"verifier-batch-{batch}"
        for target, port in (
            ("final-acceptance", f"verification_report_batch_{batch}"),
            ("final-audit", f"verification_report_batch_{batch}"),
            ("final-gate", f"verification_report_batch_{batch}"),
        ):
            ops.append(
                {
                    "op": "create_edge",
                    "edge_id": f"edge-batch-{batch}-to-{target}",
                    "from_node_id": source,
                    "from_port": "verification_report",
                    "to_node_id": target,
                    "to_port": port,
                    "required": True,
                    "accepted_record_selector": {
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                        "outcome": "passed",
                    },
                }
            )
    for target in ("final-audit", "final-gate"):
        ops.append(
            {
                "op": "create_edge",
                "edge_id": f"edge-final-acceptance-to-{target}",
                "from_node_id": "final-acceptance",
                "from_port": "check_result",
                "to_node_id": target,
                "to_port": "dynamic_feature_acceptance",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            }
        )
    ops.append(
        {
            "op": "create_edge",
            "edge_id": "edge-final-audit-to-final-gate",
            "from_node_id": "final-audit",
            "from_port": "verification_report",
            "to_node_id": "final-gate",
            "to_port": "verification_report_final_audit",
            "required": True,
            "accepted_record_selector": {
                "record_type": "verification_report",
                "schema": "VerificationReport",
                "outcome": "passed",
            },
        }
    )
    return ops


async def _plan_reliable_horizon(
    context: ExecutionContext,
    on_submit: SubmitCallback,
    _on_grade: GradeCallback | None,
    *,
    base_graph_position: int,
    dispatch_context: GraphDispatchContext,
    scenario: str,
) -> ExecutionResult:
    assert context.graph_patch_callback is not None
    if context.node_id == "planner-s-01":
        invocations = [
            {
                "macro": "create_discovery_region",
                "args": {
                    "region_id": "discovery",
                    "worker_id": "worker-discovery",
                    "semantic_schema_id": "reliable-plan-implementation-plan",
                    "semantic_schema_version": 1,
                    "objective": "Discover a bounded two-batch implementation plan.",
                    "acceptance": ["the plan declares exactly two independently testable batches"],
                    "requirement_source_node_ids": ["requirement-dynamic-feature-acceptance"],
                },
            },
            {
                "macro": "create_plan_verification",
                "args": {
                    "region_id": "discovery",
                    "verifier_id": "verifier-plan",
                    "artifact_source_node_id": "worker-discovery",
                    "semantic_schema_id": "reliable-plan-implementation-plan",
                    "semantic_schema_version": 1,
                    "objective": "Verify the discovered implementation plan.",
                    "acceptance": ["both batches cover the bound requirement"],
                    "rubric": ["dynamic_feature_acceptance maps to both declared batches"],
                    "requirement_source_node_ids": ["requirement-dynamic-feature-acceptance"],
                },
            },
            {
                "macro": "create_successor_planner",
                "args": {
                    "region_id": "discovery",
                    "node_id": "planner-h1",
                    "evidence_source_node_id": "verifier-plan",
                    "evidence_source_port": "verification_report",
                    "planning_horizon": 1,
                },
            },
        ]
        ops: list[dict[str, Any]] = []
        patch_id = "reliable-plan-skeleton"
    elif context.node_id.startswith("planner-gap-"):
        records = output_record_payloads_view(dispatch_context.graph_projection).values()
        failed_verification = next(
            record
            for record in records
            if record.record_type == "verification_report"
            and record.producer_node_id == "verifier-batch-1"
            and getattr(record.value, "outcome", None) == "failed"
        )
        failed_check = next(
            record
            for record in records
            if record.record_type == "check_result"
            and record.producer_node_id == "check-batch-1"
            and getattr(record.value, "status", None) == "failed"
        )
        classified_gap_id = f"classified-gap-{dispatch_context.execution_id}"
        invocations = [
            {
                "macro": "retire_or_supersede",
                "args": {
                    "target_id": "planner-h2-original",
                    "action": "retire",
                },
            },
            {
                "macro": "create_corrective_region",
                "args": {
                    "region_id": "corrective_work_region",
                    "worker_id": "worker-corrective-batch-1",
                    "verifier_id": "verifier-corrective-batch-1",
                    "candidate_id": "candidate-corrective-batch-1",
                    "objective": "Correct the exact failed batch-one evidence.",
                    "access_mode": "write",
                    "acceptance": ["batch 1 independently passes after correction"],
                    "rubric": ["dynamic_feature_acceptance is satisfied"],
                    "classified_gap_source_node_id": context.node_id,
                    "failed_verification_source_node_id": "verifier-batch-1",
                    "failed_check_source_node_ids": ["check-batch-1"],
                    "failed_verification_record_id": failed_verification.record_id,
                    "failed_check_record_ids": [failed_check.record_id],
                    "classified_gap_record_id": classified_gap_id,
                    "base_snapshot_selection": "rejected_candidate",
                    "base_snapshot_candidate_id": failed_verification.candidate_id,
                    "declared_batch_id": "batch-1",
                    "planning_horizon": 1,
                    "checks": [
                        {
                            "check_id": "check-corrective-batch-1",
                            "command_definition": {
                                "id": "check-corrective-batch-1",
                                "cmd": "true",
                            },
                        }
                    ],
                },
            },
            {
                "macro": "create_successor_planner",
                "args": {
                    "region_id": "corrective_work_region",
                    "node_id": "planner-h2",
                    "evidence_source_node_id": "verifier-corrective-batch-1",
                    "evidence_source_port": "verification_report",
                    "planning_horizon": 2,
                },
            },
        ]
        ops = []
        patch_id = "reliable-plan-batch-1-correction"
    else:
        horizon = 2 if context.node_id == "planner-h2" else 1
        check_command = "false" if scenario == "correction" and horizon == 1 else "true"
        invocations = [_batch_macro(horizon, check_command=check_command)]
        ops = (
            _final_audit_and_gate_ops(
                batch_one_verifier=(
                    "verifier-corrective-batch-1"
                    if scenario == "correction"
                    else "verifier-batch-1"
                )
            )
            if horizon == 2
            else []
        )
        if horizon == 1:
            if scenario == "correction":
                # The nonfinal horizon still materializes its passed-evidence
                # successor atomically. A failed batch leaves it unbound while
                # the separately failed-evidence-gated gap planner runs.
                invocations.append(
                    {
                        "macro": "create_successor_planner",
                        "args": {
                            "region_id": "batch-1",
                            "node_id": "planner-h2-original",
                            "evidence_source_node_id": "verifier-batch-1",
                            "evidence_source_port": "verification_report",
                            "planning_horizon": 2,
                        },
                    }
                )
                ops.extend(
                    [
                        {
                            "op": "create_node",
                            "node": {
                                "node_id": "planner-gap-batch-1",
                                "kind": "planner",
                                "role": "gap_planner",
                                "state": "planned",
                                "task_region_id": "batch-1",
                                "planning_horizon": 1,
                                "inputs": [
                                    {
                                        "port": "verification_report",
                                        "direction": "input",
                                        "schema": "VerificationReport",
                                        "required": True,
                                    },
                                    {
                                        "port": "check_result",
                                        "direction": "input",
                                        "schema": "CheckResult",
                                        "required": True,
                                    },
                                ],
                            },
                        },
                        {
                            "op": "create_edge",
                            "edge_id": "edge-verifier-batch-1-to-planner-gap-batch-1",
                            "from_node_id": "verifier-batch-1",
                            "from_port": "verification_report",
                            "to_node_id": "planner-gap-batch-1",
                            "to_port": "verification_report",
                            "required": True,
                            "accepted_record_selector": {
                                "record_type": "verification_report",
                                "schema": "VerificationReport",
                                "outcome": "failed",
                            },
                            "prompt_hydration_policy": "structured_json",
                        },
                        {
                            "op": "create_edge",
                            "edge_id": "edge-check-batch-1-to-planner-gap-batch-1",
                            "from_node_id": "check-batch-1",
                            "from_port": "check_result",
                            "to_node_id": "planner-gap-batch-1",
                            "to_port": "check_result",
                            "required": True,
                            "accepted_record_selector": {
                                "record_type": "check_result",
                                "schema": "CheckResult",
                                "status": "failed",
                            },
                            "prompt_hydration_policy": "structured_json",
                        },
                    ]
                )
            else:
                invocations.append(
                    {
                        "macro": "create_successor_planner",
                        "args": {
                            "region_id": "batch-1",
                            "node_id": "planner-h2",
                            "evidence_source_node_id": "verifier-batch-1",
                            "evidence_source_port": "verification_report",
                            "planning_horizon": 2,
                        },
                    }
                )
        patch_id = f"reliable-plan-horizon-{horizon}"
    feedback = await context.graph_patch_callback(
        {
            "patch_id": patch_id,
            "base_graph_position": base_graph_position,
            "ops": ops,
            "macro_invocations": invocations,
        }
    )
    assert "accepted" in feedback.lower(), feedback
    await on_submit()
    return ExecutionResult(success=True)


async def _discover(
    _context: ExecutionContext,
    on_submit: SubmitCallback,
    _on_grade: GradeCallback | None,
) -> ExecutionResult:
    acknowledgement = await on_submit(
        {
            "outputs": {
                "semantic_artifact": {
                    "summary": "Two bounded, sequential implementation batches.",
                    "batches": [
                        {
                            "batch_id": "batch-1",
                            "objective": "Create the first independently accepted change.",
                            "acceptance": ["batch 1 passes its check and verifier"],
                        },
                        {
                            "batch_id": "batch-2",
                            "objective": "Create the second independently accepted change.",
                            "acceptance": ["batch 2 passes its check and verifier"],
                        },
                    ],
                }
            }
        }
    )
    assert acknowledgement is not None
    return ExecutionResult(success=True)


async def _discover_oversized(
    _context: ExecutionContext,
    on_submit: SubmitCallback,
    _on_grade: GradeCallback | None,
    *,
    factory: _RecordingFactory,
) -> ExecutionResult:
    factory.discovery_attempts += 1
    await on_submit(
        {
            "outputs": {
                "semantic_artifact": {
                    "summary": "x" * (MAX_EVENT_ENVELOPE_BYTES * 2),
                    "batches": [
                        {
                            "batch_id": "batch-1",
                            "objective": "This record cannot fit the event envelope.",
                            "acceptance": ["the impossible contract terminalizes"],
                        }
                    ],
                }
            }
        }
    )
    return ExecutionResult(success=True)


async def _latch(
    _context: ExecutionContext,
    _on_submit: SubmitCallback,
    _on_grade: GradeCallback | None,
    *,
    factory: _RecordingFactory,
) -> ExecutionResult:
    factory.latched.set()
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


async def _build(
    context: ExecutionContext,
    on_submit: SubmitCallback,
    _on_grade: GradeCallback | None,
) -> ExecutionResult:
    output = Path(context.working_dir) / "docs/graph-approach/dynamic-smoke-output.txt"
    output.parent.mkdir(parents=True, exist_ok=True)
    prior = output.read_text() if output.exists() else ""
    output.write_text(f"{prior}{context.node_id}: dynamic-smoke\n")
    await on_submit()
    return ExecutionResult(success=True)


async def _build_across_environment_blockage(
    context: ExecutionContext,
    on_submit: SubmitCallback,
    _on_grade: GradeCallback | None,
    *,
    factory: _RecordingFactory,
) -> ExecutionResult:
    """Build once, then resubmit the exactly restored candidate after repair."""
    factory.environment_worker_executions += 1
    output = Path(context.working_dir) / "docs/graph-approach/dynamic-smoke-output.txt"
    if factory.environment_worker_executions == 1:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("worker-batch-1: dynamic-smoke\n", encoding="utf-8")
        factory.environment_worker_mutations += 1
        try:
            await on_submit()
        except SubmissionRejectedError as exc:
            factory.environment_rejection = exc.acknowledgement
        else:
            raise AssertionError("environment-blocked submission unexpectedly passed")
        return ExecutionResult(success=True)

    assert factory.environment_worker_executions == 2
    assert output.read_text(encoding="utf-8") == "worker-batch-1: dynamic-smoke\n"
    await on_submit()
    return ExecutionResult(success=True)


async def _verify(
    context: ExecutionContext,
    on_submit: SubmitCallback,
    on_grade: GradeCallback | None,
    *,
    scenario: str,
) -> ExecutionResult:
    assert on_grade is not None
    if context.requirements:
        requirement_id = context.requirements[0].partition(":")[0]
        grade = "C" if scenario == "correction" and context.node_id == "verifier-batch-1" else "A"
        await on_grade(
            requirement_id,
            grade,
            "candidate and check evidence satisfy the requirement",
        )
    await on_submit()
    return ExecutionResult(success=True)


@dataclass
class _JoinedHarness:
    app: Any
    client: AsyncClient
    consumer: SignalConsumer
    driver: GraphRunDriver
    factory: _RecordingFactory
    controllers: list[GraphController]
    outcomes: list[Any]
    repo: Path
    canonical_qualification: Any
    process_registry: RunnerOwnedProcessRegistry
    create_service: Callable[[Any], Awaitable[WorkflowService]]

    async def create_and_start(
        self,
        *,
        acceptance_command: str = "test -f docs/graph-approach/dynamic-smoke-output.txt",
        feature_spec_content: str = "Produce the dynamic-smoke output.",
        hidden_oracle_command: str = (
            "grep -q dynamic-smoke docs/graph-approach/dynamic-smoke-output.txt"
        ),
    ) -> str:
        qualification_reference = await _issue_qualification_reference(
            self.app, self.canonical_qualification
        )
        evaluation = ReliablePlanEvaluationConfig.model_validate(
            json.loads(QUALIFICATION_FIXTURE.read_text())
        )
        routine_payload = load_routine_from_path(ROUTINE_PATH).model_dump(
            mode="json", by_alias=True
        )
        if getattr(self.factory, "decision_v1", False):
            routine_payload["agent_interaction_contract"] = "decision-v1"
            routine_payload["semantic_artifact_schemas"] = []
        created = await self.client.post(
            "/api/runs",
            json={
                "routine_embedded": routine_payload,
                "repo_name": self.repo.name,
                "branch": "main",
                "agent_runner_type": "codex_server",
                "agent_runner_config": {
                    "model": "gpt-5.6-luna",
                    "reasoning_effort": "low",
                },
                "reliable_plan_qualification_reference": qualification_reference,
                "config": {
                    "feature_spec_path": "docs/dynamic-smoke.md",
                    "feature_spec_content": feature_spec_content,
                    "acceptance_command": acceptance_command,
                    "hidden_oracle_command": hidden_oracle_command,
                    "patch_budget": 8,
                    "gap_policy_profile": "standard",
                    "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
                    "reliable_plan_model_assignments": (
                        evaluation.luna_arm.model_dump(mode="json")
                    ),
                },
            },
        )
        assert created.status_code == 201, created.text
        run_id = created.json()["id"]
        started = await self.client.post(f"/api/runs/{run_id}/start")
        assert started.status_code == 202, started.text
        return run_id

    async def drain_start(self, run_id: str) -> None:
        await self.consumer._process_run(run_id)

    async def wait_driver(self, run_id: str) -> Any:
        await self.consumer._graph_driver_tasks[run_id]
        return self.outcomes[-1] if self.outcomes else None

    async def events(self, run_id: str) -> list[Any]:
        async with self.app.state.session_factory() as session:
            return await GraphEventStore(session).read_run(run_id)

    async def close(self) -> None:
        await self.consumer.stop()
        await self.client.aclose()
        await self.app.state.engine.dispose()


async def _make_joined_harness(
    tmp_path: Path,
    canonical_qualification: Any,
    *,
    scenario: str,
    factory_override: _RecordingFactory | None = None,
    base_url: str = "http://localhost:8000",
) -> _JoinedHarness:
    repos = tmp_path / "repos"
    worktrees = tmp_path / "worktrees"
    repos.mkdir()
    worktrees.mkdir()
    repo = repos / "project"
    repo.mkdir()
    _init_repo(repo)
    if scenario == "environment_blockage":
        sentinel = tmp_path / "external-validation-ready"
        environment_test = repo / "tests/integration/test_external_validation_environment.py"
        environment_test.parent.mkdir(parents=True)
        environment_test.write_text(
            "from pathlib import Path\n\n"
            "def test_external_validation_environment_is_ready() -> None:\n"
            f"    assert Path({str(sentinel)!r}).is_file()\n",
            encoding="utf-8",
        )
        config = repo / ".task-world/config.yaml"
        config.parent.mkdir()
        project_command = (
            f"{shlex.quote(sys.executable)} -m pytest -n 0 -q "
            "tests/integration/test_external_validation_environment.py"
        )
        config.write_text(f"test_command: {json.dumps(project_command)}\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "add external validation contract",
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

    from orchestrator.config.global_config import GlobalConfig, PathsConfig

    app = create_app(
        db_path=str(tmp_path / f"sequential-product-path-{scenario}.db"),
        artifact_project_root=tmp_path,
        routine_dirs=[(ROUTINE_PATH.parent.parent, RoutineSource.LOCAL)],
        global_config=GlobalConfig(
            paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(worktrees))
        ),
        spawn_agents=False,
    )
    await init_db(app.state.engine)
    factory: _RecordingFactory
    if factory_override is not None:
        factory = factory_override
    elif scenario.startswith("decision-"):
        factory = _DecisionRecordingFactory(scenario.removeprefix("decision-"))
    else:
        factory = _RecordingFactory(scenario)
    process_registry = RunnerOwnedProcessRegistry()
    controllers: list[GraphController] = []

    async def create_service(session: Any) -> WorkflowService:
        return await service_factory(session)

    def runtime_builder(
        sessions: Any,
        clock: Any,
        ids: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: Any,
        process_registry: RunnerOwnedProcessRegistry,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        assert runner_type == AgentRunnerType.CODEX_SERVER
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        controllers.append(controller)
        return controller, GraphDispatchExecutor(
            sessions,
            controller,
            factory,
            base_url=base_url,
            worktree_path=Path(worktree_path),
            artifact_store=artifact_store,
            process_registry=process_registry,
        )

    service_factory = make_service_factory(
        connection_manager=app.state.connection_manager,
        lock_manager=app.state.lock_manager,
        global_config=app.state.global_config,
        env_lifecycle=app.state.env_lifecycle,
        artifact_gc=app.state.artifact_gc,
    )
    driver = GraphRunDriver(
        app.state.session_factory,
        create_service,
        runtime_builder=runtime_builder,
        process_registry=process_registry,
    )
    outcomes: list[Any] = []

    async def run_graph(run_id: str) -> None:
        outcomes.append(await driver.run(run_id))

    consumer = SignalConsumer(
        app.state.session_factory,
        create_service,
        graph_runner=run_graph,
        graph_execution_quiescence_preparer=process_registry.prepare_run_quiescence,
        graph_execution_quiescer=process_registry.quiesce_run,
        graph_safe_effect_drainer=driver.quiesce_run,
        graph_owner_checker=process_registry.has_run_owners,
        workflow_preparer=app.state.graph_worktree_preparer.prepare,
        poll_interval=100.0,
        liveness_clock=(
            _FastForwardLivenessClock()
            if scenario in {"silent_close", "decision-silent_close"}
            else None
        ),
    )
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")  # type: ignore[arg-type]
    return _JoinedHarness(
        app=app,
        client=client,
        consumer=consumer,
        driver=driver,
        factory=factory,
        controllers=controllers,
        outcomes=outcomes,
        repo=repo,
        canonical_qualification=canonical_qualification,
        process_registry=process_registry,
        create_service=create_service,
    )


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_scripted_correction_uses_only_offered_aliases_from_real_prompt(
    tmp_path: Path,
) -> None:
    from orchestrator.graph_runtime import render_graph_node_prompt
    from tests.unit.test_correction_scope_selection import _context

    graph_context = _context(
        ("Inspect docs/s321/input-e321-o321.txt before the repair", "Fix the bounded output")
    )
    prompt = render_graph_node_prompt(graph_context)
    evidence = json.JSONDecoder().raw_decode(prompt.split("Decision packet:\n", 1)[1])[0][
        "bound_evidence"
    ]
    assert "e321" in prompt and "s321" in prompt
    context = ExecutionContext(
        run_id="1d99f32b-e321-45a3-8af4-7e4602939177",
        task_id="correction",
        working_dir=str(tmp_path),
        prompt=prompt,
        requirements=[],
        node_id="planner-plan",
        node_kind="planner",
    )
    answer = await _DecisionRecordingFactory("mixed-recovery")._answer(
        context, stage="gap_planning", batch=None
    )
    decision = answer["decision"]
    assert set(decision["evidence"]) == set(evidence["evidence_aliases"])
    assert set(decision["scope_items_to_repair"]) == {
        item["alias"] for item in evidence["scope_item_choices"]
    }


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_scripted_verifier_uses_only_offered_obligations_from_real_prompt(
    tmp_path: Path,
) -> None:
    from orchestrator.graph_runtime import render_graph_node_prompt
    from tests.unit.test_required_verifier_task_evidence import _events
    from tests.unit.test_verification_evidence_context import _verifier_context

    prompt = render_graph_node_prompt(
        _verifier_context(
            _events("effectful_batch", "Inspect output o321 from run 1d99f32b-e321-45a3.")
        )
    )
    evidence = json.JSONDecoder().raw_decode(prompt.split("Verification decision packet:\n", 1)[1])[
        0
    ]["bound_evidence"]
    assert "o321" in prompt
    context = ExecutionContext(
        run_id="1d99f32b-e321-45a3-8af4-7e4602939177",
        task_id="verifier",
        working_dir=str(tmp_path),
        prompt=prompt,
        requirements=[],
        node_id="verifier-batch",
        node_kind="verifier",
    )
    answer = await _DecisionRecordingFactory("success")._answer(
        context, stage="effectful_batch", batch="core"
    )
    assert {item["obligation"] for item in answer["decision"]["findings"]} == {
        item["alias"] for item in evidence["obligations"]
    }


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_api_start_serializes_two_bounded_horizons_with_durable_signals(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    repos = tmp_path / "repos"
    worktrees = tmp_path / "worktrees"
    repos.mkdir()
    worktrees.mkdir()
    repo = repos / "project"
    repo.mkdir()
    _init_repo(repo)

    from orchestrator.config.global_config import GlobalConfig, PathsConfig

    app = create_app(
        db_path=str(tmp_path / "sequential-product-path.db"),
        routine_dirs=[(ROUTINE_PATH.parent.parent, RoutineSource.LOCAL)],
        global_config=GlobalConfig(
            paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(worktrees))
        ),
        spawn_agents=False,
    )
    await init_db(app.state.engine)
    factory = _RecordingFactory()
    controllers: list[GraphController] = []

    async def create_service(session: Any) -> WorkflowService:
        return await service_factory(session)

    def runtime_builder(
        sessions: Any,
        clock: Any,
        ids: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: Any,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        assert runner_type == AgentRunnerType.CODEX_SERVER
        assert runner_config == {"model": "gpt-5.6-luna", "reasoning_effort": "low"}
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        controllers.append(controller)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            factory,
            worktree_path=Path(worktree_path),
            artifact_store=artifact_store,
            utcnow=clock.now,
        )
        return controller, executor

    service_factory = make_service_factory(
        connection_manager=app.state.connection_manager,
        lock_manager=app.state.lock_manager,
        global_config=app.state.global_config,
        env_lifecycle=app.state.env_lifecycle,
        artifact_gc=app.state.artifact_gc,
    )
    driver = GraphRunDriver(
        app.state.session_factory,
        create_service,
        runtime_builder=runtime_builder,
    )
    outcomes: list[Any] = []

    async def run_graph(run_id: str) -> None:
        outcomes.append(await driver.run(run_id))

    consumer = SignalConsumer(
        app.state.session_factory,
        create_service,
        graph_runner=run_graph,
        workflow_preparer=app.state.graph_worktree_preparer.prepare,
        poll_interval=100.0,
    )
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            qualification_reference = await _issue_qualification_reference(
                app, canonical_qualification
            )
            evaluation = ReliablePlanEvaluationConfig.model_validate(
                json.loads(QUALIFICATION_FIXTURE.read_text())
            )
            created = await client.post(
                "/api/runs",
                json={
                    "routine_embedded": load_routine_from_path(ROUTINE_PATH).model_dump(
                        mode="json", by_alias=True
                    ),
                    "repo_name": repo.name,
                    "branch": "main",
                    "agent_runner_type": "codex_server",
                    "agent_runner_config": {
                        "model": "gpt-5.6-luna",
                        "reasoning_effort": "low",
                    },
                    "reliable_plan_qualification_reference": qualification_reference,
                    "config": {
                        "feature_spec_path": "docs/dynamic-smoke.md",
                        "feature_spec_content": "Produce the dynamic-smoke output.",
                        "acceptance_command": (
                            "test -f docs/graph-approach/dynamic-smoke-output.txt"
                        ),
                        "hidden_oracle_command": (
                            "grep -q dynamic-smoke docs/graph-approach/dynamic-smoke-output.txt"
                        ),
                        "patch_budget": 8,
                        "gap_policy_profile": "standard",
                        "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
                        "reliable_plan_model_assignments": (
                            evaluation.luna_arm.model_dump(mode="json")
                        ),
                    },
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            started = await client.post(f"/api/runs/{run_id}/start")
            assert started.status_code == 202, started.text

            await consumer._process_run(run_id)
            await consumer._graph_driver_tasks[run_id]

            fetched = await client.get(f"/api/runs/{run_id}")
            assert fetched.status_code == 200
            body = fetched.json()
            failure_reasons: list[object] = []
            if body["status"] != "completed":
                async with app.state.session_factory() as failed_session:
                    failed_events = await GraphEventStore(failed_session).read_run(run_id)
                failure_reasons = [
                    str(event.payload.get("reason"))[-1000:]
                    for event in failed_events
                    if (
                        event.event_type == "callback_rejected_conflict"
                        or (
                            event.event_type == "node_state_changed"
                            and event.payload.get("new_state") == "failed"
                        )
                    )
                ]
            assert body["status"] == "completed", (
                body["pause_reason"],
                body["last_error"],
                failure_reasons,
                [(outcome.completed, outcome.blocked_reason) for outcome in outcomes],
            )

        assert outcomes and outcomes[0].completed is True, outcomes
        async with app.state.session_factory() as session:
            run = await RunRepository(session).get(run_id)
            graph_events = await GraphEventStore(session).read_run(run_id)
            durable_signals = list(
                (
                    await session.execute(
                        select(EventV2Model.event_type)
                        .where(EventV2Model.aggregate_id == run_id)
                        .where(EventV2Model.event_type.in_(["signal_enqueued", "signal_processed"]))
                        .order_by(EventV2Model.position)
                    )
                ).scalars()
            )
        assert run.agent_runner_type == AgentRunnerType.CODEX_SERVER
        assert run.agent_runner_config == {
            "model": "gpt-5.6-luna",
            "reasoning_effort": "low",
        }
        assert durable_signals == ["signal_enqueued", "signal_processed"]
        successor_execution_ids = {
            context.execution_id
            for context in factory.contexts
            if context.node_id in {"planner-h1", "planner-h2"}
        }
        assert len(successor_execution_ids) == 2
        close_observations = dict(factory.close_observations)
        assert successor_execution_ids <= set(close_observations)
        assert all(
            sum(execution_id == seen_id for seen_id, _ in factory.close_observations) == 1
            for execution_id in successor_execution_ids
        )
        witnessed_close_ids = {
            event.payload.get("execution_id"): event.payload.get("close_request_id")
            for event in graph_events
            if event.event_type == "runner_completion_witnessed"
        }
        assert {
            execution_id: close_observations[execution_id]
            for execution_id in successor_execution_ids
        } == {
            execution_id: witnessed_close_ids[execution_id]
            for execution_id in successor_execution_ids
        }
        projection = await controllers[0].read_projection(run_id)
        records = output_record_payloads_view(projection).values()
        plan = next(
            record
            for record in records
            if record.record_type == "semantic_artifact"
            and getattr(record.value, "semantic_role", None) == "implementation_plan"
        )
        plan_report = next(
            record
            for record in records
            if record.record_type == "verification_report"
            and record.producer_node_id == "verifier-plan"
        )
        assert plan.record_id in plan_report.evaluated_record_ids
        batch_reports = []
        batch_checks = []
        batch_candidates = []
        batch_file_states = []
        for batch in (1, 2):
            candidate = next(
                record
                for record in records
                if record.record_type == "candidate"
                and record.producer_node_id == f"worker-batch-{batch}"
            )
            assert len(candidate.file_state_record_ids) == 1
            file_state_record_id = candidate.file_state_record_ids[0]
            check = next(
                record
                for record in records
                if record.record_type == "check_result"
                and record.producer_node_id == f"check-batch-{batch}"
            )
            report = next(
                record
                for record in records
                if record.record_type == "verification_report"
                and record.producer_node_id == f"verifier-batch-{batch}"
            )
            assert report.evaluated_record_ids == [
                check.record_id,
                "requirement-dynamic-feature-acceptance",
                candidate.record_id,
                file_state_record_id,
            ]
            batch_reports.append(report.record_id)
            batch_checks.append(check.record_id)
            batch_candidates.append(candidate.record_id)
            batch_file_states.append(file_state_record_id)
        final_audit = next(
            record
            for record in records
            if record.record_type == "verification_report"
            and record.producer_node_id == "final-audit"
        )
        final_acceptance = next(
            record
            for record in records
            if record.record_type == "check_result"
            and record.producer_node_id == "final-acceptance"
        )
        assert final_acceptance.value.status == "passed"
        assert final_acceptance.value.command_binding == "dynamic_feature_acceptance"
        assert final_acceptance.value.exit_code == 0
        final_acceptance_bindings = input_bindings_view(projection)["final-acceptance"]
        assert [
            *final_acceptance_bindings["verification_report_batch_1"].record_ids,
            *final_acceptance_bindings["verification_report_batch_2"].record_ids,
        ] == batch_reports
        assert final_audit.evaluated_record_ids[:3] == [
            final_acceptance.record_id,
            *batch_reports,
        ]
        assert set(final_audit.evaluated_record_ids[3:]) == {
            *batch_candidates,
            *batch_file_states,
            *batch_checks,
            "requirement-dynamic-feature-acceptance",
        }
        final_acceptance_payload = node_payload_view(projection, "final-acceptance")
        assert final_acceptance_payload is not None
        assert final_acceptance_payload["semantic_stage"] == "final_acceptance"
        assert final_acceptance_payload["command_binding"] == "dynamic_feature_acceptance"
        completion = next(
            record for record in records if record.record_type == "completion_decision"
        )
        assert getattr(completion.value, "status", None) == "passed"
        assert [context.node_kind for context in factory.contexts] == [
            "planner",
            "worker",
            "verifier",
            "planner",
            "worker",
            "verifier",
            "planner",
            "worker",
            "verifier",
            "verifier",
        ]
        assert [context.node_id for context in factory.execution_contexts] == [
            "planner-s-01",
            "worker-discovery",
            "verifier-plan",
            "planner-h1",
            "worker-batch-1",
            "verifier-batch-1",
            "planner-h2",
            "worker-batch-2",
            "verifier-batch-2",
            "final-audit",
        ]
        assert factory.execution_contexts[5] is not factory.execution_contexts[8]
        assert factory.execution_contexts[5].prompt != factory.execution_contexts[8].prompt
        expected_assignments = {
            "planner-s-01": ("planner", "gpt-5.6-sol", "architect"),
            "worker-discovery": ("discovery_worker", "gpt-5.6-luna", "summarizer"),
            "verifier-plan": ("verifier", "gpt-5.6-sol", "coder"),
            "planner-h1": ("successor_planner", "gpt-5.6-luna", "architect"),
            "worker-batch-1": ("implementation_worker", "gpt-5.6-luna", "coder"),
            "verifier-batch-1": ("verifier", "gpt-5.6-sol", "coder"),
            "planner-h2": ("successor_planner", "gpt-5.6-luna", "architect"),
            "worker-batch-2": ("implementation_worker", "gpt-5.6-luna", "coder"),
            "verifier-batch-2": ("verifier", "gpt-5.6-sol", "coder"),
            "final-audit": ("verifier", "gpt-5.6-sol", "coder"),
        }
        for node_id, (role, model, profile) in expected_assignments.items():
            created_index, created_event = next(
                (index, event)
                for index, event in enumerate(graph_events)
                if event.event_type == "node_created" and event.payload.get("node_id") == node_id
            )
            payload = created_event.payload
            assert payload.get("reliable_plan_assignment_role") == role
            assert (payload.get("runner_model_override"), payload.get("profile")) == (
                model,
                profile,
            )
            assert factory.effective_configs[node_id] == {
                "model": model,
                "reasoning_effort": "low",
            }
            assert len(created_event.model_dump_json().encode("utf-8")) <= (
                MAX_EVENT_ENVELOPE_BYTES
            )
            replayed_at_creation = build_projection(graph_events[: created_index + 1])
            replayed_payload = node_payload_view(replayed_at_creation, node_id)
            assert replayed_payload is not None
            assert (
                replayed_payload["reliable_plan_assignment_carrier"]
                == payload["reliable_plan_assignment_carrier"]
            )
            checkpoint = projection_to_checkpoint(
                replayed_at_creation,
                position=created_event.position,
            )
            checkpoint_payload = node_payload_view(
                projection_from_checkpoint(checkpoint),
                node_id,
            )
            assert checkpoint_payload is not None
            assert (
                checkpoint_payload["reliable_plan_assignment_carrier"]
                == payload["reliable_plan_assignment_carrier"]
            )

        def event_position(
            event_type: str,
            node_id: str,
            *,
            state: str | None = None,
        ) -> int:
            return next(
                event.position
                for event in graph_events
                if event.event_type == event_type
                and event.payload.get("node_id") == node_id
                and (state is None or event.payload.get("new_state") == state)
            )

        h1_created = event_position("node_created", "worker-batch-1")
        h2_created = event_position("node_created", "worker-batch-2")
        assert "worker-batch-2" not in {
            event.payload.get("node_id")
            for event in graph_events
            if event.position
            < event_position("node_state_changed", "verifier-batch-1", state="completed")
        }
        assert event_position("node_state_changed", "verifier-plan", state="completed") < h1_created
        assert (
            event_position("node_state_changed", "verifier-batch-1", state="completed") < h2_created
        )
        assert event_position("node_state_changed", "check-batch-1", state="completed") < h2_created
        assert (
            event_position("node_state_changed", "worker-batch-2", state="completed") > h2_created
        )
        assert event_position("node_state_changed", "check-batch-2", state="completed")
        _assert_reliable_plan_checkpoint_parity(graph_events)
    finally:
        await consumer.stop()
        await app.state.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_api_correction_uses_exact_failure_evidence_then_completes_horizon_two(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="correction",
    )
    try:
        run_id = await harness.create_and_start()
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.json()["status"] == "completed", (
            response.json(),
            outcome,
        )

        events = await harness.events(run_id)
        projection = await harness.controllers[-1].read_projection(run_id)
        records = list(output_record_payloads_view(projection).values())
        failed_report = next(
            record
            for record in records
            if record.producer_node_id == "verifier-batch-1"
            and record.record_type == "verification_report"
        )
        failed_check = next(
            record
            for record in records
            if record.producer_node_id == "check-batch-1" and record.record_type == "check_result"
        )
        classified_gap = next(
            record
            for record in records
            if record.producer_node_id == "planner-gap-batch-1" and record.port == "classified_gap"
        )
        corrective_payload = node_payload_view(projection, "worker-corrective-batch-1")
        assert corrective_payload is not None
        assert corrective_payload["failed_verification_record_id"] == failed_report.record_id
        assert corrective_payload["failed_check_record_ids"] == [failed_check.record_id]
        assert corrective_payload["classified_gap_record_id"] == classified_gap.record_id
        assert corrective_payload["base_snapshot_selection"] == "rejected_candidate"
        assert corrective_payload["base_snapshot_candidate_id"] == failed_report.candidate_id
        assert corrective_payload["recovery_reason"] == "failed_verification"
        assert corrective_payload["recovery_of_node_id"] == failed_report.producer_node_id
        assert corrective_payload["recovery_of_record_id"] == failed_report.record_id
        assert corrective_payload["semantic_stage"] == "corrective_work"
        assert corrective_payload["reliable_plan_assignment_role"] == "correction_worker"
        assert harness.factory.effective_configs["worker-corrective-batch-1"] == {
            "model": "gpt-5.6-luna",
            "reasoning_effort": "low",
        }
        corrective_verifier = node_payload_view(projection, "verifier-corrective-batch-1")
        assert corrective_verifier is not None
        assert corrective_verifier["recovery_reason"] == "failed_verification"
        assert corrective_verifier["recovery_of_node_id"] == failed_report.producer_node_id
        assert corrective_verifier["recovery_of_record_id"] == failed_report.record_id
        assert corrective_verifier["reliable_plan_assignment_role"] == "verifier"
        assert harness.factory.effective_configs["verifier-corrective-batch-1"] == {
            "model": "gpt-5.6-sol",
            "reasoning_effort": "low",
        }
        corrective_candidate = next(
            record for record in records if record.record_id == "candidate-corrective-batch-1"
        )
        assert corrective_candidate.supersedes_task_region_id == "batch-1"
        assert all(
            state == "accepted"
            for region_id, state in task_states_view(projection).items()
            if region_id != "final-invariant-region"
        )
        assert output_record_payloads_view(projection)[failed_report.record_id] == failed_report
        assert output_record_payloads_view(projection)[failed_check.record_id] == failed_check

        def position(event_type: str, node_id: str, *, state: str | None = None) -> int:
            return next(
                event.position
                for event in events
                if event.event_type == event_type
                and event.payload.get("node_id") == node_id
                and (state is None or event.payload.get("new_state") == state)
            )

        assert (
            position("node_created", "planner-gap-batch-1")
            < position("node_state_changed", "verifier-batch-1", state="completed")
            < position("node_created", "worker-corrective-batch-1")
            < position(
                "node_state_changed",
                "verifier-corrective-batch-1",
                state="completed",
            )
            < position("node_created", "worker-batch-2")
        )
        assert not any(event.event_type == "runtime_retry_scheduled" for event in events), [
            event.payload for event in events if event.event_type == "runtime_retry_scheduled"
        ]
        completion = next(
            record for record in records if record.record_type == "completion_decision"
        )
        assert getattr(completion.value, "status", None) == "passed"
        assert task_states_view(projection).get("batch-1") == "accepted"
        assert any(
            event.event_type == "node_retired"
            and event.payload.get("node_id") == "planner-h2-original"
            for event in events
        )
        assert "planner-h2-original" in node_kinds_view(projection)
        assert "planner-h2-original" not in effective_active_node_ids_view(projection)
        _assert_reliable_plan_checkpoint_parity(events)
    finally:
        await harness.close()


async def _exercise_final_audit_source_boundary(
    tmp_path: Path, canonical_qualification: Any, drift: bool
) -> None:
    """A final auditor must not inspect source changed after its passing check."""
    factory = _FinalAuditSourceFactory(drift=drift)
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-one-batch",
        factory_override=factory,
    )
    try:
        run_id = await harness.create_and_start(
            acceptance_command="test -f docs/graph-approach/decision-smoke-output.txt",
            hidden_oracle_command=(
                "grep -q decision-smoke docs/graph-approach/decision-smoke-output.txt"
            ),
        )
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        if drift:
            await harness.consumer._process_run(run_id)
        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200, response.text
        projection = await harness.controllers[-1].read_projection(run_id)
        reports = [
            record
            for record in output_record_payloads_view(projection).values()
            if isinstance(record, VerificationReportRecord)
            and record.producer_node_id == factory.audit_node_id
        ]
        assert factory.audit_node_id is not None
        assert factory.branch_tree != factory.accepted_tree
        if drift:
            assert factory.auditor_bytes is None
            assert not reports
            assert outcome is not None and outcome.completed is False
            assert response.json()["status"] in {"paused", "failed"}
            events = await harness.events(run_id)
            assert "final_audit_snapshot_drift" in json.dumps(
                [event.model_dump(mode="json") for event in events]
            )
        else:
            assert factory.auditor_bytes == factory.accepted_bytes
            assert any(report.outcome == "passed" for report in reports)
            assert outcome is not None and outcome.completed is True
            assert response.json()["status"] == "completed"
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.timeout(180)
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
async def test_final_audit_rejects_preexisting_source_drift(
    tmp_path: Path, canonical_qualification: Any
) -> None:
    await _exercise_final_audit_source_boundary(tmp_path, canonical_qualification, True)


@pytest.mark.asyncio
@pytest.mark.timeout(180)
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
async def test_final_audit_accepts_dirty_branch_matching_accepted_tree(
    tmp_path: Path, canonical_qualification: Any
) -> None:
    await _exercise_final_audit_source_boundary(tmp_path, canonical_qualification, False)


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_decision_v1_one_batch_success_uses_production_driver(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    """Run the one-batch decision through API start and the durable graph driver."""
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-one-batch",
    )
    try:
        run_id = await harness.create_and_start(
            acceptance_command="test -f docs/graph-approach/decision-smoke-output.txt",
            hidden_oracle_command=(
                "grep -q decision-smoke docs/graph-approach/decision-smoke-output.txt"
            ),
        )
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        public = await harness.client.get(f"/api/runs/{run_id}")
        assert public.status_code == 200, public.text
        assert public.json()["status"] == "completed", (public.json(), outcome)
        assert outcome is not None and outcome.completed is True

        fresh_controller = GraphController(
            harness.app.state.session_factory,
            FakeClock(),
            SequentialIdGenerator(),
            auto_dispatch=False,
        )
        projection = await fresh_controller.read_projection(run_id)
        records = list(output_record_payloads_view(projection).values())
        plan_records = [
            record
            for record in records
            if record.record_type == "semantic_artifact"
            and getattr(record.value, "semantic_role", None) == "implementation_plan"
        ]
        assert plan_records
        assert all(
            getattr(record.value, "schema_id", None) == "orchestrator.reliable-plan.decision-plan"
            for record in plan_records
        )
        plan_reports = [
            record
            for record in records
            if record.record_type == "verification_report"
            and (node_payload_view(projection, record.producer_node_id) or {}).get("semantic_stage")
            == "plan_verification"
        ]
        assert plan_reports
        assert all(record.outcome == "passed" for record in plan_reports)

        effectful_nodes = {
            node_id: node_payload_view(projection, node_id) or {}
            for node_id in node_kinds_view(projection)
            if (node_payload_view(projection, node_id) or {}).get("semantic_stage")
            in {"effectful_batch", "corrective_work"}
            and (node_payload_view(projection, node_id) or {}).get("role") == "implementer"
        }
        assert [
            payload.get("declared_batch_id")
            for _, payload in sorted(
                effectful_nodes.items(), key=lambda item: str(item[1].get("planning_horizon"))
            )
        ] == ["core"]
        worker_id = next(
            node_id
            for node_id, payload in effectful_nodes.items()
            if payload.get("declared_batch_id") == "core"
        )
        check_id = next(
            node_id
            for node_id in node_kinds_view(projection)
            if (payload := node_payload_view(projection, node_id)) is not None
            and node_kinds_view(projection)[node_id] == "check"
            and payload.get("declared_batch_id") == "core"
        )
        verifier_id = next(
            node_id
            for node_id in node_kinds_view(projection)
            if (payload := node_payload_view(projection, node_id)) is not None
            and node_kinds_view(projection)[node_id] == "verifier"
            and payload.get("semantic_stage") == "effectful_batch"
            and payload.get("declared_batch_id") == "core"
        )
        candidate = next(
            record
            for record in records
            if record.record_type == "candidate" and record.producer_node_id == worker_id
        )
        file_state_ids = list(candidate.file_state_record_ids)
        assert len(file_state_ids) == 1
        check = next(
            record
            for record in records
            if record.record_type == "check_result" and record.producer_node_id == check_id
        )
        assert check.value.status == "passed"
        assert check.candidate_record_ids == [candidate.record_id]
        report = next(
            record
            for record in records
            if record.record_type == "verification_report"
            and record.producer_node_id == verifier_id
        )
        assert report.outcome == "passed"
        assert candidate.record_id in report.evaluated_record_ids
        assert check.record_id in report.evaluated_record_ids
        assert file_state_ids[0] in report.evaluated_record_ids

        amendments = [
            record
            for record in plan_records
            if getattr(record.value, "supersedes_record_id", None) is not None
        ]
        assert not amendments

        completion = next(
            record for record in records if record.record_type == "completion_decision"
        )
        assert getattr(completion.value, "status", None) == "passed"
        assert not any(lease.state == "active" for lease in leases_view(projection).values())
        assert not harness.process_registry.has_run_owners(run_id)

        async with harness.app.state.session_factory() as session:
            outbox_statuses = list(
                (
                    await session.execute(
                        select(GraphOutboxModel.status).where(GraphOutboxModel.run_id == run_id)
                    )
                ).scalars()
            )
        assert outbox_statuses and set(outbox_statuses) == {"completed"}
        checkout = Path(public.json()["worktree_path"])
        assert (
            subprocess.run(
                ["git", "-C", str(checkout), "status", "--porcelain"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            == ""
        )
        assert (checkout / "docs/graph-approach/decision-smoke-output.txt").read_text(
            encoding="utf-8"
        ).count("decision-smoke") == 1
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.timeout(180)
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
async def test_decision_v1_mixed_unit_and_run_wide_recovery(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-mixed-recovery",
    )
    try:
        run_id = await harness.create_and_start(
            acceptance_command="test -f docs/graph-approach/decision-smoke-output.txt",
            hidden_oracle_command="grep -q decision-smoke docs/graph-approach/decision-smoke-output.txt",
        )
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "completed", (response.json(), outcome)
        assert outcome.completed

        events = await harness.events(run_id)
        projection = await harness.controllers[-1].read_projection(run_id)
        records = output_record_payloads_view(projection)
        reports = [r for r in records.values() if isinstance(r, VerificationReportRecord)]
        (failed_batch,) = (
            r
            for r in reports
            if r.outcome == "failed"
            and (node_payload_view(projection, r.producer_node_id) or {}).get("semantic_stage")
            == "effectful_batch"
        )
        (failed_audit,) = (
            r
            for r in reports
            if r.outcome == "failed"
            and (node_payload_view(projection, r.producer_node_id) or {}).get("semantic_stage")
            == "final_audit"
        )
        (reopened,) = (e for e in events if e.event_type == "task_revision_opened")
        assert reopened.payload["source_record_ids"] == [failed_batch.record_id]
        assert failed_audit.task_region_id not in task_units_view(projection)
        (corrective,) = (
            e
            for e in events
            if e.event_type == "node_created"
            and e.payload.get("kind") == "worker"
            and e.payload.get("semantic_stage") == "corrective_work"
        )
        assert corrective.payload["failed_verification_record_id"] == failed_audit.record_id
        assert corrective.payload["correction_trigger"] == "failed_final_audit"
        gap = records[corrective.payload["classified_gap_record_id"]]
        exact_checks = set(corrective.payload["evidence_check_record_ids"])
        assert exact_checks
        assert all(
            isinstance(receipt, CheckResultRecord) and receipt.value.status == "passed"
            for receipt in (records[record_id] for record_id in exact_checks)
        )
        assert gap.provenance is not None
        assert set(gap.provenance["evaluated_record_ids"]) == {
            failed_audit.record_id,
            *exact_checks,
        }
        assert corrective.payload["node_id"] in {
            entry.node_id for entry in harness.factory.contexts
        }
        (replacement_audit,) = (
            r
            for r in reports
            if r.outcome == "passed"
            and (node_payload_view(projection, r.producer_node_id) or {}).get("semantic_stage")
            == "final_audit"
        )
        correction_facts = next(
            facts
            for facts in task_units_view(projection).values()
            if facts.unit.worker_node_id == corrective.payload["node_id"]
        )
        authority = task_region_snapshot_authority_view(projection)[correction_facts.unit_id]
        assert authority.accepted_snapshot is not None
        corrected_snapshot = authority.accepted_snapshot.snapshot_id
        audit_lease = next(
            lease
            for lease in leases_view(projection).values()
            if lease.node_id == replacement_audit.producer_node_id
        )
        assert audit_lease.base_snapshot_id == corrected_snapshot
        audit_check_ids = input_bindings_for_node_view(
            projection, replacement_audit.producer_node_id
        )["dynamic_feature_acceptance"].record_ids
        assert len(audit_check_ids) == 1
        final_check = records[audit_check_ids[0]]
        assert isinstance(final_check, CheckResultRecord)
        assert final_check.value.execution_snapshot_id == corrected_snapshot
        assert correction_facts.latest_candidate_record_id in replacement_audit.candidate_record_ids
        assert final_check.record_id in replacement_audit.evaluated_record_ids
        assert completion_decision_passed(projection)
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_api_failed_final_acceptance_receipt_blocks_audit_gate_and_completion(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="happy",
    )
    try:
        run_id = await harness.create_and_start(
            acceptance_command="exit 97",
            hidden_oracle_command="exit 0",
        )
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)

        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        assert response.json()["status"] != "completed"
        assert outcome.completed is False

        projection = await harness.controllers[-1].read_projection(run_id)
        records = list(output_record_payloads_view(projection).values())
        acceptance_receipt = next(
            record
            for record in records
            if record.record_type == "check_result"
            and record.producer_node_id == "final-acceptance"
        )
        assert acceptance_receipt.value.status == "failed"
        assert acceptance_receipt.value.command_binding == "dynamic_feature_acceptance"
        assert acceptance_receipt.value.command_text == "exit 97"
        assert acceptance_receipt.value.exit_code == 97
        assert not any(
            record.record_type == "verification_report" and record.producer_node_id == "final-audit"
            for record in records
        )
        assert not any(record.record_type == "completion_decision" for record in records)
        assert task_states_view(projection)["batch-1"] == "accepted"
        final_acceptance_payload = node_payload_view(projection, "final-acceptance")
        assert final_acceptance_payload is not None
        assert final_acceptance_payload["command_binding"] == "dynamic_feature_acceptance"
        events = await harness.events(run_id)
        assert not any(
            event.event_type == "node_state_changed"
            and event.payload.get("node_id") in {"final-audit", "final-gate"}
            and event.payload.get("new_state") == "completed"
            for event in events
        )
        _assert_reliable_plan_checkpoint_parity(events)
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_api_environment_blockage_restores_rejected_candidate_and_continues(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    """Join API, prompt, gate, recovery, operator repair, and final acceptance."""
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="environment_blockage",
    )
    sentinel = tmp_path / "external-validation-ready"
    try:
        run_id = await harness.create_and_start()
        await harness.drain_start(run_id)
        await asyncio.wait_for(harness.wait_driver(run_id), timeout=60)
        await harness.consumer._process_run(run_id)

        run_response = await harness.client.get(f"/api/runs/{run_id}")
        assert run_response.status_code == 200
        blocked_run = run_response.json()
        assert blocked_run["status"] == "paused"
        assert blocked_run["pause_reason"] == "graph_blocked"

        contexts = harness.factory.execution_contexts
        plan_index = next(
            index for index, context in enumerate(contexts) if context.node_id == "verifier-plan"
        )
        implementation_index = next(
            index for index, context in enumerate(contexts) if context.node_id == "worker-batch-1"
        )
        assert plan_index < implementation_index
        plan_prompt = contexts[plan_index].prompt
        assert "Semantic stage: plan_verification" in plan_prompt
        assert "Objective: Verify the discovered implementation plan." in plan_prompt
        assert "both batches cover the bound requirement" in plan_prompt
        assert (
            "Do not require completed implementation or completed downstream tests." in plan_prompt
        )

        acknowledgement = harness.factory.environment_rejection
        assert acknowledgement is not None
        assert acknowledgement.rejection_category == "validation_environment_blocked"
        evidence = acknowledgement.rejection_evidence
        assert evidence is not None
        failed_id = (
            "tests/integration/test_external_validation_environment.py::"
            "test_external_validation_environment_is_ready"
        )
        assert evidence.command_source == "project_test_command"
        assert evidence.failed_test_ids == (failed_id,)
        assert failed_id in evidence.final_diagnostic
        assert evidence.durable_audit_reference is not None
        assert harness.factory.environment_worker_executions == 1
        assert harness.factory.environment_worker_mutations == 1

        health_response = await harness.client.get(f"/api/runs/{run_id}/graph/runtime-health")
        assert health_response.status_code == 200
        health = health_response.json()
        blocked_attempt = next(
            attempt
            for attempt in health["attempts"]
            if attempt["recovery_reason"] == "validation_environment_blocked"
        )
        assert blocked_attempt["rejected_candidate"]["snapshot_id"]
        assert health["lease_counts"]["active"] == 0
        assert not any(
            event.event_type == "runtime_retry_scheduled"
            and event.payload.get("node_id") == "worker-batch-1"
            for event in await harness.events(run_id)
        )

        invalid = await harness.client.post(
            f"/api/runs/{run_id}/graph/runtime-health/resolve-validation-environment-blockage",
            json={
                "expected_graph_position": health["graph_position"],
                "node_id": "worker-batch-1",
                "execution_id": blocked_attempt["execution_id"],
                "recovery_id": "wrong-recovery-identity",
                "snapshot_selection": "rejected_candidate",
            },
        )
        assert invalid.status_code == 409

        sentinel.write_text("ready\n", encoding="utf-8")
        refreshed_health = (
            await harness.client.get(f"/api/runs/{run_id}/graph/runtime-health")
        ).json()
        resolution = await harness.client.post(
            f"/api/runs/{run_id}/graph/runtime-health/resolve-validation-environment-blockage",
            json={
                "expected_graph_position": refreshed_health["graph_position"],
                "node_id": "worker-batch-1",
                "execution_id": blocked_attempt["execution_id"],
                "recovery_id": blocked_attempt["recovery_id"],
                "snapshot_selection": "rejected_candidate",
            },
        )
        assert resolution.status_code == 200, resolution.text
        assert resolution.json()["status"] == "restoration_pending"

        worktree = Path(blocked_run["worktree_path"])
        controller = harness.controllers[-1]
        continuation_executor = GraphDispatchExecutor(
            harness.app.state.session_factory,
            controller,
            harness.factory,
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(tmp_path / "continuation-artifacts"),
            process_registry=harness.process_registry,
        )
        continuation_dispatcher = OutboxDispatcher(
            harness.app.state.session_factory,
            continuation_executor,
            harness.driver._clock,
        )
        restored = await continuation_dispatcher.dispatch_pending(
            run_id=run_id,
            allowed_kinds=frozenset({"validation_environment_resolution"}),
        )
        assert [item.kind for item in restored] == ["validation_environment_resolution"]
        assert (worktree / "docs/graph-approach/dynamic-smoke-output.txt").read_text(
            encoding="utf-8"
        ) == "worker-batch-1: dynamic-smoke\n"

        resumed = await harness.client.post(f"/api/runs/{run_id}/resume")
        assert resumed.status_code == 202, resumed.text
        await harness.consumer._process_run(run_id)
        await asyncio.wait_for(harness.wait_driver(run_id), timeout=60)

        completed = await harness.client.get(f"/api/runs/{run_id}")
        completion_body = completed.json()
        completion_events = await harness.events(run_id)
        completion_failure_reasons = [
            str(event.payload.get("reason"))[-1000:]
            for event in completion_events
            if event.payload.get("node_id") == "final-audit"
            and (
                event.event_type == "callback_rejected_conflict"
                or (
                    event.event_type == "node_state_changed"
                    and event.payload.get("new_state") == "failed"
                )
            )
        ]
        assert completion_body["status"] == "completed", (
            completion_body["pause_reason"],
            completion_body["last_error"],
            completion_failure_reasons,
        )
        assert harness.factory.environment_worker_executions == 2
        assert harness.factory.environment_worker_mutations == 1
        events = await harness.events(run_id)
        assert any(
            event.event_type == "validation_environment_blockage_resolved" for event in events
        )
        assert any(
            event.event_type == "runner_execution_finalized"
            and event.payload.get("node_id") == "worker-batch-1"
            for event in events
        )
        projection = await harness.controllers[-1].read_projection(run_id)
        assert all(lease.state != "active" for lease in leases_view(projection).values())
        assert task_states_view(projection)["batch-1"] == "accepted"
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_api_cancel_waits_for_runner_recovery_before_terminal_state(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="cancel",
    )
    try:
        run_id = await harness.create_and_start()
        await harness.drain_start(run_id)
        # Reaching this worker traverses the real planner/discovery/verifier path.
        # The test-level timeout bounds that setup; the latch is the semantic
        # readiness boundary for issuing cancellation.
        await harness.factory.latched.wait()
        assert harness.process_registry.run_owner_count(run_id) == 1

        requested = await harness.client.post(f"/api/runs/{run_id}/cancel")
        assert requested.status_code == 202, requested.text
        assert requested.json()["status"] == "stopping"
        await harness.consumer._process_run(run_id)

        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.json()["status"] == "cancelled"
        assert harness.factory.cancelled.is_set()
        assert harness.process_registry.run_owner_count(run_id) == 0
        assert harness.consumer.graph_driver_ownership(run_id).owned is False

        events = await harness.events(run_id)
        projection = await harness.controllers[-1].read_projection(run_id)
        worker_attempt = next(
            attempt
            for attempt in execution_attempts_view(projection).values()
            if attempt.node_id == "worker-batch-1"
        )
        assert worker_attempt.state == "recovered"
        assert worker_attempt.recovery_reason == "cancelled"
        assert all(lease.state != "active" for lease in leases_view(projection).values())

        recovery_requested = next(
            event.position
            for event in events
            if event.event_type == "runner_recovery_requested"
            and event.payload.get("node_id") == "worker-batch-1"
        )
        recovery_completed = next(
            event.position
            for event in events
            if event.event_type == "runner_recovery_completed"
            and event.payload.get("node_id") == "worker-batch-1"
        )
        graph_cancelled = next(
            event.position
            for event in events
            if event.event_type == "run_lifecycle_changed"
            and event.payload.get("to_state") == "cancelled"
        )
        assert recovery_requested < recovery_completed < graph_cancelled
        assert not any(
            event.event_type in {"runtime_retry_scheduled", "lease_granted"}
            and recovery_completed < event.position < graph_cancelled
            for event in events
        )
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.timeout(90)
async def test_alive_silent_successor_planner_is_recovered_before_worker_dispatch(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    """A sent close is not terminal evidence while the successor turn stays alive."""
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-silent_close",
    )
    try:
        run_id = await harness.create_and_start()
        await harness.consumer._process_run(run_id)
        await asyncio.wait_for(harness.factory.staged_close_silence_entered.wait(), timeout=60)

        planner_context = next(
            context
            for context in harness.factory.contexts
            if context.node_payload.get("semantic_stage") == "successor_planning"
        )
        assert planner_context.execution_id is not None
        events = await harness.events(run_id)
        staged_event = next(
            event
            for event in events
            if event.event_type == "runner_submission_staged"
            and event.payload.get("execution_id") == planner_context.execution_id
        )
        close_request_id = staged_event.payload["close_request_id"]
        assert (
            harness.factory.close_observations.count(
                (planner_context.execution_id, close_request_id)
            )
            == 1
        )
        assert not any(
            event.event_type in {"runner_completion_witnessed", "runner_execution_finalized"}
            and event.payload.get("execution_id") == planner_context.execution_id
            for event in events
        )
        assert not any(
            event.event_type == "lease_granted"
            and event.position > staged_event.position
            and str(event.payload.get("node_id", "")).startswith("worker-")
            for event in events
        )

        reconciliation = await harness.consumer.reconcile_graph_liveness_once()
        assert reconciliation.rearmed_run_ids == (run_id,)
        assert harness.factory.cancelled.is_set()
        assert harness.process_registry.run_owner_count(run_id) == 0
        task = harness.consumer._graph_driver_tasks.get(run_id)
        if task is not None:
            await asyncio.wait_for(task, timeout=30)
        await harness.consumer._process_run(run_id)

        final_events = await harness.events(run_id)
        projection = await harness.controllers[-1].read_projection(run_id)
        attempt = execution_attempts_view(projection)[planner_context.execution_id]
        assert attempt.state == "recovered"
        assert attempt.recovery_reason == "cancelled"
        assert not leases_view(projection) or all(
            lease.state != "active" for lease in leases_view(projection).values()
        )
        assert not any(
            node_id == planner_context.node_id and state == "running"
            for node_id, state in node_states_view(projection).items()
        )
        assert node_states_view(projection)[planner_context.node_id] == "failed"
        recovery_completed = next(
            event
            for event in final_events
            if event.event_type == "runner_recovery_completed"
            and event.payload.get("execution_id") == planner_context.execution_id
        )
        assert recovery_completed.position > staged_event.position
        downstream_worker_grants = [
            event
            for event in final_events
            if event.event_type == "lease_granted"
            and event.position > staged_event.position
            and str(event.payload.get("node_id", "")).startswith("worker-")
        ]
        assert not downstream_worker_grants
        assert not any(
            event.event_type in {"runner_completion_witnessed", "runner_execution_finalized"}
            and event.payload.get("execution_id") == planner_context.execution_id
            for event in final_events
        )
        readback = await harness.client.get(f"/api/runs/{run_id}")
        assert readback.status_code == 200
        assert readback.json()["status"] == "paused"
        assert readback.json()["pause_reason"] == "graph_blocked"
        assert planner_context.node_id in readback.json()["last_error"]
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.timeout(90)
async def test_server_restart_recovers_before_redispatch_without_duplicate_records(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="restart_latch",
    )
    restarted_consumer: SignalConsumer | None = None
    try:
        run_id = await harness.create_and_start()
        await harness.drain_start(run_id)
        # Reaching this worker traverses the real planner/discovery/verifier path.
        # The test-level timeout bounds that setup; the latch is the semantic
        # readiness boundary for simulating server shutdown.
        await harness.factory.latched.wait()
        assert harness.process_registry.run_owner_count(run_id) == 1

        await harness.consumer.stop()
        await harness.consumer._process_run(run_id)
        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.json()["status"] == "paused"
        assert response.json()["pause_reason"] == "server_shutdown"
        assert harness.factory.cancelled.is_set()
        assert harness.process_registry.run_owner_count(run_id) == 0

        shutdown_events = await harness.events(run_id)
        recovery_completed = next(
            event.position
            for event in shutdown_events
            if event.event_type == "runner_recovery_completed"
            and event.payload.get("node_id") == "worker-batch-1"
        )
        assert not any(
            event.event_type == "lease_granted" and event.position > recovery_completed
            for event in shutdown_events
        )

        new_registry = RunnerOwnedProcessRegistry()

        def runtime_builder(
            sessions: Any,
            clock: Any,
            ids: Any,
            *,
            worktree_path: str | Path,
            runner_type: AgentRunnerType,
            runner_config: dict[str, Any] | None = None,
            artifact_store: Any,
            process_registry: RunnerOwnedProcessRegistry,
        ) -> tuple[GraphController, GraphDispatchExecutor]:
            del runner_config
            assert runner_type == AgentRunnerType.CODEX_SERVER
            assert process_registry is new_registry
            controller = GraphController(sessions, clock, ids, auto_dispatch=False)
            harness.controllers.append(controller)
            return controller, GraphDispatchExecutor(
                sessions,
                controller,
                harness.factory,
                worktree_path=Path(worktree_path),
                artifact_store=artifact_store,
                process_registry=process_registry,
            )

        new_driver = GraphRunDriver(
            harness.app.state.session_factory,
            harness.create_service,
            runtime_builder=runtime_builder,
            process_registry=new_registry,
        )
        restarted_outcomes: list[Any] = []

        async def run_graph(received_run_id: str) -> None:
            restarted_outcomes.append(await new_driver.run(received_run_id))

        restarted_consumer = SignalConsumer(
            harness.app.state.session_factory,
            harness.create_service,
            graph_runner=run_graph,
            graph_execution_quiescence_preparer=new_registry.prepare_run_quiescence,
            graph_execution_quiescer=new_registry.quiesce_run,
            graph_safe_effect_drainer=new_driver.quiesce_run,
            graph_owner_checker=new_registry.has_run_owners,
            workflow_preparer=harness.app.state.graph_worktree_preparer.prepare,
            poll_interval=100.0,
        )
        resumed = await harness.client.post(f"/api/runs/{run_id}/resume", json={})
        assert resumed.status_code == 202, resumed.text
        await restarted_consumer._process_run(run_id)
        await restarted_consumer._graph_driver_tasks[run_id]

        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.json()["status"] == "completed", (response.json(), restarted_outcomes)
        events = await harness.events(run_id)
        redispatch = next(
            event.position
            for event in events
            if event.event_type == "lease_granted"
            and event.payload.get("node_id") == "worker-batch-1"
            and event.position > recovery_completed
        )
        assert recovery_completed < redispatch
        projection = await harness.controllers[-1].read_projection(run_id)
        record_ids = list(output_record_payloads_view(projection))
        assert len(record_ids) == len(set(record_ids))
        worker_attempts = [
            attempt
            for attempt in execution_attempts_view(projection).values()
            if attempt.node_id == "worker-batch-1"
        ]
        assert len(worker_attempts) == 2
        assert {attempt.state for attempt in worker_attempts} == {"recovered", "finalized"}
        assert new_registry.run_owner_count(run_id) == 0
        assert all(lease.state != "active" for lease in leases_view(projection).values())
    finally:
        if restarted_consumer is not None:
            await restarted_consumer.stop()
        await harness.client.aclose()
        await harness.app.state.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_oversized_discovery_exhausts_bounded_retries_and_blocks_publicly(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="oversized",
    )
    try:
        run_id = await harness.create_and_start()
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        await harness.consumer._process_run(run_id)
        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.json()["status"] == "paused"
        assert response.json()["pause_reason"] == "graph_blocked"
        assert "maximum is 32768 bytes" in response.json()["last_error"]
        assert outcome.completed is False
        assert harness.factory.discovery_attempts == 3

        events = await harness.events(run_id)
        projection = await harness.controllers[-1].read_projection(run_id)
        assert sum(event.event_type == "runtime_retry_scheduled" for event in events) == 2
        assert [context.node_id for context in harness.factory.execution_contexts] == [
            "planner-s-01",
            "worker-discovery",
            "worker-discovery",
            "worker-discovery",
        ]
        assert all(lease.state != "active" for lease in leases_view(projection).values())
        assert harness.process_registry.run_owner_count(run_id) == 0
    finally:
        await harness.close()
