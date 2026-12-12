from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace
from typing import Any, cast, Literal

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config.enums import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    apply_command,
    Actor,
    ActorKind,
    boundary_manifest_hash,
    build_projection,
    CheckCommandBindingError,
    check_results_view,
    EventEnvelope,
    FakeClock,
    GraphProjection,
    GraphCommandContext,
    SequentialIdGenerator,
    initial_projection,
    node_payload_view,
    reliable_plan_assignment_carrier,
    reduce_event,
)
from orchestrator.git import snapshot
from orchestrator.graph_runtime import (
    CheckWorkspaceExecutionRequest,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphController,
    GraphEventStore,
    StaticGraphAgentFactory,
    execute_check_workspace,
)
from orchestrator.graph_runtime.dispatch import (
    DEFAULT_GAP_PLANNER_RUNTIME_DEATH_MAX_ATTEMPTS,
    _accepted_snapshot_git_identity,
    _callback_conflict_reason,
    _callback_has_stale_rejection,
    _bound_file_state_snapshot,
    _declared_output_contract_error,
    _execute_check_command,
    _output_records_for_submit,
    _planner_evidence,
    _prompt_for_node,
    _prompt_summary_for_node,
    _requirements_for_node,
    _runtime_death_max_attempts,
    _semantic_output_records_from_submit_args,
    _full_raw_patch_validation_diagnostics,
)
from orchestrator.graph_runtime.graph_mcp_registry import GraphMcpExecutionRegistry
from orchestrator.graph_runtime.general_submission import _is_callback_conflict
from orchestrator.graph_runtime.process_ownership import ExecutionCancellation
from orchestrator.runners.types import (
    AgentMetadataCallback,
    AgentRunnerInfo,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    SubmitCallback,
)
from orchestrator.runners import (
    build_codex_server_prompt,
    build_dynamic_tool_specs,
    CodexServerAgent,
    SubmissionAcknowledgement,
    SubmissionRejectedError,
    validate_reliable_plan_tool_specs,
)
from orchestrator.runners.graph_tool_routing import normalize_patch_payload
from tests.unit.graph_test_utils import canonical_event_payload
from tests.unit.test_graph_decisions import _revision_events


def _context(
    *,
    node_id: str = "worker-1",
    node_kind: str = "worker",
    node_role: str = "",
    node_payload: dict[str, Any] | None = None,
    worktree_path: str = "/tmp/worktree",
    graph_events: list[EventEnvelope] | None = None,
    graph_projection: GraphProjection | None = None,
) -> GraphDispatchContext:
    payload = {
        "node_id": node_id,
        "kind": node_kind,
        "role": node_role,
        "task_id": "task-1",
        "title": "Task 1",
        "task_context": "Do the work.",
    }
    payload.update(node_payload or {})
    return GraphDispatchContext(
        run_id="run-1",
        node_id=node_id,
        node_kind=node_kind,
        node_role=node_role,
        node_payload=payload,
        requirements=["R1: Pass"],
        worktree_path=worktree_path,
        lease_id="lease-1",
        lease_generation=1,
        execution_id="exec-1",
        base_snapshot_id="routine-snapshot",
        dispatch_event_id="dispatch-1",
        graph_projection=graph_projection or _project(graph_events or []),
        graph_events=graph_events or [],
    )


def _real_dispatch_executor(
    executor_type: type[GraphDispatchExecutor] = GraphDispatchExecutor,
    *,
    running_executions: dict[str, asyncio.Task[None]] | None = None,
) -> GraphDispatchExecutor:
    engine = create_engine()
    session_factory = create_session_factory(engine)
    controller = GraphController(
        session_factory,
        FakeClock(),
        SequentialIdGenerator(),
        auto_dispatch=False,
    )
    executor = executor_type(
        session_factory,
        controller,
        StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER),
        worktree_path="/tmp/worktree",
        artifact_store=FilesystemArtifactStore(Path("/tmp/test-graph-artifacts")),
        running_executions=running_executions,
    )
    executor._test_engine = engine
    return executor


def _event(event_type: str, payload: dict[str, Any], position: int = -1) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"{event_type}-{position}",
        run_id="run-1",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=canonical_event_payload(event_type, payload),
    )


def _reliable_assignment_payload(*, model: str = "gpt-role") -> dict[str, Any]:
    assignment = {
        "runner_type": "codex_server",
        "model": model,
        "profile": "coder",
    }
    arm = {
        "arm_id": "sealed-arm",
        "planner": {**assignment, "profile": "architect"},
        "discovery_worker": assignment,
        "implementation_worker": assignment,
        "correction_worker": assignment,
        "verifier": assignment,
        "successor_planner": {**assignment, "profile": "architect"},
    }
    carrier = reliable_plan_assignment_carrier(
        skeleton_id="reliable-plan-fff4f6b7-v1",
        arm=arm,
        selected_runner_type="codex_server",
    )
    return {
        "reliable_plan_skeleton_id": carrier.skeleton_id,
        "reliable_plan_assignment_carrier": carrier.model_dump(mode="json"),
        "reliable_plan_assignment_role": "implementation_worker",
        "reliable_plan_selected_runner_type": "codex_server",
        "runner_model_override": model,
        "profile": "coder",
        "access_mode": "write",
    }


def _reliable_projection(payload: dict[str, Any]) -> GraphProjection:
    root_payload = {
        **payload,
        "node_id": "root",
        "kind": "root",
        "role": "run_root",
        "state": "completed",
        "reliable_plan_assignment_role": "planner",
        "runner_model_override": "gpt-role",
        "profile": "architect",
    }
    return _project([_event("node_created", root_payload, 1)])


def test_static_factory_uses_exact_sealed_assignment_over_base_model() -> None:
    captured: dict[str, Any] = {}

    def build_runner(
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any],
        *,
        run_id: str,
        phase: str,
    ) -> Any:
        captured.update(
            runner_type=runner_type,
            runner_config=runner_config,
            run_id=run_id,
            phase=phase,
        )
        return object()

    factory = StaticGraphAgentFactory(
        AgentRunnerType.CODEX_SERVER,
        {"model": "base", "reasoning_effort": "high"},
        runner_builder=build_runner,
    )
    payload = _reliable_assignment_payload()
    factory.create_runner(
        _context(node_payload=payload, graph_projection=_reliable_projection(payload))
    )

    assert captured["runner_config"] == {
        "model": "gpt-role",
        "reasoning_effort": "high",
    }


def test_static_factory_rejects_tampered_reliable_plan_model_stamp() -> None:
    payload = _reliable_assignment_payload()
    payload["runner_model_override"] = "agent-authored-model"
    factory = StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER)

    with pytest.raises(ValueError, match="model stamp does not match carrier"):
        factory.create_runner(
            _context(node_payload=payload, graph_projection=_reliable_projection(payload))
        )


@pytest.mark.parametrize(
    ("node_id", "kind", "role"),
    [
        ("planner-old", "planner", "planner"),
        ("worker-old", "worker", "worker"),
        ("verifier-old", "verifier", "verifier"),
        ("planner-recovery-old", "planner", "recovery_planner"),
    ],
)
def test_historical_unsealed_reliable_plan_replay_is_readable_but_not_executable(
    node_id: str,
    kind: str,
    role: str,
) -> None:
    historical_payloads = [
        {"node_id": "root", "kind": "root", "role": "run_root", "state": "completed"},
        {
            "node_id": "planner-old",
            "kind": "planner",
            "role": "planner",
            "state": "planned",
            "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
        },
        {"node_id": "worker-old", "kind": "worker", "role": "worker", "state": "planned"},
        {
            "node_id": "verifier-old",
            "kind": "verifier",
            "role": "verifier",
            "state": "planned",
        },
        {
            "node_id": "planner-recovery-old",
            "kind": "planner",
            "role": "recovery_planner",
            "state": "planned",
            "recovery_of_node_id": "worker-old",
        },
    ]
    events = [
        _event("node_created", payload, index)
        for index, payload in enumerate(historical_payloads, start=1)
    ]
    replayed = _project(events)
    payload = next(item for item in historical_payloads if item["node_id"] == node_id)
    context = _context(
        node_id=node_id,
        node_kind=kind,
        node_role=role,
        node_payload=payload,
        graph_events=events,
        graph_projection=replayed,
    )

    assert node_payload_view(replayed, node_id) is not None
    with pytest.raises(ValueError, match="historical runs remain readable but cannot execute"):
        StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER).create_runner(context)


def _project(events: list[EventEnvelope]) -> GraphProjection:
    projection = initial_projection()
    for event in events:
        projection = reduce_event(projection, event)
    return projection


def test_bound_record_hydration_policy_shapes_prompt_records() -> None:
    events = [
        _event(
            "edge_created",
            {
                "edge_id": "edge-structured",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "planner-1",
                "to_port": "structured",
                "prompt_hydration_policy": "structured_json",
            },
            1,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-inline",
                "from_node_id": "worker-2",
                "from_port": "candidate",
                "to_node_id": "planner-1",
                "to_port": "inline",
                "prompt_hydration_policy": "inline_summary",
            },
            2,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-artifact",
                "from_node_id": "context-1",
                "from_port": "artifact",
                "to_node_id": "planner-1",
                "to_port": "artifact",
                "prompt_hydration_policy": "artifact_reference",
            },
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-tool",
                "from_node_id": "worker-3",
                "from_port": "candidate",
                "to_node_id": "planner-1",
                "to_port": "tool",
                "prompt_hydration_policy": "tool_only",
            },
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-later",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "planner-1",
                "to_port": "later_evidence",
                "prompt_hydration_policy": "structured_json",
            },
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-structured",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "full candidate"},
            },
            5,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-inline",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-2",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "short candidate"},
            },
            6,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "artifact-1",
                "record_kind": "graph_record",
                "record_type": "artifact_reference",
                "producer_node_id": "context-1",
                "port": "artifact",
                "schema": "ContextArtifact",
                "value": {
                    "artifact_id": "spec",
                    "artifact_type": "context_source",
                    "uri": "docs/spec.md",
                    "summary": "Feature spec",
                },
            },
            7,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-tool",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-3",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "tool only candidate"},
            },
            8,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-structured",
                "to_node_id": "planner-1",
                "to_port": "structured",
                "record_ids": ["candidate-structured"],
            },
            9,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-inline",
                "to_node_id": "planner-1",
                "to_port": "inline",
                "record_ids": ["candidate-inline"],
            },
            10,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-artifact",
                "to_node_id": "planner-1",
                "to_port": "artifact",
                "record_ids": ["artifact-1"],
            },
            11,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-tool",
                "to_node_id": "planner-1",
                "to_port": "tool",
                "record_ids": ["candidate-tool"],
            },
            12,
        ),
    ]
    context = _context(
        node_id="planner-1",
        node_kind="planner",
        node_role="planner",
        graph_events=events,
    )

    bound_records = _planner_evidence(
        context,
        context.graph_projection,
        context.graph_events,
    )["bound_records"]

    structured = bound_records["structured"][0]
    assert structured["hydration_policy"] == "structured_json"
    assert structured["record_payload"]["value"] == {"summary": "full candidate"}

    inline = bound_records["inline"][0]
    assert inline["hydration_policy"] == "inline_summary"
    assert inline["record_summary"] == {
        "record_id": "candidate-inline",
        "record_type": "candidate",
        "schema": "ImplementationCandidate",
        "candidate_id": "candidate-inline",
        "summary": "short candidate",
    }
    assert "record_payload" not in inline

    artifact = bound_records["artifact"][0]
    assert artifact["hydration_policy"] == "artifact_reference"
    assert artifact["record_reference"] == {
        "record_id": "artifact-1",
        "record_type": "artifact_reference",
        "schema": "ContextArtifact",
        "producer_node_id": "context-1",
        "producer_port": "artifact",
        "artifact_id": "spec",
        "artifact_type": "context_source",
        "uri": "docs/spec.md",
        "summary": "Feature spec",
    }
    assert "record_payload" not in artifact

    tool_only = bound_records["tool"][0]
    assert tool_only == {
        "record_id": "candidate-tool",
        "record_kind": "output",
        "hydration_policy": "tool_only",
        "status": "accepted",
        "omitted_from_prompt": True,
    }


def test_prompt_summary_reports_final_truncated_and_omitted_record_dispositions() -> None:
    events = [
        _event(
            "edge_created",
            {
                "edge_id": "edge-large",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "planner-1",
                "to_port": "evidence",
                "prompt_hydration_policy": "structured_json",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "aaa-large-record",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "aaa-large-record",
                "task_region_id": "region-1",
                "attempt_number": 1,
                "value": {"summary": "x" * 50_000},
            },
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "zzz-later-record",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "zzz-later-record",
                "task_region_id": "region-1",
                "attempt_number": 1,
                "value": {"summary": "later"},
            },
            3,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-large",
                "to_node_id": "planner-1",
                "to_port": "evidence",
                "record_ids": ["aaa-large-record", "zzz-later-record"],
            },
            4,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-later",
                "to_node_id": "planner-1",
                "to_port": "later_evidence",
                "record_ids": ["zzz-later-record"],
            },
            5,
        ),
    ]
    context = _context(
        node_id="planner-1",
        node_kind="planner",
        node_role="planner",
        graph_events=events,
    )

    prompt = _prompt_for_node(context)
    records = _prompt_summary_for_node(context)["bound_records"]

    assert "aaa-large-record" in prompt
    assert "zzz-later-record" not in prompt
    assert records["evidence"][0]["prompt_disposition"] == "truncated"
    assert records["later_evidence"][0]["prompt_disposition"] == "omitted"
    assert records["later_evidence"][0]["omitted_from_prompt"] is True


def test_requirements_for_node_prefers_typed_requirement_record() -> None:
    events = [
        _event(
            "node_created",
            {
                "node_id": "requirement-1",
                "kind": "requirement",
                "state": "completed",
                "requirement": {"id": "legacy", "desc": "legacy text"},
                "requirement_record": {
                    "record_id": "requirement-1",
                    "record_kind": "graph_record",
                    "record_type": "requirement_record",
                    "producer_node_id": "requirement-1",
                    "port": "requirement",
                    "schema": "RequirementRecord",
                    "value": {
                        "id": "R-01",
                        "text": "Typed requirement text.",
                        "desc": "Typed requirement text.",
                        "priority": "critical",
                    },
                },
            },
            1,
        ),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "planned"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-requirement",
                "from_node_id": "requirement-1",
                "from_port": "requirement",
                "to_node_id": "worker-1",
                "to_port": "requirement_requirement-1",
                "required": True,
            },
            3,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-requirement",
                "to_node_id": "worker-1",
                "to_port": "requirement_requirement-1",
                "record_ids": ["requirement-1"],
                "bound_at_position": 4,
            },
            4,
        ),
    ]

    assert _requirements_for_node(events, "worker-1") == ["R-01: Typed requirement text."]


def test_requirements_for_node_falls_back_to_dynamic_feature_acceptance() -> None:
    events = [
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "state": "completed",
                "snapshot": {
                    "dynamic_feature": {
                        "feature_spec_content": "Write the smoke artifact.",
                        "acceptance_command": "test -f smoke.txt",
                    }
                },
            },
            1,
        ),
        _event(
            "node_created",
            {"node_id": "verifier-1", "kind": "verifier", "state": "planned"},
            2,
        ),
    ]

    assert _requirements_for_node(events, "verifier-1") == [
        "dynamic_feature_acceptance: Write the smoke artifact. "
        "Acceptance command: test -f smoke.txt"
    ]


def test_bound_requirements_override_dynamic_feature_acceptance() -> None:
    events = [
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "state": "completed",
                "snapshot": {
                    "dynamic_feature": {
                        "feature_spec_content": "Fallback should not appear.",
                        "acceptance_command": "test -f fallback.txt",
                    }
                },
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "requirement-1",
                "kind": "requirement",
                "state": "completed",
                "requirement": {"id": "R-01", "desc": "Explicit requirement."},
            },
            2,
        ),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "planned"}, 3),
        _event(
            "edge_created",
            {
                "edge_id": "edge-requirement",
                "from_node_id": "requirement-1",
                "from_port": "requirement",
                "to_node_id": "worker-1",
                "to_port": "requirement_requirement-1",
                "required": True,
            },
            4,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-requirement",
                "to_node_id": "worker-1",
                "to_port": "requirement_requirement-1",
                "record_ids": ["requirement-1"],
                "bound_at_position": 5,
            },
            5,
        ),
    ]

    assert _requirements_for_node(events, "worker-1") == ["R-01: Explicit requirement."]


def test_callback_conflict_reason_reports_submit_rejection() -> None:
    events = [
        _event(
            "callback_rejected_conflict",
            {"reason": "verification record at index 0 missing grades"},
            1,
        )
    ]

    assert _callback_conflict_reason(events) == "verification record at index 0 missing grades"


def test_callback_conflict_reason_reports_stale_rejection() -> None:
    events = [
        _event("callback_rejected_stale", {"reason": "lease revoked"}, 1),
    ]

    assert _callback_conflict_reason(events) == "lease revoked"


def test_callback_stale_classification_uses_typed_outcome_not_reason_wording() -> None:
    assert not _callback_has_stale_rejection(
        [_event("command_rejected", {"reason": "candidate says stale in output"}, 1)]
    )
    assert _callback_has_stale_rejection(
        [_event("callback_rejected_stale", {"reason": "lease revoked"}, 1)]
    )
    assert _callback_has_stale_rejection(
        [
            _event(
                "callback_duplicate_returned",
                {
                    "prior_result": {
                        "outcome": "callback_rejected_stale",
                        "payload": {"reason": "lease revoked"},
                    }
                },
                1,
            )
        ]
    )


def test_nondecision_callback_conflict_excludes_command_validation_rejection() -> None:
    assert _is_callback_conflict(
        [_event("callback_rejected_conflict", {"reason": "lease changed"}, 1)]
    )
    assert not _is_callback_conflict(
        [_event("command_rejected", {"reason": "candidate payload invalid"}, 1)]
    )


def test_callback_conflict_reason_raises_on_duplicate_of_conflict_rejection() -> None:
    events = [
        _event(
            "callback_duplicate_returned",
            {
                "reason": "duplicate idempotency key",
                "prior_result": {
                    "outcome": "callback_rejected_conflict",
                    "payload": {"reason": "node not running: completed"},
                },
            },
            1,
        )
    ]

    assert _callback_conflict_reason(events) == "node not running: completed"


def test_callback_conflict_reason_raises_on_duplicate_of_stale_rejection() -> None:
    events = [
        _event(
            "callback_duplicate_returned",
            {
                "reason": "duplicate idempotency key",
                "prior_result": {
                    "outcome": "callback_rejected_stale",
                    "payload": {"reason": "lease revoked"},
                },
            },
            1,
        )
    ]

    assert _callback_conflict_reason(events) == "lease revoked"


def test_callback_conflict_reason_ignores_duplicate_of_accepted_callback() -> None:
    events = [
        _event(
            "callback_duplicate_returned",
            {
                "reason": "duplicate idempotency key",
                "prior_result": {
                    "outcome": "callback_accepted",
                    "payload": {"node_id": "worker-1"},
                },
            },
            1,
        )
    ]

    assert _callback_conflict_reason(events) is None


class OutputAgent:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self.submitted = False

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(agent_runner_type=AgentRunnerType.CLI_SUBPROCESS, name="output")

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
        if on_output is not None:
            await on_output(self._lines)
        await on_submit()
        self.submitted = True
        return ExecutionResult(success=True)

    async def cancel(self) -> None:
        return None


class NoSubmitAgent(OutputAgent):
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
        if on_output is not None:
            await on_output(self._lines)
        return ExecutionResult(success=True)


class DoubleSubmitAgent(OutputAgent):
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
        await on_submit()
        await on_submit()
        return ExecutionResult(success=True)


class BlockingSubmitAgent(OutputAgent):
    def __init__(self, started: list[str], release: asyncio.Event) -> None:
        super().__init__([])
        self._started = started
        self._release = release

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
        self._started.append(context.node_id)
        await self._release.wait()
        await on_submit()
        return ExecutionResult(success=True)


class RecordingSubmitAgent(OutputAgent):
    def __init__(self, started: list[str]) -> None:
        super().__init__([])
        self._started = started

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
        self._started.append(context.node_id)
        await on_submit()
        return ExecutionResult(success=True)


class WritingBlockingAgent(OutputAgent):
    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__([])
        self._started = started
        self._release = release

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
        (Path(context.working_dir) / "candidate.txt").write_text("writer-value", encoding="utf-8")
        self._started.set()
        await self._release.wait()
        await on_submit()
        return ExecutionResult(success=True)


class PatchThenSubmitAgent(OutputAgent):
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
        assert context.graph_patch_callback is not None
        await context.graph_patch_callback(
            {
                "patch_id": "patch-1",
                "base_graph_position": 3,
                "ops": [{"op": "create_node", "node": {"node_id": "worker-2"}}],
            }
        )
        await on_submit()
        self.submitted = True
        return ExecutionResult(success=True)


class SuccessorPatchThenSubmitAgent(OutputAgent):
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
        assert context.graph_patch_callback is not None
        await context.graph_patch_callback(
            {
                "patch_id": "patch-successor",
                "base_graph_position": 3,
                "macro_invocations": [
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
                ],
            }
        )
        await on_submit()
        self.submitted = True
        return ExecutionResult(success=True)


class FinalizationPatchThenSubmitAgent(OutputAgent):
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
        assert context.graph_patch_callback is not None
        await context.graph_patch_callback(
            {
                "patch_id": "patch-finalization",
                "base_graph_position": 3,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "batch-worker",
                            "kind": "worker",
                            "semantic_stage": "effectful_batch",
                        },
                    },
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "final-acceptance",
                            "kind": "check",
                            "semantic_stage": "final_acceptance",
                            "command_binding": "dynamic_feature_acceptance",
                        },
                    },
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "final-audit",
                            "kind": "verifier",
                            "role": "verifier",
                            "semantic_stage": "final_audit",
                        },
                    },
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "final-gate",
                            "kind": "final_gate",
                            "role": "final_gate",
                        },
                    },
                ],
            }
        )
        await on_submit()
        self.submitted = True
        return ExecutionResult(success=True)


class NoOpPatchThenSubmitAgent(OutputAgent):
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
        assert context.graph_patch_callback is not None
        await context.graph_patch_callback(
            {
                "patch_id": "patch-1",
                "base_graph_position": 3,
                "ops": [],
            }
        )
        await on_submit()
        self.submitted = True
        return ExecutionResult(success=True)


class RecordingExecutor(GraphDispatchExecutor):
    def __init__(
        self,
        on_agent_output: Any = None,
        graph_patch_feedback: str = "graph patch accepted",
        agent_factory: Any = None,
        running_executions: dict[str, asyncio.Task[None]] | None = None,
    ) -> None:
        self._test_engine = create_engine()
        session_factory = create_session_factory(self._test_engine)
        controller = GraphController(
            session_factory,
            FakeClock(),
            SequentialIdGenerator(),
            auto_dispatch=False,
        )
        super().__init__(
            session_factory,
            controller,
            agent_factory
            if agent_factory is not None
            else StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER),
            worktree_path="/tmp/worktree",
            artifact_store=FilesystemArtifactStore(Path("/tmp/test-graph-artifacts")),
            on_agent_output=on_agent_output,
            running_executions=running_executions,
        )
        self.started: list[GraphDispatchContext] = []
        self.submitted: list[GraphDispatchContext] = []
        self.submitted_checks: list[tuple[GraphDispatchContext, dict[str, Any]]] = []
        self.joins: list[GraphDispatchContext] = []
        self.final_gates: list[GraphDispatchContext] = []
        self.graph_patches: list[tuple[GraphDispatchContext, dict[str, Any]]] = []
        self.heartbeats: list[GraphDispatchContext] = []
        self.failures: list[str] = []
        self.graph_patch_feedback = graph_patch_feedback
        self.dispatch_context: GraphDispatchContext | None = None
        self._general_submission_override = self._record_submission_override
        self._managed_execution_override = False

    async def _build_dispatch_context(self, item: Any) -> GraphDispatchContext:
        if self.dispatch_context is None:
            return await super()._build_dispatch_context(item)
        return self.dispatch_context

    async def _acknowledge_start(self, context: GraphDispatchContext) -> None:
        self.started.append(context)

    async def _record_start_heartbeat(self, context: GraphDispatchContext) -> None:
        self.heartbeats.append(context)

    async def _record_runner_baseline(self, context: GraphDispatchContext, baseline: Any) -> None:
        del context, baseline

    async def _ensure_submission_gate_baseline(
        self, context: GraphDispatchContext, boundary: Any
    ) -> None:
        del context, boundary

    async def _record_submission_override(
        self,
        context: GraphDispatchContext,
        grades: list[tuple[str, str, str | None]],
        output_records: list[dict[str, object]] | None,
    ) -> None:
        del grades, output_records
        self.submitted.append(context)

    async def _submit_graph_patch_callback(
        self,
        context: GraphDispatchContext,
        patch_payload: dict[str, Any],
        *,
        managed: bool = True,
    ) -> str:
        del managed
        self.graph_patches.append((context, patch_payload))
        return self.graph_patch_feedback

    async def _submit_check_result(
        self,
        context: GraphDispatchContext,
        record: dict[str, Any],
    ) -> None:
        self.submitted_checks.append((context, record))

    async def _run_final_gate(self, context: GraphDispatchContext) -> None:
        self.final_gates.append(context)

    async def _run_join(self, context: GraphDispatchContext) -> None:
        self.joins.append(context)

    async def _agent_died(self, context: GraphDispatchContext, reason: str) -> None:
        self.failures.append(reason)

    async def _invalid_execution_contract(
        self,
        context: GraphDispatchContext,
        reason: str,
        *,
        cancellation: ExecutionCancellation | None = None,
    ) -> None:
        del context, cancellation
        self.failures.append(reason)

    async def _dispatch_failed(
        self,
        run_id: str,
        *,
        node_id: str,
        lease_id: str,
        execution_id: str,
        lease_generation: int,
        reason: str,
        error_class: Literal["agent_binding_missing", "invalid_execution_contract"],
    ) -> None:
        self.failures.append(reason)


class GraphMcpUrlCapturingAgent(OutputAgent):
    """Fake agent that asserts the per-execution graph MCP route is live
    during execute() and records the token for the caller to check
    afterward."""

    def __init__(self, registry: GraphMcpExecutionRegistry, captured_tokens: list[str]) -> None:
        super().__init__([])
        self._registry = registry
        self._captured_tokens = captured_tokens
        self.submit_callback: SubmitCallback | None = None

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
        assert context.graph_mcp_url is not None
        assert context.graph_mcp_url.startswith("http://test-base:9000/mcp-graph/")
        token = context.graph_mcp_url.removeprefix("http://test-base:9000/mcp-graph/").removesuffix(
            "/sse"
        )
        self._captured_tokens.append(token)
        assert self._registry.get(token) is not None, "route must be mounted during execute()"
        # node_role="planner" requires an accepted graph patch before submit is
        # allowed (see _requires_graph_patch_before_submit) — go through the
        # same graph_patch_callback path a real claude_cli planner would use.
        if context.graph_patch_callback is not None:
            await context.graph_patch_callback(
                {"patch_id": "patch-1", "base_graph_position": 3, "ops": []}
            )
        await on_submit()
        self.submitted = True
        return ExecutionResult(success=True)


class CallbackCapturingGraphMcpAgent(GraphMcpUrlCapturingAgent):
    """Keeps runner callbacks long enough to exercise late-delivery guards."""

    def __init__(
        self,
        registry: GraphMcpExecutionRegistry,
        captured_tokens: list[str],
        *,
        submit_patch: bool,
    ) -> None:
        super().__init__(registry, captured_tokens)
        self._submit_patch = submit_patch
        self.submit_callback: SubmitCallback | None = None
        self.patch_callback: Callable[[dict[str, Any]], Awaitable[str]] | None = None
        self.acknowledgements: list[Any] = []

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
        assert context.graph_mcp_url is not None
        token = context.graph_mcp_url.removeprefix("http://test-base:9000/mcp-graph/").removesuffix(
            "/sse"
        )
        self._captured_tokens.append(token)
        assert self._registry.get(token) is not None
        self.submit_callback = on_submit
        self.patch_callback = context.graph_patch_callback
        if self._submit_patch:
            assert self.patch_callback is not None
            await self.patch_callback(
                {"patch_id": f"patch-{context.execution_id}", "base_graph_position": 3, "ops": []}
            )
        self.acknowledgements.append(await on_submit())
        return ExecutionResult(success=True)


class CancellingGraphMcpAgent(OutputAgent):
    def __init__(
        self, registry: GraphMcpExecutionRegistry, started: asyncio.Event, command: str
    ) -> None:
        super().__init__([])
        self._registry = registry
        self._started = started
        self._command = command
        self.submit_callback: SubmitCallback | None = None
        self.token: str | None = None
        self.endpoint: str | None = None

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(agent_runner_type=AgentRunnerType.CLI_SUBPROCESS, name=self._command)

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
        assert context.graph_mcp_url is not None
        token, self.endpoint = context.graph_mcp_url.removeprefix(
            "http://test-base:9000/mcp-graph/"
        ).split("/")
        assert self._registry.get(token) is not None
        self.token = token
        self.submit_callback = on_submit
        self._started.set()
        await asyncio.Event().wait()
        raise AssertionError("cancelled runner unexpectedly returned")


class RecordingExecutorWithGraphMcp(RecordingExecutor):
    def __init__(self, registry: GraphMcpExecutionRegistry) -> None:
        super().__init__()
        self._graph_mcp_registry = registry
        self._base_url = "http://test-base:9000"


class RejectionIsolatingExecutor(RecordingExecutorWithGraphMcp):
    async def _record_submission_override(
        self,
        context: GraphDispatchContext,
        grades: list[tuple[str, str, str | None]],
        output_records: list[dict[str, object]] | None,
    ) -> None:
        del grades, output_records
        if context.execution_id == "exec-rejected":
            raise SubmissionRejectedError(
                SubmissionAcknowledgement(
                    disposition="rejected",
                    message="rejected only for this execution",
                    execution_id=context.execution_id,
                    rejection_category="submission_format_rejected",
                )
            )
        self.submitted.append(context)


class _NeverFinishingCodexTransport:
    """Injected real-adapter transport that blocks after one tool call."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.recv_cancelled = False
        self._messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        for message in (
            {"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "test"}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {"thread": {"id": "thread-capped"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "result": {"turn": {"id": "turn-capped", "status": "inProgress"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "item/tool/call",
                "params": {
                    "tool": "construct_reliable_plan_region",
                    "arguments": {
                        "patch_id": "capped-invalid",
                        "base_graph_position": 1,
                        "operation_key": "capped-invalid",
                        "scope": "batch",
                        "objective": "invalid proposal",
                        "requirement_ids": ["R1"],
                        "dependencies": [],
                        "acceptance": ["pass"],
                        "checks": [],
                        "rubric": ["valid"],
                    },
                },
            },
        ):
            self._messages.put_nowait(message)

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    async def recv(self) -> dict[str, Any]:
        try:
            return await self._messages.get()
        except asyncio.CancelledError:
            self.recv_cancelled = True
            raise

    async def close(self) -> None:
        return None


class _CappedRecordingExecutor(RecordingExecutor):
    async def _reliable_plan_rejection_limit_reached(self, context: GraphDispatchContext) -> bool:
        del context
        return True


@pytest.mark.asyncio
async def test_capped_reliable_plan_rejection_cancels_nonterminating_codex_execution() -> None:
    transport = _NeverFinishingCodexTransport()
    agent = CodexServerAgent(api_key=None, _transport=transport, _environ={})
    executor = _CappedRecordingExecutor(
        graph_patch_feedback="graph patch capped-invalid rejected: invalid macro arguments"
    )
    context = _context(
        node_id="planner-capped",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
            "available_tools": ["construct_reliable_plan_region"],
        },
    )

    task = asyncio.create_task(executor._run_agent(context, agent))
    await asyncio.wait_for(task, timeout=1)

    assert transport.recv_cancelled is True
    tool_response = next(message for message in transport.sent if message.get("id") == 10)
    assert tool_response["result"]["contentItems"] == [
        {
            "type": "inputText",
            "text": "graph patch capped-invalid rejected: invalid macro arguments",
        }
    ]
    assert executor.graph_patches[0][1]["patch_id"] == "capped-invalid"


@pytest.mark.asyncio
async def test_graph_mcp_route_mounted_during_execute_and_unmounted_after() -> None:
    registry = GraphMcpExecutionRegistry()
    context = _context(node_id="planner-1", node_kind="planner", node_role="planner")
    captured_tokens: list[str] = []
    agent = GraphMcpUrlCapturingAgent(registry, captured_tokens)
    executor = RecordingExecutorWithGraphMcp(registry)

    await executor._run_agent(context, agent)

    assert executor.failures == []
    assert executor.submitted == [context]
    assert len(captured_tokens) == 1
    assert registry.get(captured_tokens[0]) is None, "route must be unmounted after execute()"


@pytest.mark.asyncio
async def test_per_execution_sessions_isolate_flags_mcp_routes_and_acknowledgements() -> None:
    registry = GraphMcpExecutionRegistry()
    executor = RecordingExecutorWithGraphMcp(registry)
    first_context = _context(node_id="planner-first", node_kind="planner", node_role="planner")
    rejected_context = replace(
        _context(node_id="planner-rejected", node_kind="planner", node_role="planner"),
        execution_id="exec-rejected",
    )
    second_context = replace(
        _context(node_id="planner-second", node_kind="planner", node_role="planner"),
        execution_id="exec-second",
    )
    tokens: list[str] = []
    first = CallbackCapturingGraphMcpAgent(registry, tokens, submit_patch=True)
    rejected = CallbackCapturingGraphMcpAgent(registry, tokens, submit_patch=False)
    second = CallbackCapturingGraphMcpAgent(registry, tokens, submit_patch=True)

    await executor._run_agent(first_context, first)
    await executor._run_agent(rejected_context, rejected)
    await executor._run_agent(second_context, second)

    assert executor.submitted == [first_context, second_context]
    assert len(executor.failures) == 1
    assert "submission_format_rejected" in executor.failures[0]
    assert "planner nodes must call submit_graph_patch before submit" in executor.failures[0]
    assert [ack.execution_id for ack in [*first.acknowledgements, *second.acknowledgements]] == [
        "exec-1",
        "exec-second",
    ]
    assert len(tokens) == 3
    assert len(set(tokens)) == 3
    assert all(registry.get(token) is None for token in tokens)


@pytest.mark.asyncio
async def test_per_execution_sessions_do_not_share_submission_rejection_state() -> None:
    registry = GraphMcpExecutionRegistry()
    executor = RejectionIsolatingExecutor(registry)
    rejected_context = replace(
        _context(node_id="planner-rejection", node_kind="planner", node_role="planner"),
        execution_id="exec-rejected",
    )
    accepted_context = replace(
        _context(node_id="planner-accepted", node_kind="planner", node_role="planner"),
        execution_id="exec-accepted",
    )
    tokens: list[str] = []
    rejected = CallbackCapturingGraphMcpAgent(registry, tokens, submit_patch=True)
    accepted = CallbackCapturingGraphMcpAgent(registry, tokens, submit_patch=True)

    await executor._run_agent(rejected_context, rejected)
    await executor._run_agent(accepted_context, accepted)

    assert executor.submitted == [accepted_context]
    assert accepted.acknowledgements[0].execution_id == "exec-accepted"
    assert len(tokens) == 2
    assert all(registry.get(token) is None for token in tokens)


@pytest.mark.asyncio
async def test_late_callbacks_are_rejected_and_mcp_is_cleaned_after_normal_exit() -> None:
    registry = GraphMcpExecutionRegistry()
    executor = RecordingExecutorWithGraphMcp(registry)
    tokens: list[str] = []
    agent = CallbackCapturingGraphMcpAgent(registry, tokens, submit_patch=True)

    await executor._run_agent(
        _context(node_id="planner-late", node_kind="planner", node_role="planner"), agent
    )

    assert agent.submit_callback is not None
    assert agent.patch_callback is not None
    with pytest.raises(ValueError, match="execution callback rejected"):
        await agent.submit_callback()
    with pytest.raises(ValueError, match="execution callback rejected"):
        await agent.patch_callback({"patch_id": "late", "base_graph_position": 3, "ops": []})
    assert registry.get(tokens[0]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "endpoint"), [("claude", "sse"), ("/opt/bin/codex", "mcp")])
async def test_late_callbacks_are_rejected_and_mcp_is_cleaned_after_cancellation(
    command: str, endpoint: str
) -> None:
    registry = GraphMcpExecutionRegistry()
    executor = RecordingExecutorWithGraphMcp(registry)
    started = asyncio.Event()
    agent = CancellingGraphMcpAgent(registry, started, command)
    context = _context(node_id="planner-cancel", node_kind="planner", node_role="planner")

    task = asyncio.create_task(executor._run_agent(context, agent))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert agent.endpoint == endpoint
    assert agent.submit_callback is not None
    with pytest.raises(ValueError, match="execution callback rejected"):
        await agent.submit_callback()
    assert agent.token is not None
    assert registry.get(agent.token) is None


@pytest.mark.asyncio
async def test_verifier_node_gets_graph_mcp_route_too() -> None:
    registry = GraphMcpExecutionRegistry()
    context = _context(node_id="verifier-1", node_kind="verifier", node_role="verifier")
    captured_tokens: list[str] = []
    agent = GraphMcpUrlCapturingAgent(registry, captured_tokens)
    executor = RecordingExecutorWithGraphMcp(registry)

    await executor._run_agent(context, agent)

    assert executor.submitted == [context]
    assert len(captured_tokens) == 1


@pytest.mark.asyncio
async def test_worker_clarification_gets_per_execution_graph_mcp_route() -> None:
    registry = GraphMcpExecutionRegistry()
    context = replace(
        _context(node_id="worker-1", node_kind="worker", node_role="builder"),
        runtime_task_id="runtime-task-1",
    )
    captured_tokens: list[str] = []
    agent = GraphMcpUrlCapturingAgent(registry, captured_tokens)
    executor = RecordingExecutorWithGraphMcp(registry)

    await executor._run_agent(context, agent)

    assert executor.submitted == [context]
    assert len(captured_tokens) == 1


class GraphMcpRaisingAgent(OutputAgent):
    """Fake agent that raises during execute() after confirming the
    per-execution graph MCP route is live, to prove the route is unmounted
    even when runner.execute() fails."""

    def __init__(
        self, registry: GraphMcpExecutionRegistry, captured_tokens: list[str], command: str
    ) -> None:
        super().__init__([])
        self._registry = registry
        self._captured_tokens = captured_tokens
        self._command = command

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(agent_runner_type=AgentRunnerType.CLI_SUBPROCESS, name=self._command)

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
        assert context.graph_mcp_url is not None
        token = context.graph_mcp_url.removeprefix("http://test-base:9000/mcp-graph/").split("/")[0]
        self._captured_tokens.append(token)
        assert self._registry.get(token) is not None, "route must be mounted during execute()"
        self.submit_callback = on_submit
        raise RuntimeError("simulated runner crash")


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["claude", "codex"])
async def test_graph_mcp_route_unmounted_when_runner_execute_raises(command: str) -> None:
    registry = GraphMcpExecutionRegistry()
    context = _context(node_id="verifier-1", node_kind="verifier", node_role="verifier")
    captured_tokens: list[str] = []
    agent = GraphMcpRaisingAgent(registry, captured_tokens, command)
    executor = RecordingExecutorWithGraphMcp(registry)

    await executor._run_agent(context, agent)

    assert len(captured_tokens) == 1
    assert registry.get(captured_tokens[0]) is None, "route must be unmounted after a crash"
    assert agent.submit_callback is not None
    with pytest.raises(ValueError, match="execution callback rejected"):
        await agent.submit_callback()
    assert executor.failures == ["simulated runner crash"]


@pytest.mark.asyncio
async def test_no_registry_configured_means_no_graph_mcp_url() -> None:
    """Every existing call site that doesn't pass graph_mcp_registry (the
    default in Task 6 Step 5) gets exactly the pre-Task-6 behavior."""
    context = _context(node_id="planner-1", node_kind="planner", node_role="planner")
    executor = RecordingExecutor()  # no graph_mcp_registry — the plain existing class

    execution_context = executor._execution_context(context, graph_patch_callback=None)

    assert execution_context.graph_mcp_url is None


def test_execution_context_carries_the_serving_base_url_without_showing_it() -> None:
    """Runners that call back for inference need this server's address.

    It stays out of the serialized context, so prepared executions and the
    prompt (which renders `api_base_url`) are unchanged.
    """
    executor = RecordingExecutorWithGraphMcp(GraphMcpExecutionRegistry())
    fresh = executor._execution_context(_context(), graph_patch_callback=None)
    prepared_context = replace(_context(), prepared_execution_json=fresh.model_dump_json())

    prepared = executor._execution_context(prepared_context, graph_patch_callback=None)

    for execution_context in (fresh, prepared):
        assert execution_context.orchestrator_base_url == "http://test-base:9000"
        assert execution_context.api_base_url is None
    assert "test-base" not in fresh.model_dump_json()


def test_execution_context_can_isolate_runner_from_canonical_worktree() -> None:
    context = _context(
        node_role="discovery",
        worktree_path="/canonical/leased-worktree",
        node_payload={
            "access_mode": "read_only",
            "semantic_stage": "discovery",
            "effect_contract": "read_only_semantic",
        },
    )
    executor = RecordingExecutor()

    execution_context = executor._execution_context(
        context,
        working_dir="/disposable/exact-baseline",
    )

    assert execution_context.working_dir == "/disposable/exact-baseline"
    assert context.worktree_path == "/canonical/leased-worktree"


class RecordingOutputSink:
    def __init__(self) -> None:
        self.calls: list[tuple[GraphDispatchContext, list[str]]] = []

    async def __call__(self, context: GraphDispatchContext, lines: list[str]) -> None:
        self.calls.append((context, lines))


class RaisingUsageObserver:
    async def __call__(self, context: GraphDispatchContext, result: Any) -> None:
        del context
        del result
        raise RuntimeError("usage observer unavailable")


@pytest.mark.asyncio
async def test_wait_for_all_timeout_returns_without_cancelling_active_task() -> None:
    release = asyncio.Event()

    async def _blocked() -> None:
        await release.wait()

    task = asyncio.create_task(_blocked())
    running = {"exec-active": task}
    executor = _real_dispatch_executor(running_executions=running)

    await executor.wait_for_all(timeout_seconds=0.0, active_execution_ids={"exec-active"})

    assert not task.done()
    assert running == {"exec-active": task}

    release.set()
    await executor.wait_for_all(active_execution_ids={"exec-active"})

    assert task.done()
    assert running == {}


@pytest.mark.asyncio
async def test_executor_forwards_agent_output_to_callback() -> None:
    context = _context()
    sink = RecordingOutputSink()
    executor = RecordingExecutor(on_agent_output=sink)
    agent = OutputAgent(["line"])

    await executor._run_agent(context, agent)

    assert sink.calls == [(context, ["line"])]
    assert executor.started == [context]
    assert executor.submitted == [context]
    assert executor.failures == []
    assert agent.submitted is True


@pytest.mark.asyncio
async def test_executor_runs_without_output_callback() -> None:
    context = _context()
    executor = RecordingExecutor()
    agent = OutputAgent(["line"])

    await executor._run_agent(context, agent)

    assert executor.started == [context]
    assert executor.submitted == [context]


@pytest.mark.asyncio
async def test_duplicate_runner_submit_after_success_is_idempotent() -> None:
    context = _context()
    executor = RecordingExecutor()

    await executor._run_agent(context, DoubleSubmitAgent([]))

    assert executor.submitted == [context]
    assert executor.failures == []


@pytest.mark.asyncio
@pytest.mark.parametrize("second_kind", ["worker", "verifier"])
async def test_serialized_worktree_execution_prevents_concurrent_baseline_overlap(
    tmp_path: Path,
    second_kind: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    executor = RecordingExecutor()
    started: list[str] = []
    release = asyncio.Event()
    first = _context(node_id="worker-1", worktree_path=str(repo))
    second = replace(
        _context(node_id="worker-2", node_kind=second_kind, worktree_path=str(repo)),
        execution_id="exec-2",
    )

    first_task = asyncio.create_task(
        executor._run_agent_serialized(first, BlockingSubmitAgent(started, release))
    )
    while started != ["worker-1"]:
        if first_task.done():
            await first_task
        await asyncio.sleep(0)
    second_task = asyncio.create_task(
        executor._run_agent_serialized(second, RecordingSubmitAgent(started))
    )
    await asyncio.sleep(0)

    assert started == ["worker-1"]
    release.set()
    done, pending = await asyncio.wait({first_task, second_task}, timeout=5)
    assert not pending
    await asyncio.gather(*done)

    assert started == ["worker-1", "worker-2"]


@pytest.mark.asyncio
async def test_unbound_check_waits_for_writer_and_reads_live_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, text=True)
    (repo / "candidate.txt").write_text("before-writer", encoding="utf-8")
    snapshot(repo, "initial")
    executor = RecordingExecutor()
    writer = replace(
        _context(node_id="writer-1", worktree_path=str(repo)),
        execution_id="exec-writer",
    )
    check = replace(
        _context(
            node_id="check-1",
            node_kind="check",
            worktree_path=str(repo),
            node_payload={
                "command_definition": {
                    "id": "live-check",
                    "argv": ["sh", "-c", "cat candidate.txt"],
                    "timeout_seconds": 5,
                }
            },
        ),
        execution_id="exec-check",
    )
    writer_started = asyncio.Event()
    release_writer = asyncio.Event()
    writer_task = asyncio.create_task(
        executor._run_agent_serialized(writer, WritingBlockingAgent(writer_started, release_writer))
    )
    await asyncio.wait_for(writer_started.wait(), timeout=5)
    check_task = asyncio.create_task(executor._run_check_serialized(check))
    await asyncio.sleep(0)
    assert executor.submitted_checks == []
    release_writer.set()
    await asyncio.wait_for(asyncio.gather(writer_task, check_task), timeout=10)

    assert len(executor.submitted_checks) == 1
    value = cast(dict[str, Any], executor.submitted_checks[0][1]["value"])
    assert value["stdout_tail"] == "writer-value"
    assert value["execution_snapshot_id"] is None


@pytest.mark.asyncio
async def test_executor_logs_usage_observer_failure_without_marking_agent_dead(
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = _context()
    executor = RecordingExecutor()
    executor._on_agent_usage = RaisingUsageObserver()

    await executor._run_agent(context, OutputAgent(["line"]))

    assert executor.failures == []
    assert "graph usage observer failed" in caplog.text


@pytest.mark.asyncio
async def test_executor_marks_agent_died_when_runner_exits_without_submit() -> None:
    context = _context()
    executor = RecordingExecutor()
    agent = NoSubmitAgent(["done but not submitted"])

    await executor._run_agent(context, agent)

    assert executor.started == [context]
    assert executor.submitted == []
    assert executor.failures == ["agent exited without submit"]


def test_runtime_death_max_attempts_bounds_gap_planners_without_node_limit() -> None:
    assert (
        _runtime_death_max_attempts(_context(node_kind="planner", node_role="gap_planner"))
        == DEFAULT_GAP_PLANNER_RUNTIME_DEATH_MAX_ATTEMPTS
    )
    assert _runtime_death_max_attempts(_context(node_payload={"max_attempts": 7})) == 7
    assert _runtime_death_max_attempts(_context(node_payload={"max_attempts": True})) == 3
    assert _runtime_death_max_attempts(_context(node_kind="worker", node_role="builder")) == 3


@pytest.mark.parametrize("kind", ["oversight", "appeal", "review", "summarizer"])
@pytest.mark.parametrize("declared", [None, 0])
def test_runtime_death_max_attempts_defaults_agent_contract_kinds(
    kind: str,
    declared: int | None,
) -> None:
    payload = {} if declared is None else {"max_attempts": declared}
    assert _runtime_death_max_attempts(_context(node_kind=kind, node_payload=payload)) == 3


@pytest.mark.asyncio
async def test_planner_graph_patch_callback_allows_submit() -> None:
    context = _context(node_id="planner-1", node_kind="planner", node_role="planner")
    executor = RecordingExecutor()
    agent = PatchThenSubmitAgent([])

    await executor._run_agent(context, agent)

    assert executor.graph_patches == [
        (
            context,
            {
                "patch_id": "patch-1",
                "base_graph_position": 3,
                "ops": [{"op": "create_node", "node": {"node_id": "worker-2"}}],
            },
        )
    ]
    assert executor.submitted == [context]
    assert executor.failures == []


@pytest.mark.asyncio
async def test_nonfinal_reliable_plan_horizon_requires_successor_before_submit() -> None:
    context = _context(
        node_id="planner-h1",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "semantic_stage": "successor_planning",
            "reliable_plan_skeleton_id": "reliable-plan",
            "reliable_plan_remaining_horizons": 2,
        },
    )
    executor = RecordingExecutor()

    await executor._run_agent(context, PatchThenSubmitAgent([]))

    assert executor.submitted == []
    assert len(executor.failures) == 1
    assert "submission_format_rejected" in executor.failures[0]
    assert (
        "nonfinal reliable-plan horizon must create an accepted successor planner"
        in (executor.failures[0])
    )


@pytest.mark.asyncio
async def test_nonfinal_reliable_plan_horizon_accepts_successor_before_submit() -> None:
    context = _context(
        node_id="planner-h1",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "semantic_stage": "successor_planning",
            "reliable_plan_skeleton_id": "reliable-plan",
            "reliable_plan_remaining_horizons": 2,
        },
    )
    executor = RecordingExecutor()

    await executor._run_agent(context, SuccessorPatchThenSubmitAgent([]))

    assert executor.submitted == [context]
    assert executor.failures == []


@pytest.mark.asyncio
async def test_final_reliable_plan_horizon_requires_finalization_before_submit() -> None:
    context = _context(
        node_id="planner-h2",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "semantic_stage": "successor_planning",
            "reliable_plan_skeleton_id": "reliable-plan",
            "reliable_plan_remaining_horizons": 1,
        },
    )
    executor = RecordingExecutor()

    await executor._run_agent(context, PatchThenSubmitAgent([]))

    assert executor.submitted == []
    assert len(executor.failures) == 1
    assert "submission_format_rejected" in executor.failures[0]
    assert "final reliable-plan horizon must atomically create the batch" in executor.failures[0]


@pytest.mark.asyncio
async def test_final_reliable_plan_horizon_accepts_finalization_before_submit() -> None:
    context = _context(
        node_id="planner-h2",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "semantic_stage": "successor_planning",
            "reliable_plan_skeleton_id": "reliable-plan",
            "reliable_plan_remaining_horizons": 1,
        },
    )
    executor = RecordingExecutor()

    await executor._run_agent(context, FinalizationPatchThenSubmitAgent([]))

    assert executor.submitted == [context]
    assert executor.failures == []


@pytest.mark.asyncio
async def test_planner_rejected_graph_patch_does_not_allow_submit() -> None:
    context = _context(node_id="planner-1", node_kind="planner", node_role="planner")
    executor = RecordingExecutor(graph_patch_feedback="graph patch patch-1 rejected: invalid")
    agent = PatchThenSubmitAgent([])

    await executor._run_agent(context, agent)

    assert executor.graph_patches == [
        (
            context,
            {
                "patch_id": "patch-1",
                "base_graph_position": 3,
                "ops": [{"op": "create_node", "node": {"node_id": "worker-2"}}],
            },
        )
    ]
    assert executor.submitted == []
    assert len(executor.failures) == 1
    assert "submission_format_rejected" in executor.failures[0]
    assert "planner nodes must have an accepted submit_graph_patch" in executor.failures[0]


@pytest.mark.asyncio
async def test_gap_planner_graph_patch_callback_allows_submit() -> None:
    context = _context(node_id="gap-planner-1", node_kind="planner", node_role="gap_planner")
    executor = RecordingExecutor()
    agent = PatchThenSubmitAgent([])

    await executor._run_agent(context, agent)

    assert executor.graph_patches == [
        (
            context,
            {
                "patch_id": "patch-1",
                "base_graph_position": 3,
                "ops": [{"op": "create_node", "node": {"node_id": "worker-2"}}],
            },
        )
    ]
    assert executor.submitted == [context]
    assert executor.failures == []
    assert context.node_payload["_accepted_graph_patch_had_ops"] is True
    assert context.node_payload["_accepted_gap_planner_patch_had_ops"] is True


@pytest.mark.asyncio
async def test_gap_planner_no_op_graph_patch_callback_allows_submit() -> None:
    context = _context(node_id="gap-planner-1", node_kind="planner", node_role="gap_planner")
    executor = RecordingExecutor()
    agent = NoOpPatchThenSubmitAgent([])

    await executor._run_agent(context, agent)

    assert executor.graph_patches == [
        (
            context,
            {
                "patch_id": "patch-1",
                "base_graph_position": 3,
                "ops": [],
            },
        )
    ]
    assert executor.submitted == [context]
    assert executor.failures == []
    assert context.node_payload["_accepted_gap_planner_patch_had_ops"] is False
    assert "_accepted_graph_patch_had_ops" not in context.node_payload


@pytest.mark.asyncio
async def test_graph_patch_callback_rejects_unauthorized_node_contracts() -> None:
    executor = _real_dispatch_executor()

    for context in (
        _context(node_id="worker-1", node_kind="worker", node_role="builder"),
        _context(node_id="fan-out-reader-1", node_kind="planner", node_role="fan_out_reader"),
    ):
        with pytest.raises(ValueError, match=f"node {context.node_id} is not authorized"):
            await executor._submit_graph_patch_callback(
                context,
                {
                    "patch_id": "patch-unauthorized",
                    "base_graph_position": 1,
                    "ops": [],
                },
            )


def test_raw_patch_tool_feedback_includes_all_locations_beyond_durable_cap() -> None:
    diagnostics = _full_raw_patch_validation_diagnostics(
        {
            "patch_id": "patch-many-errors",
            "base_graph_position": -1,
            "ops": [
                {"op": "create_node", f"unexpected_{index}": "not-persisted"} for index in range(40)
            ],
        },
        "planner-1",
    )

    assert diagnostics is not None
    assert diagnostics["error_count"] == 40
    assert diagnostics["omitted_error_count"] == 0
    assert diagnostics["errors"][0]["path"] == "ops[0].unexpected_0"
    assert diagnostics["errors"][-1]["path"] == "ops[9].unexpected_9"
    assert all(item["message"] == "Extra field is not allowed" for item in diagnostics["errors"])


def test_macro_patch_preflight_defaults_omitted_ops_but_rejects_explicit_null() -> None:
    macro_payload = {
        "patch_id": "macro-only",
        "base_graph_position": 3,
        "macro_invocations": [{"macro": "create_join", "args": {"join_id": "join-1"}}],
    }

    assert _full_raw_patch_validation_diagnostics(macro_payload, "planner-1") is None
    diagnostics = _full_raw_patch_validation_diagnostics(
        {**macro_payload, "ops": None},
        "planner-1",
    )

    assert diagnostics is not None
    assert diagnostics["errors"] == [
        {
            "path": "ops",
            "code": "list_type",
            "message": "Input must be a list",
        }
    ]


@pytest.mark.parametrize(
    "payload, expected_path",
    [
        (
            {
                "patch_id": "patch-extra-flat",
                "base_graph_position": -1,
                "ops": [],
                "unexpected_outer": "not-persisted",
            },
            "unexpected_outer",
        ),
        (
            {
                "patch_id": "patch-extra-nested",
                "base_graph_position": -1,
                "ops": [],
                "unexpected_nested": "not-persisted",
            },
            "unexpected_nested",
        ),
    ],
)
def test_raw_patch_feedback_preflight_locates_unknown_envelope_fields(
    payload: dict[str, Any],
    expected_path: str,
) -> None:
    diagnostics = _full_raw_patch_validation_diagnostics(payload, "planner-1")

    assert diagnostics is not None
    assert diagnostics["errors"] == [
        {
            "path": expected_path,
            "code": "extra_forbidden",
            "message": "Extra field is not allowed",
        }
    ]


def test_nested_patch_feedback_preserves_native_wrapper_paths_without_duplicates() -> None:
    diagnostics = _full_raw_patch_validation_diagnostics(
        normalize_patch_payload(
            {
                "patch": {
                    "patch_id": "",
                    "base_graph_position": "bad",
                    "ops": [{"op": "create_node", "unexpected": "not-persisted"}],
                    "unexpected_nested": "not-persisted",
                },
                "unexpected_wrapper": "not-persisted",
            }
        ),
        "planner-1",
    )

    assert diagnostics is not None
    paths = [item["path"] for item in diagnostics["errors"]]
    assert "patch.patch_id" in paths
    assert "patch.base_graph_position" in paths
    assert "patch.ops[0].unexpected" in paths
    assert "patch.unexpected_nested" in paths
    assert "unexpected_wrapper" in paths
    assert len(paths) == len(set(paths))


def test_non_object_nested_patch_has_one_precise_wrapper_error() -> None:
    diagnostics = _full_raw_patch_validation_diagnostics(
        normalize_patch_payload({"patch": "not-an-object"}),
        "planner-1",
    )

    assert diagnostics == {
        "error_count": 1,
        "errors": [
            {
                "path": "patch",
                "code": "model_type",
                "message": "Input must be an object",
            }
        ],
        "omitted_error_count": 0,
    }


def test_nested_patch_wrapper_paths_use_safe_validation_renderer() -> None:
    long_key = "x" * 100
    diagnostics = _full_raw_patch_validation_diagnostics(
        normalize_patch_payload(
            {
                "patch": {"patch_id": "patch-1", "base_graph_position": -1, "ops": []},
                "api_key": "not-persisted",
                "line\nbreak": "not-persisted",
                long_key: "not-persisted",
            }
        ),
        "planner-1",
    )

    assert diagnostics is not None
    paths = {item["path"] for item in diagnostics["errors"]}
    assert "api_key" not in paths
    assert "<redacted>" in paths
    assert "line\\nbreak" in paths
    assert f"{'x' * 80}…" in paths


def test_nested_patch_missing_envelope_fields_has_one_diagnostic_per_path() -> None:
    diagnostics = _full_raw_patch_validation_diagnostics(
        normalize_patch_payload({"patch": {"ops": []}}),
        "planner-1",
    )

    assert diagnostics is not None
    assert diagnostics["errors"] == [
        {
            "path": "patch.base_graph_position",
            "code": "missing",
            "message": "Field required",
        },
        {
            "path": "patch.patch_id",
            "code": "missing",
            "message": "Field required",
        },
    ]


def test_raw_patch_feedback_aggregates_outer_and_operation_errors() -> None:
    diagnostics = _full_raw_patch_validation_diagnostics(
        {
            "patch_id": "patch-combined-errors",
            "base_graph_position": -1,
            "ops": [
                {"op": "create_node", f"unexpected_{index}": "not-persisted"} for index in range(40)
            ],
            "unexpected_outer": "not-persisted",
        },
        "planner-1",
    )

    assert diagnostics is not None
    assert diagnostics["error_count"] == 41
    assert diagnostics["omitted_error_count"] == 0
    assert {item["path"] for item in diagnostics["errors"]} == {
        "unexpected_outer",
        *(f"ops[{index}].unexpected_{index}" for index in range(40)),
    }


def test_raw_patch_feedback_aggregates_envelope_and_operation_errors() -> None:
    diagnostics = _full_raw_patch_validation_diagnostics(
        {
            "patch_id": "",
            "base_graph_position": "bad-position",
            "ops": [
                {"op": "create_node", f"unexpected_{index}": "not-persisted"} for index in range(40)
            ],
            "unexpected_outer": "not-persisted",
        },
        "planner-1",
    )

    assert diagnostics is not None
    paths = {item["path"] for item in diagnostics["errors"]}
    assert {
        "patch_id",
        "base_graph_position",
        "unexpected_outer",
        *(f"ops[{index}].unexpected_{index}" for index in range(40)),
    } <= paths
    assert diagnostics["error_count"] == len(paths)
    assert diagnostics["omitted_error_count"] == 0


@pytest.mark.asyncio
async def test_graph_patch_callback_returns_all_safe_diagnostics_beyond_durable_cap() -> None:
    class _FeedbackExecutor(GraphDispatchExecutor):
        async def _current_position(self, run_id: str) -> int:
            assert run_id == "run-1"
            return -1

        async def _handle_command_retry_stale(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                events=[
                    _event(
                        "command_rejected",
                        {
                            "command_type": "submit_patch",
                            "reason": "malformed patch [malformed_patch]",
                            "patch_id": "patch-many-errors",
                        },
                    )
                ]
            )

    executor = _real_dispatch_executor(_FeedbackExecutor)
    feedback = await executor._submit_graph_patch_callback(
        _context(node_id="planner-1", node_kind="planner", node_role="planner"),
        {
            "patch_id": "patch-many-errors",
            "base_graph_position": -1,
            "ops": [
                {"op": "create_node", f"unexpected_{index}": "not-persisted"} for index in range(40)
            ],
        },
    )

    diagnostics = json.loads(feedback.split("validation_diagnostics=", maxsplit=1)[1])
    assert diagnostics["error_count"] == 40
    assert diagnostics["omitted_error_count"] == 0
    assert {item["path"] for item in diagnostics["errors"]} == {
        f"ops[{index}].unexpected_{index}" for index in range(40)
    }


@pytest.mark.asyncio
async def test_graph_patch_callback_surfaces_same_durable_typed_edge_diagnostics() -> None:
    durable = {
        "patch_id": "patch-mixed-port-failure",
        "invariant": "edge_concrete_declared_port",
        "source_node_id": "requirement-1",
        "source_port": "requirement_record",
        "target_node_id": "discovery-1",
        "target_port": "requirement_1",
        "requested_schemas": ["Requirement"],
        "declared_schemas": ["Requirement"],
        "accepted_schemas": [],
        "missing_schemas": [],
        "incompatible_schemas": ["Requirement"],
    }

    class _FeedbackExecutor(GraphDispatchExecutor):
        async def _current_position(self, run_id: str) -> int:
            assert run_id == "run-1"
            return 1

        async def _handle_command_retry_stale(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                events=[
                    _event(
                        "graph_patch_rejected",
                        {
                            "reason": "nonexistent concrete source port",
                            "patch_id": "patch-mixed-port-failure",
                            "diagnostics": durable,
                        },
                    )
                ]
            )

    executor = _real_dispatch_executor(_FeedbackExecutor)
    feedback = await executor._submit_graph_patch_callback(
        _context(node_id="planner-1", node_kind="planner", node_role="planner"),
        {
            "patch_id": "patch-mixed-port-failure",
            "base_graph_position": 1,
            "ops": [],
        },
    )

    assert json.loads(feedback.split("validation_diagnostics=", maxsplit=1)[1]) == durable


def test_gap_planner_submit_emits_classified_gap_after_accepted_nonempty_patch() -> None:
    context = _context(node_id="gap-planner-1", node_kind="planner", node_role="gap_planner")
    context.node_payload["_accepted_gap_planner_patch_had_ops"] = True

    records = _output_records_for_submit(context, [])

    assert records == [
        {
            "record_id": "gap-plan-exec-1",
            "record_kind": "output",
            "record_type": "gap_plan",
            "producer_node_id": "gap-planner-1",
            "port": "gap_plan",
            "schema": "GapClassification",
            "value": {
                "milestone_kind": "gap_analysis",
                "classification": "corrective_work_required",
                "source": "accepted_gap_planner_patch",
                "task_region_id": "gap-planner-1",
                "attempt_number": 0,
            },
        },
        {
            "record_id": "gap-classification-exec-1",
            "record_kind": "output",
            "record_type": "gap_classification",
            "producer_node_id": "gap-planner-1",
            "port": "gap_classification",
            "schema": "GapClassification",
            "value": {
                "milestone_kind": "gap_analysis",
                "classification": "corrective_work_required",
                "source": "accepted_gap_planner_patch",
                "task_region_id": "gap-planner-1",
                "attempt_number": 0,
            },
        },
        {
            "record_id": "classified-gap-exec-1",
            "record_kind": "output",
            "record_type": "classified_gap",
            "producer_node_id": "gap-planner-1",
            "port": "classified_gap",
            "schema": "GapClassification",
            "value": {
                "milestone_kind": "gap_analysis",
                "classification": "corrective_work_required",
                "source": "accepted_gap_planner_patch",
                "task_region_id": "gap-planner-1",
                "attempt_number": 0,
            },
        },
    ]


def test_gap_planner_submit_emits_no_gap_after_accepted_no_op_patch() -> None:
    context = _context(node_id="gap-planner-1", node_kind="planner", node_role="gap_planner")
    context.node_payload["_accepted_gap_planner_patch_had_ops"] = False

    records = _output_records_for_submit(context, [])

    assert [record["record_type"] for record in records] == [
        "gap_plan",
        "gap_classification",
        "classified_gap",
    ]
    assert {record["value"]["classification"] for record in records} == {"no_gap"}
    assert {record["value"]["source"] for record in records} == {"accepted_gap_planner_no_op_patch"}


def test_check_submit_does_not_fabricate_pass_record() -> None:
    context = _context(
        node_id="check-1",
        node_kind="check",
        node_payload={"command_definition": {"id": "unit-check", "cmd": "true"}},
    )

    assert _output_records_for_submit(context, []) == []


def test_real_oversight_submit_emits_its_declared_recovery_plan_contract() -> None:
    context = _context(
        node_id="oversight-1",
        node_kind="oversight",
        node_role="oversight",
        node_payload={
            "task_region_id": "appeal-region",
            "attempt_number": 2,
            "max_attempts": 3,
            "outputs": [
                {
                    "port": "recovery_plan",
                    "direction": "output",
                    "schema": "RecoveryPlan",
                    "required": True,
                }
            ],
        },
    )

    records = _output_records_for_submit(context, [])

    assert len(records) == 1
    assert records[0]["record_type"] == "recovery_plan"
    assert records[0]["port"] == "recovery_plan"
    assert records[0]["schema"] == "RecoveryPlan"
    assert records[0]["value"]["attempt_number"] == 2
    assert records[0]["value"]["max_attempts"] == 3


def test_real_appeal_command_dispatch_output_passes_executable_contract_preflight() -> None:
    clock = FakeClock()
    events = apply_command(
        initial_projection(),
        [],
        "raise_appeal",
        {"node_id": "verifier-1", "appeal_type": "invalid_test"},
        GraphCommandContext(run_id="run-1", current_graph_position=0),
        clock,
        SequentialIdGenerator(),
    )
    oversight = next(event.payload for event in events if event.event_type == "node_created")
    context = _context(
        node_id=str(oversight["node_id"]),
        node_kind="oversight",
        node_role="oversight",
        node_payload=oversight,
    )

    records = _output_records_for_submit(context, [])

    assert _declared_output_contract_error(context, records) is None
    assert records[0]["port"] == "recovery_plan"
    assert records[0]["schema"] == "RecoveryPlan"


def test_output_contract_preflight_rejects_impossible_appeal_callback() -> None:
    context = _context(
        node_id="oversight-1",
        node_kind="oversight",
        node_role="oversight",
        node_payload={
            "outputs": [
                {
                    "port": "recovery_plan",
                    "direction": "output",
                    "schema": "RecoveryPlan",
                    "required": True,
                }
            ]
        },
    )

    error = _declared_output_contract_error(
        context,
        [{"port": "candidate", "schema": "ImplementationCandidate"}],
    )

    assert error is not None
    assert "unknown port candidate" in error
    assert "recovery_plan" in error


def test_output_contract_preflight_defers_ordinary_worker_completion_protocol() -> None:
    context = _context(
        node_id="worker-1",
        node_kind="worker",
        node_role="builder",
        node_payload={
            "outputs": [
                {
                    "port": "candidate",
                    "direction": "output",
                    "schema": "ImplementationCandidate",
                    "required": True,
                },
                {
                    "port": "completion",
                    "direction": "output",
                    "schema": "NodeCompletion",
                    "required": True,
                },
            ]
        },
    )

    assert (
        _declared_output_contract_error(
            context,
            [{"port": "candidate", "schema": "ImplementationCandidate"}],
        )
        is None
    )


def test_worker_submit_emits_declared_artifact_references() -> None:
    context = _context(
        node_id="worker-1",
        node_kind="worker",
        node_payload={
            "candidate_id": "candidate-1",
            "artifacts": [
                {
                    "path": "docs/dynamic-graph/output-proof.txt",
                    "description": "Output proof artifact",
                }
            ],
        },
    )

    records = _output_records_for_submit(context, [])

    assert records[0]["record_id"] == "candidate-1"
    assert records[1] == {
        "record_id": "artifact-reference-exec-1-0",
        "record_kind": "graph_record",
        "record_type": "artifact_reference",
        "producer_node_id": "worker-1",
        "port": "artifact_reference",
        "schema": "ArtifactReference",
        "value": {
            "artifact_id": "docs/dynamic-graph/output-proof.txt",
            "artifact_type": "run_output",
            "uri": "docs/dynamic-graph/output-proof.txt",
            "summary": "Output proof artifact",
            "source_record_ids": ["candidate-1"],
        },
    }


def test_execution_context_uses_contract_tools_when_node_tools_are_absent() -> None:
    context = _context(node_id="planner-1", node_kind="planner", node_role="planner")
    executor = RecordingExecutor()

    execution_context = executor._execution_context(context)

    assert execution_context.available_tools is not None
    assert "submit_graph_patch" in execution_context.available_tools
    assert "create_work_region" in execution_context.available_tools


def test_execution_context_does_not_grant_graph_tools_to_fan_out_planner_role() -> None:
    context = _context(node_id="fan-out-reader-1", node_kind="planner", node_role="fan_out_reader")
    executor = RecordingExecutor()

    execution_context = executor._execution_context(context)

    assert execution_context.available_tools is None


def test_execution_context_filters_clarification_without_runtime_task_mapping() -> None:
    context = _context(
        node_id="fan-out-reader-1",
        node_kind="planner",
        node_role="fan_out_reader",
        node_payload={
            "available_tools": ["request_clarification"],
            "authority": {
                "allowed_actions": ["submit_records", "request_clarification"],
                "resource_claims": [],
            },
        },
    )

    async def clarify(_question: str) -> str:
        return "pending"

    without_mapping = RecordingExecutor()._execution_context(
        context, clarification_callback=clarify
    )
    with_mapping = RecordingExecutor()._execution_context(
        replace(context, runtime_task_id="runtime-task-1"),
        clarification_callback=clarify,
    )

    assert without_mapping.available_tools is None
    assert without_mapping.clarification_callback is None
    assert with_mapping.available_tools == ["request_clarification"]
    assert with_mapping.clarification_callback is clarify


def test_execution_context_verifier_has_explicit_empty_graph_tool_allowlist() -> None:
    context = _context(node_id="verifier-1", node_kind="verifier", node_role="verifier")
    executor = RecordingExecutor()

    execution_context = executor._execution_context(context)

    assert execution_context.available_tools == []


def test_execution_context_preserves_explicit_node_tools() -> None:
    context = _context(
        node_id="planner-1",
        node_kind="planner",
        node_role="planner",
        node_payload={"available_tools": ["read_file"]},
    )
    executor = RecordingExecutor()

    execution_context = executor._execution_context(context)

    assert execution_context.available_tools == ["read_file"]


def _semantic_discovery_context() -> GraphDispatchContext:
    declaration = _event(
        "output_record_accepted",
        {
            "record_id": "semantic-schema-plan-v1",
            "record_kind": "graph_record",
            "record_type": "semantic_schema_declaration",
            "producer_node_id": "routine-snapshot",
            "port": "semantic_schema_declaration",
            "schema": "SemanticSchemaDeclaration",
            "schema_version": 1,
            "value": {
                "schema_id": "plan",
                "version": 1,
                "semantic_role": "implementation_plan",
                "json_schema": {
                    "type": "object",
                    "required": ["batches"],
                    "properties": {
                        "batches": {"type": "array", "minItems": 1},
                    },
                    "additionalProperties": False,
                },
                "authority": "routine_snapshot",
            },
        },
        1,
    )
    return _context(
        node_id="discovery-1",
        node_kind="worker",
        node_role="discovery",
        graph_events=[declaration],
        node_payload={
            "task_region_id": "discovery",
            "semantic_schema_id": "plan",
            "semantic_schema_version": 1,
            "outputs": [
                {
                    "port": "semantic_artifact",
                    "schema": "SemanticArtifact",
                    "required": True,
                }
            ],
        },
    )


def _mixed_semantic_revision_context() -> GraphDispatchContext:
    context = _semantic_discovery_context()
    return replace(
        context,
        node_id="worker-reliable-plan-semantic-revision",
        node_role="fixer",
        node_payload={
            **context.node_payload,
            "node_id": "worker-reliable-plan-semantic-revision",
            "role": "fixer",
            "candidate_id": "semantic-artifact-revision-40a6d711-semantic_artifact",
            "task_region_id": "corrective_work_region",
            "outputs": [
                {
                    "port": "candidate",
                    "schema": "ImplementationCandidate",
                    "required": True,
                },
                {
                    "port": "semantic_artifact",
                    "schema": "SemanticArtifact",
                    "required": True,
                },
            ],
        },
    )


def test_discovery_submission_contract_shapes_prompt_and_codex_tool() -> None:
    context = _semantic_discovery_context()
    execution_context = RecordingExecutor()._execution_context(context)

    assert execution_context.submission_contract is not None
    output = execution_context.submission_contract.outputs[0]
    assert output.port == "semantic_artifact"
    assert output.schema_name == "SemanticArtifact"
    assert output.semantic_schema_id == "plan"
    assert output.semantic_schema_version == 1
    assert output.content_json_schema == {
        "type": "object",
        "required": ["batches"],
        "properties": {"batches": {"type": "array", "minItems": 1}},
        "additionalProperties": False,
    }
    assert '"semantic_schema_id": "plan"' in execution_context.prompt
    assert '"content_json_schema"' in execution_context.prompt

    codex_prompt = build_codex_server_prompt(execution_context)
    assert "**submit**(outputs=...)" in codex_prompt
    assert "do not call submit() without outputs" in codex_prompt
    assert '"required":["semantic_artifact"]' in codex_prompt

    submit = next(
        spec
        for spec in build_dynamic_tool_specs(context=execution_context)
        if spec["name"] == "submit"
    )
    assert submit["inputSchema"]["required"] == ["outputs"]
    assert submit["inputSchema"]["properties"]["outputs"]["required"] == ["semantic_artifact"]
    assert (
        submit["inputSchema"]["properties"]["outputs"]["properties"]["semantic_artifact"]
        == output.content_json_schema
    )


def test_semantic_submit_wraps_only_authored_content_and_validates_precisely() -> None:
    context = _semantic_discovery_context()

    with pytest.raises(
        ValueError,
        match=r"node discovery-1 submit missing required output port semantic_artifact.*plan@1",
    ):
        _semantic_output_records_from_submit_args(context, {"outputs": {}})
    with pytest.raises(
        ValueError,
        match=r"output port semantic_artifact expected schema=SemanticArtifact, "
        r"semantic identity=plan@1; content validation failed",
    ):
        _semantic_output_records_from_submit_args(context, {"outputs": {"semantic_artifact": {}}})
    with pytest.raises(
        ValueError,
        match=r"output port semantic_artifact expected schema=SemanticArtifact, "
        r"semantic identity=plan@1; trusted identity fields are not authorable: "
        r"\['producer_node_id'\]",
    ):
        _semantic_output_records_from_submit_args(
            context,
            {
                "outputs": {
                    "semantic_artifact": {
                        "batches": [{"batch_id": "batch-1"}],
                        "producer_node_id": "spoofed-node",
                    }
                }
            },
        )

    records = _semantic_output_records_from_submit_args(
        context,
        {"outputs": {"semantic_artifact": {"batches": [{"batch_id": "batch-1"}]}}},
    )

    assert len(records) == 1
    record = records[0]
    assert record["producer_node_id"] == "discovery-1"
    assert record["port"] == "semantic_artifact"
    assert record["schema"] == "SemanticArtifact"
    assert cast(dict[str, Any], record["value"])["schema_id"] == "plan"
    assert cast(dict[str, Any], record["value"])["content"] == {
        "batches": [{"batch_id": "batch-1"}]
    }


def test_mixed_semantic_submit_composes_trusted_candidate_and_authored_artifact() -> None:
    context = _mixed_semantic_revision_context()
    execution_context = RecordingExecutor()._execution_context(context)
    assert execution_context.submission_contract is not None

    submit = next(
        spec
        for spec in build_dynamic_tool_specs(context=execution_context)
        if spec["name"] == "submit"
    )
    outputs_schema = submit["inputSchema"]["properties"]["outputs"]
    assert outputs_schema["required"] == ["semantic_artifact"]
    assert set(outputs_schema["properties"]) == {"semantic_artifact"}

    with pytest.raises(ValueError, match=r"unknown output ports=\['candidate'\]"):
        _semantic_output_records_from_submit_args(
            context,
            {
                "outputs": {
                    "candidate": {"candidate_id": "agent-forged"},
                    "semantic_artifact": {"batches": [{"batch_id": "batch-1"}]},
                }
            },
        )

    records = _semantic_output_records_from_submit_args(
        context,
        {"outputs": {"semantic_artifact": {"batches": [{"batch_id": "batch-1"}]}}},
    )

    assert [record["port"] for record in records] == ["candidate", "semantic_artifact"]
    candidate, artifact = records
    assert candidate["record_id"] == "semantic-artifact-revision-40a6d711-semantic_artifact"
    assert candidate["producer_node_id"] == context.node_id
    assert candidate["candidate_id"] == "semantic-artifact-revision-40a6d711-semantic_artifact"
    assert artifact["record_id"] == "semantic-artifact-exec-1-semantic_artifact"
    assert artifact["producer_node_id"] == context.node_id
    assert _declared_output_contract_error(context, records) is None


def test_semantic_submit_rejects_controller_agent_port_ownership_collision() -> None:
    context = _mixed_semantic_revision_context()
    context = replace(
        context,
        node_payload={
            **context.node_payload,
            "outputs": [
                {
                    "port": "candidate",
                    "schema": "SemanticArtifact",
                    "required": True,
                }
            ],
        },
    )

    with pytest.raises(ValueError, match="output port candidate has an ownership collision"):
        _semantic_output_records_from_submit_args(
            context,
            {"outputs": {"candidate": {"batches": [{"batch_id": "batch-1"}]}}},
        )


def test_mixed_semantic_submit_preserves_multiple_controller_records_on_one_port() -> None:
    context = _mixed_semantic_revision_context()
    context = replace(
        context,
        node_payload={
            **context.node_payload,
            "artifacts": [
                {"id": "plan", "path": "docs/plan.md"},
                {"id": "evidence", "path": "docs/evidence.json"},
            ],
            "outputs": [
                *cast(list[dict[str, Any]], context.node_payload["outputs"]),
                {
                    "port": "artifact_reference",
                    "schema": "ArtifactReference",
                    "required": True,
                },
            ],
        },
    )

    records = _semantic_output_records_from_submit_args(
        context,
        {"outputs": {"semantic_artifact": {"batches": [{"batch_id": "batch-1"}]}}},
    )

    assert [record["port"] for record in records] == [
        "candidate",
        "artifact_reference",
        "artifact_reference",
        "semantic_artifact",
    ]
    assert len({record["record_id"] for record in records}) == 4
    assert _declared_output_contract_error(context, records) is None


def test_worker_redispatch_prompt_includes_bounded_prior_attempt_failure() -> None:
    failure = _event(
        "agent_died",
        {
            "lease_id": "lease-old",
            "node_id": "discovery-1",
            "generation": 1,
            "execution_id": "exec-old",
            "reason": "submit callback rejected: semantic_artifact content missing batches",
        },
        2,
    )
    context = replace(
        _semantic_discovery_context(),
        graph_events=[*_semantic_discovery_context().graph_events, failure],
    )

    prompt = RecordingExecutor()._execution_context(context).prompt

    assert '"prior_attempt_failure"' in prompt
    assert '"event_type": "agent_died"' in prompt
    assert "semantic_artifact content missing batches" in prompt


@pytest.mark.asyncio
async def test_reliable_plan_dispatch_rejects_missing_registration_before_runner_creation() -> None:
    class DeficientCodexCatalog:
        def preflight(
            self,
            execution_context: ExecutionContext,
            *,
            graph_mcp_available: bool,
        ) -> None:
            del graph_mcp_available
            specs = [
                spec
                for spec in build_dynamic_tool_specs(context=execution_context)
                if spec["name"] != "construct_reliable_plan_region"
            ]
            validate_reliable_plan_tool_specs(specs)

    class RecordingStaticFactory(StaticGraphAgentFactory):
        def __init__(self) -> None:
            super().__init__(
                AgentRunnerType.CODEX_SERVER,
                graph_tool_catalog=DeficientCodexCatalog(),
            )
            self.create_calls = 0

        def create_runner(self, context: GraphDispatchContext) -> Any:
            self.create_calls += 1
            return super().create_runner(context)

    context = _context(
        node_id="planner-1",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "reliable_plan_skeleton_id": "reliable-plan-v1",
            "available_tools": [
                "submit_graph_patch",
                "construct_reliable_plan_region",
            ],
        },
    )
    factory = RecordingStaticFactory()
    executor = RecordingExecutor(agent_factory=factory)
    executor.dispatch_context = context

    await executor.dispatch(cast(Any, SimpleNamespace(kind="agent_dispatch")))

    assert executor.failures == [
        "Agent runner 'reliable_plan' configuration error: planner tool preflight failed; "
        "missing tools: construct_reliable_plan_region"
    ]
    assert factory.create_calls == 0
    assert executor._running == {}


@pytest.mark.asyncio
async def test_reliable_plan_dispatch_rejects_malformed_schema_before_runner_creation() -> None:
    class MalformedCodexCatalog:
        def preflight(
            self,
            execution_context: ExecutionContext,
            *,
            graph_mcp_available: bool,
        ) -> None:
            del graph_mcp_available
            specs = [dict(spec) for spec in build_dynamic_tool_specs(context=execution_context)]
            malformed = next(
                spec for spec in specs if spec["name"] == "construct_reliable_plan_region"
            )
            malformed["inputSchema"] = {"type": "array"}
            validate_reliable_plan_tool_specs(specs)

    class RecordingStaticFactory(StaticGraphAgentFactory):
        def __init__(self) -> None:
            super().__init__(
                AgentRunnerType.CODEX_SERVER,
                graph_tool_catalog=MalformedCodexCatalog(),
            )
            self.create_calls = 0

        def create_runner(self, context: GraphDispatchContext) -> Any:
            self.create_calls += 1
            return super().create_runner(context)

    context = _context(
        node_id="planner-1",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "reliable_plan_skeleton_id": "reliable-plan-v1",
            "available_tools": [
                "submit_graph_patch",
                "construct_reliable_plan_region",
            ],
        },
    )
    factory = RecordingStaticFactory()
    executor = RecordingExecutor(agent_factory=factory)
    executor.dispatch_context = context

    await executor.dispatch(cast(Any, SimpleNamespace(kind="agent_dispatch")))

    assert executor.failures == [
        "Agent runner 'reliable_plan' configuration error: planner tool preflight failed; "
        "invalid tools: construct_reliable_plan_region (inputSchema root type must be object)"
    ]
    assert factory.create_calls == 0
    assert executor._running == {}


@pytest.mark.asyncio
async def test_reliable_plan_unwired_cli_rejected_before_runner_creation() -> None:
    class RecordingStaticFactory(StaticGraphAgentFactory):
        def __init__(self) -> None:
            super().__init__(
                AgentRunnerType.CLI_SUBPROCESS,
                {"command": "other-cli"},
            )
            self.create_calls = 0

        def create_runner(self, context: GraphDispatchContext) -> Any:
            self.create_calls += 1
            return super().create_runner(context)

    context = _context(
        node_id="planner-1",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "reliable_plan_skeleton_id": "reliable-plan-v1",
            "available_tools": [
                "submit_graph_patch",
                "create_discovery_region",
                "create_plan_verification",
                "create_successor_planner",
                "create_effectful_batch",
            ],
        },
    )
    factory = RecordingStaticFactory()
    executor = RecordingExecutor(agent_factory=factory)
    executor.dispatch_context = context

    await executor.dispatch(cast(Any, SimpleNamespace(kind="agent_dispatch")))

    assert len(executor.failures) == 1
    assert "command 'other-cli' cannot attach" in executor.failures[0]
    assert factory.create_calls == 0
    assert executor._running == {}


@pytest.mark.asyncio
async def test_reliable_plan_claude_cli_requires_graph_mcp_registry_before_creation() -> None:
    class RecordingStaticFactory(StaticGraphAgentFactory):
        def __init__(self) -> None:
            super().__init__(AgentRunnerType.CLI_SUBPROCESS, {"command": "claude"})
            self.create_calls = 0

        def create_runner(self, context: GraphDispatchContext) -> Any:
            self.create_calls += 1
            return super().create_runner(context)

    context = _context(
        node_id="planner-1",
        node_kind="planner",
        node_role="planner",
        node_payload={
            "reliable_plan_skeleton_id": "reliable-plan-v1",
            "available_tools": [
                "submit_graph_patch",
                "create_discovery_region",
                "create_plan_verification",
                "create_successor_planner",
                "create_effectful_batch",
            ],
        },
    )
    factory = RecordingStaticFactory()
    executor = RecordingExecutor(agent_factory=factory)
    executor.dispatch_context = context

    await executor.dispatch(cast(Any, SimpleNamespace(kind="agent_dispatch")))

    assert len(executor.failures) == 1
    assert "graph MCP registry is unavailable" in executor.failures[0]
    assert factory.create_calls == 0
    assert executor._running == {}


@pytest.mark.asyncio
async def test_decision_retry_missing_receipt_blocks_before_runner_creation() -> None:
    class RecordingFactory:
        def __init__(self) -> None:
            self.create_calls = 0

        def create_runner(self, context: GraphDispatchContext) -> Any:
            del context
            self.create_calls += 1
            return OutputAgent([])

    worker_contract = {
        "effect_contract": "effectful_write",
        "access_mode": "write",
    }
    prior_events = [
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "running", **worker_contract},
            1,
        ),
        _event(
            "lease_granted",
            {
                "lease_id": "lease-old",
                "node_id": "worker-1",
                "generation": 1,
                "execution_id": "exec-old",
                "base_snapshot_id": "routine-snapshot",
            },
            2,
        ),
        _event(
            "runner_baseline_recorded",
            {
                "execution_id": "exec-old",
                "node_id": "worker-1",
                "lease_id": "lease-old",
                "lease_generation": 1,
                "baseline_snapshot_id": "routine-snapshot",
                "baseline_tree_sha": "a" * 40,
                "entries": [],
                "boundary_hash": boundary_manifest_hash("a" * 40, []),
                "cache_roots": [],
            },
            3,
        ),
        _event(
            "decision_answer_rejected",
            {
                "execution_id": "exec-old",
                "node_id": "worker-1",
                "lease_id": "lease-old",
                "lease_generation": 1,
                "answer_attempt_id": "answer-old",
                "delivery_id": "a" * 64,
                "transport_channel": "test",
                "transport_session_id": "session-old",
                "transport_request_id": "request-old",
                "failure_diagnostic": {
                    "category": "answer_validation",
                    "code": "submission_format_rejected",
                    "message": "The submitted answer is invalid.",
                    "next_action": "correct_answer",
                    "correction_allowed": True,
                },
            },
            4,
        ),
    ]
    context = _context(node_payload=worker_contract, graph_events=prior_events)
    factory = RecordingFactory()
    executor = RecordingExecutor(agent_factory=factory)
    executor.dispatch_context = context

    await executor.dispatch(cast(Any, SimpleNamespace(kind="agent_dispatch")))

    assert executor.failures == ["decision retry requires a protected rejected-answer receipt"]
    assert factory.create_calls == 0
    assert executor._running == {}


def test_access_mode_does_not_affect_legacy_execution_context_work_mode() -> None:
    executor = RecordingExecutor()

    # Test with both fields present
    context_both = _context(node_payload={"work_mode": "oversight", "access_mode": "read_only"})
    execution_context_both = executor._execution_context(context_both)
    assert execution_context_both.work_mode == "oversight"

    # Test with only access_mode present (work_mode fallback)
    context_access_only = _context(node_payload={"access_mode": "write"})
    execution_context_access_only = executor._execution_context(context_access_only)
    assert execution_context_access_only.work_mode == "implementation"


@pytest.mark.graph_qualification
@pytest.mark.asyncio
@pytest.mark.parametrize("escalating", [False, True])
async def test_missing_judgment_stops_revision_before_runner_creation(escalating: bool) -> None:
    class UnexpectedRunnerFactory:
        def create_runner(self, context: GraphDispatchContext) -> Any:
            pytest.fail(f"started {context.node_id} without its required judgment")

    events = _revision_events()
    missing_id = events[-2].payload["value"]["judgment_artifact_record_id"]
    events[-3].payload["record_id"] = "other-judgment"
    if escalating:
        opened = events.pop().payload
        events.append(
            _event(
                "task_revision_exhausted",
                {
                    "unit_id": opened["unit_id"],
                    "revision": 1,
                    "source_record_ids": opened["source_record_ids"],
                },
                len(events) + 1,
            )
        )
        events.append(
            _event(
                "task_revision_escalated",
                {
                    "unit_id": opened["unit_id"],
                    "escalation_node_id": "escalation",
                },
                len(events) + 1,
            )
        )
    executor = RecordingExecutor(agent_factory=UnexpectedRunnerFactory())
    executor.dispatch_context = _context(
        node_id="escalation" if escalating else "worker-core",
        node_kind="oversight" if escalating else "worker",
        node_role="escalation_planner" if escalating else "builder",
        graph_events=events,
        graph_projection=build_projection(events),
        node_payload={"effect_contract": "effectful_write", "access_mode": "write"},
    )
    await executor.dispatch(cast(Any, SimpleNamespace(kind="agent_dispatch")))
    (reason,) = executor.failures
    assert missing_id in reason
    assert not executor.started


@pytest.mark.graph_qualification
@pytest.mark.parametrize("check_status", ["passed", "failed", "timeout"])
def test_revision_prompt_reports_only_the_actual_cause_and_hashes_the_runner_input(
    check_status: str,
) -> None:
    events = _revision_events(check_status=check_status)
    context = replace(
        _context(
            node_id="worker-core", graph_events=events, graph_projection=build_projection(events)
        ),
        agent_system_prompt="Specific role instructions",
    )
    prompt = RecordingExecutor()._execution_context(context).prompt
    revision = json.JSONDecoder().raw_decode(prompt.split("work_contract: ", 1)[1])[0]["revision"]
    (finding,) = revision["findings"]
    if check_status == "passed":
        (failed,) = finding["failing_grades"]
        assert (failed["source_field"], failed["grade"], failed["reason"]) == (
            "acceptance",
            "F",
            "A17 missing contribution.",
        )
        assert "Meets the expected minimum." not in prompt
    else:
        assert finding["failing_grades"] == []
        (check,) = finding["failed_checks"]
        assert (check["record_id"], check["status"], check["command"]) == (
            "check-core-record-1",
            check_status,
            "true",
        )
    summary = _prompt_summary_for_node(context)
    assert summary["runner_prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
    assert summary["revision_feedback"]["judgment_record_ids"] == [finding["judgment_record_id"]]
    assert "A17" not in json.dumps(summary)


def test_worker_prompt_summary_reports_the_work_contract_section() -> None:
    context = _context(node_id="worker-1", node_kind="worker")

    summary = _prompt_summary_for_node(context)

    assert "work_contract" in summary["packet_keys"]
    assert summary["prompt_sections"] == [
        "worker_instruction",
        "work_contract",
        "bound_evidence",
        "worker_authority",
    ]


def test_worker_prompt_summary_does_not_embed_work_contract_values() -> None:
    context = _context(
        node_id="worker-1",
        node_kind="worker",
        node_payload={"objective": "sentinel-objective-value-not-in-summary"},
    )

    summary = _prompt_summary_for_node(context)

    assert "sentinel-objective-value-not-in-summary" not in json.dumps(summary)


def test_verifier_submit_cites_bound_candidate_and_file_state_records() -> None:
    graph_events = [
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
            },
            2,
        ),
    ]
    context = _context(
        node_id="verifier-1",
        node_kind="verifier",
        graph_events=graph_events,
        node_payload={"candidate_id": "candidate-1", "task_region_id": "task-1"},
    )

    records = _output_records_for_submit(context, [("R1", "A", "verified")])

    record = records[0]
    assert record["outcome"] == "passed"
    assert "verdict" not in record
    assert record["value"]["outcome"] == "passed"
    assert record["candidate_record_id"] == "candidate-1"
    assert record["candidate_record_ids"] == ["candidate-1"]
    assert record["file_state_record_ids"] == ["file-state-1"]
    assert record["evaluated_record_ids"] == ["candidate-1", "file-state-1"]
    assert record["provenance"]["evaluated_record_ids"] == ["candidate-1", "file-state-1"]
    assert record["evidence"]["candidate_record_ids"] == ["candidate-1"]


def test_legacy_verifier_without_grades_cannot_pass() -> None:
    context = _context(
        node_id="verifier-1",
        node_kind="verifier",
        node_payload={"candidate_id": "candidate-1", "task_region_id": "task-1"},
    )

    records = _output_records_for_submit(context, [])

    assert records[0]["outcome"] == "failed"
    assert records[0]["value"]["outcome"] == "failed"


def test_graph_dispatch_includes_configured_agent_instructions() -> None:
    context = replace(
        _context(node_id="worker-1", node_kind="worker"),
        agent_system_prompt="Use the configured review discipline.",
    )
    executor = _real_dispatch_executor()

    execution_context = executor._execution_context(context)

    assert execution_context.prompt.startswith("Use the configured review discipline.")
    assert "Do the work." in execution_context.prompt


def test_verifier_submit_uses_bound_candidate_over_node_metadata() -> None:
    graph_events = [
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-bound"],
            },
            1,
        ),
    ]
    context = _context(
        node_id="verifier-1",
        node_kind="verifier",
        graph_events=graph_events,
        node_payload={
            "candidate_id": "candidate-from-planner-metadata",
            "task_region_id": "task-1",
        },
    )

    records = _output_records_for_submit(context, [("R1", "A", "verified")])

    assert records[0]["candidate_id"] == "candidate-bound"
    assert records[0]["candidate_record_id"] == "candidate-bound"


def test_verifier_submit_inherits_file_state_citations_from_candidate_record() -> None:
    graph_events = [
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "task_region_id": "task-1",
                "file_state_record_ids": ["file-state-1"],
                "value": {
                    "summary": "candidate with captured file state",
                    "file_state_record_ids": ["file-state-1"],
                },
            },
            1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            2,
        ),
    ]
    context = _context(
        node_id="verifier-1",
        node_kind="verifier",
        graph_events=graph_events,
        node_payload={"candidate_id": "candidate-1", "task_region_id": "task-1"},
    )

    records = _output_records_for_submit(context, [("R1", "A", "verified")])

    record = records[0]
    assert record["candidate_record_ids"] == ["candidate-1"]
    assert record["file_state_record_ids"] == ["file-state-1"]
    assert record["evaluated_record_ids"] == ["candidate-1", "file-state-1"]
    assert record["evidence"]["file_state_record_ids"] == ["file-state-1"]


@pytest.mark.asyncio
async def test_execute_check_command_records_real_process_success(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "candidate.txt").write_text("accepted\n", encoding="utf-8")
    captured = snapshot(tmp_path, "candidate snapshot")
    graph_events = [
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": captured.id,
                "git": {
                    "ref": captured.ref,
                    "commit_sha": captured.commit_sha,
                    "tree_sha": captured.tree_sha,
                },
                "verdict": "captured",
            },
            1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            2,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
            },
            3,
        ),
    ]
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(tmp_path),
        graph_events=graph_events,
        node_payload={
            "task_region_id": "task-1",
            "candidate_id": "stale-node-metadata-candidate",
            "attempt_number": 2,
            "command_definition": {
                "id": "pass-check",
                "argv": ["sh", "-c", "printf pass-output"],
                "timeout_seconds": 5,
            },
        },
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    assert record["record_type"] == "check_result"
    assert record["record_kind"] == "output"
    assert record["producer_node_id"] == "check-1"
    assert record["port"] == "check_result"
    assert record["candidate_id"] == "candidate-1"
    assert record["task_region_id"] == "task-1"
    assert record["attempt_number"] == 2
    assert record["candidate_record_id"] == "candidate-1"
    assert record["candidate_record_ids"] == ["candidate-1"]
    assert record["file_state_record_ids"] == ["file-state-1"]
    assert record["evaluated_record_ids"] == ["candidate-1", "file-state-1"]
    assert record["provenance"]["evaluated_record_ids"] == ["candidate-1", "file-state-1"]
    value = cast(dict[str, Any], record["value"])
    assert value["status"] == "passed"
    assert value["exit_code"] == 0
    assert value["stdout_tail"] == "pass-output"
    assert value["stderr_tail"] == ""
    assert value["command_id"] == "pass-check"
    assert value["command_text"] == "sh -c printf pass-output"
    assert value["base_snapshot_id"] == "routine-snapshot"
    assert value["worktree_path"] == str(tmp_path)
    assert value["candidate_record_ids"] == ["candidate-1"]
    assert value["file_state_record_ids"] == ["file-state-1"]
    assert value["evaluated_record_ids"] == ["candidate-1", "file-state-1"]
    assert isinstance(value["duration_ms"], int)


@pytest.mark.asyncio
async def test_execute_check_command_runs_against_bound_file_state_snapshot(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    (repo / "candidate.txt").write_text("snapshot-value", encoding="utf-8")
    snap = snapshot(repo, "candidate snapshot")
    (repo / "candidate.txt").write_text("mutated-value", encoding="utf-8")
    graph_events = [
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": snap.id,
                "base_snapshot_id": "routine-snapshot",
                "git": {"ref": snap.ref, "commit_sha": snap.commit_sha, "tree_sha": snap.tree_sha},
                "verdict": "captured",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "task_region_id": "task-1",
                "file_state_record_ids": ["file-state-1"],
                "value": {
                    "summary": "candidate",
                    "file_state_record_ids": ["file-state-1"],
                },
            },
            2,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
            },
            3,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            4,
        ),
    ]
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(repo),
        graph_events=graph_events,
        node_payload={
            "task_region_id": "task-1",
            "candidate_id": "candidate-1",
            "command_definition": {
                "id": "snapshot-check",
                "argv": ["sh", "-c", "cat candidate.txt"],
                "timeout_seconds": 5,
            },
        },
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    value = cast(dict[str, Any], record["value"])
    assert value["stdout_tail"] == "snapshot-value"
    assert value["worktree_path"] == str(repo)
    assert value["source_worktree_path"] == str(repo)
    assert value["execution_snapshot_id"] == snap.id
    assert value["execution_snapshot_ref"] == snap.ref
    assert value["execution_worktree_path"] != str(repo)
    assert not Path(cast(str, value["execution_worktree_path"])).exists()
    assert (repo / "candidate.txt").read_text(encoding="utf-8") == "mutated-value"

    claimed_events = [
        *graph_events,
        _event("node_created", {"node_id": "check-1", "kind": "check", "state": "leased"}, 5),
        _event(
            "lease_granted",
            {
                "node_id": "check-1",
                "lease_id": "lease-1",
                "generation": 1,
                "base_snapshot_id": snap.id,
                "resource_claims": [
                    {
                        "mode": "read",
                        "scope": "repo",
                        "paths": ["candidate.txt"],
                        "snapshot_id": snap.id,
                    }
                ],
            },
            6,
        ),
    ]
    claimed_context = replace(
        context,
        base_snapshot_id=snap.id,
        graph_events=claimed_events,
        graph_projection=_project(claimed_events),
    )
    claimed_record = await _execute_check_command(
        claimed_context, FilesystemArtifactStore(tmp_path / "claimed-artifacts")
    )
    assert cast(dict[str, Any], claimed_record["value"])["stdout_tail"] == "snapshot-value"
    with pytest.raises(CheckCommandBindingError, match="leased snapshot read does not match"):
        await _execute_check_command(
            replace(claimed_context, base_snapshot_id="wrong-snapshot"),
            FilesystemArtifactStore(tmp_path / "mismatched-artifacts"),
        )

    subprocess.run(["git", "add", "candidate.txt"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test User",
            "commit",
            "-m",
            "different candidate",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(["git", "update-ref", snap.ref, "HEAD"], cwd=repo, check=True)
    with pytest.raises(ValueError, match="does not name the accepted commit"):
        await _execute_check_command(
            claimed_context, FilesystemArtifactStore(tmp_path / "tampered-artifacts")
        )


@pytest.mark.asyncio
async def test_acceptance_contributing_check_rejects_live_worktree_without_candidate_snapshot(
    tmp_path: Path,
) -> None:
    live_file = tmp_path / "candidate.txt"
    live_file.write_text("live-only", encoding="utf-8")
    events = [
        _event(
            "node_created",
            {
                "node_id": "worker-a",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-a",
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-a",
                "kind": "check",
                "state": "planned",
                "task_region_id": "region-a",
            },
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-a",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-a",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-a",
                "task_region_id": "region-a",
                "value": {"summary": "accepted candidate"},
            },
            3,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-a",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-a"],
            },
            4,
        ),
    ]
    projection = _project(events)
    context = _context(
        node_id="check-a",
        node_kind="check",
        worktree_path=str(tmp_path),
        graph_events=events,
        graph_projection=projection,
        node_payload={
            "task_region_id": "region-a",
            "command_definition": {
                "id": "live-only-check",
                "argv": ["sh", "-c", 'test "$(cat candidate.txt)" = live-only'],
                "timeout_seconds": 5,
            },
        },
    )

    # Before the boundary fix, this command passes against the live checkout
    # and the resulting check receipt satisfies reducer acceptance.
    with pytest.raises(ValueError, match="exact published file-state snapshot"):
        await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    unbound_result = {
        "record_id": "live-check-result",
        "record_kind": "output",
        "record_type": "check_result",
        "producer_node_id": "check-a",
        "port": "check_result",
        "schema": "CheckResult",
        "candidate_id": "candidate-a",
        "candidate_record_ids": ["candidate-a"],
        "status": "passed",
        "value": {"status": "passed"},
    }
    accepted_projection = _project(
        [
            *events,
            _event("output_record_accepted", unbound_result, 5),
        ]
    )
    unbound_check = check_results_view(accepted_projection)["check-a"]
    assert unbound_check.status == "passed"
    assert unbound_check.candidate_record_ids == ["candidate-a"]


@pytest.mark.asyncio
async def test_execute_check_command_provisions_node_dependencies_for_snapshot(
    tmp_path: Path,
) -> None:
    if shutil.which("npm") is None:
        pytest.skip("npm is required for the real dependency-provisioning test")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    ui_dir = repo / "ui"
    ui_dir.mkdir()
    package = {"name": "candidate-fixture", "version": "1.0.0", "scripts": {"test": "vitest"}}
    lock = {
        "name": "candidate-fixture",
        "version": "1.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": {"": {"name": "candidate-fixture", "version": "1.0.0"}},
    }
    (ui_dir / "package.json").write_text(json.dumps(package), encoding="utf-8")
    (ui_dir / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    candidate_lock_sha256 = hashlib.sha256((ui_dir / "package-lock.json").read_bytes()).hexdigest()
    subprocess.run(["git", "add", "ui/package.json", "ui/package-lock.json"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test User",
            "commit",
            "-m",
            "package",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    snap = snapshot(repo, "candidate snapshot")
    # The candidate snapshot retains the old lockfile. The live source worktree
    # now has a different lock and installed modules from that newer state.
    source_lock = {
        **lock,
        "version": "9.0.0",
        "packages": {"": {"name": "candidate-fixture", "version": "9.0.0"}},
    }
    (ui_dir / "package-lock.json").write_text(json.dumps(source_lock), encoding="utf-8")
    node_bin = ui_dir / "node_modules" / ".bin"
    node_bin.mkdir(parents=True)
    (node_bin / "vitest").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (node_bin / "vitest").chmod(0o755)
    graph_events = [
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": snap.id,
                "base_snapshot_id": "routine-snapshot",
                "git": {"ref": snap.ref, "commit_sha": snap.commit_sha, "tree_sha": snap.tree_sha},
                "verdict": "captured",
            },
            1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
            },
            2,
        ),
    ]
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(repo),
        graph_events=graph_events,
        node_payload={
            "task_region_id": "task-1",
            "candidate_id": "candidate-1",
            "command_definition": {
                "id": "snapshot-node-check",
                "cmd": "test ! -e ui/node_modules/.bin/vitest",
                "timeout_seconds": 5,
            },
        },
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    value = cast(dict[str, Any], record["value"])
    assert value["status"] == "passed"
    provisioning = value["environment_policy"]["dependency_provisioning"]
    assert provisioning[0]["package_dir"] == "ui"
    assert provisioning[0]["strategy"] == "npm_ci"
    assert provisioning[0]["status"] == "provisioned"
    assert f"lockfile_sha256={candidate_lock_sha256}" in provisioning[0]["detail"]


@pytest.mark.asyncio
async def test_snapshot_dependency_setup_failure_preserves_child_success(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    (repo / "package.json").write_text('{"name":"no-lock-fixture"}', encoding="utf-8")
    subprocess.run(["git", "add", "package.json"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test User",
            "commit",
            "-m",
            "package",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    snap = snapshot(repo, "candidate without lockfile")
    result = await execute_check_workspace(
        CheckWorkspaceExecutionRequest(
            source_worktree_path=str(repo),
            invocation="printf node_modules/",
            command_text="printf node_modules/",
            shell=True,
            timeout_seconds=5,
            snapshot_id=snap.id,
            snapshot_ref=snap.ref,
            expected_commit_sha=snap.commit_sha,
        ),
        FilesystemArtifactStore(tmp_path / "artifacts"),
    )

    assert result.status == "passed"
    assert result.classification == "passed"
    assert result.stdout_output == "node_modules/"
    assert len(result.dependency_provisioning) == 1
    assert result.dependency_provisioning[0].status == "failed"
    assert result.dependency_provisioning[0].strategy == "lockfile_unavailable"


@pytest.mark.asyncio
async def test_snapshot_yarn_or_pnpm_check_does_not_require_npm_lockfile(tmp_path: Path) -> None:
    for manager, lock_name in (("yarn", "yarn.lock"), ("pnpm", "pnpm-lock.yaml")):
        repo = tmp_path / manager
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
        (repo / "package.json").write_text('{"name":"package-manager-fixture"}', encoding="utf-8")
        (repo / lock_name).write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        subprocess.run(["git", "add", "package.json", lock_name], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test User",
                "commit",
                "-m",
                "fixture",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        )
        captured = snapshot(repo, "candidate snapshot")

        result = await execute_check_workspace(
            CheckWorkspaceExecutionRequest(
                source_worktree_path=str(repo),
                invocation=f"printf {manager}",
                command_text=f"printf {manager}",
                shell=True,
                timeout_seconds=5,
                snapshot_id=captured.id,
                snapshot_ref=captured.ref,
                expected_commit_sha=captured.commit_sha,
            ),
            FilesystemArtifactStore(tmp_path / f"artifacts-{manager}"),
        )

        assert result.status == "passed"
        assert result.classification == "passed"
        assert result.stdout_output == manager
        assert result.dependency_provisioning == ()


@pytest.mark.asyncio
async def test_snapshot_pnpm_check_uses_candidate_pnpm_lockfile(tmp_path: Path) -> None:
    if shutil.which("pnpm") is None:
        pytest.skip("pnpm is required for the real dependency-provisioning test")
    repo = tmp_path / "pnpm-repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    (repo / "package.json").write_text(
        '{"name":"pnpm-fixture","version":"1.0.0","packageManager":"pnpm@9.0.0"}',
        encoding="utf-8",
    )
    (repo / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n\nsettings:\n  autoInstallPeers: true\n  excludeLinksFromLockfile: false\n\nimporters:\n\n  .: {}\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "package.json", "pnpm-lock.yaml"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test User",
            "commit",
            "-m",
            "fixture",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    captured = snapshot(repo, "candidate snapshot")

    result = await execute_check_workspace(
        CheckWorkspaceExecutionRequest(
            source_worktree_path=str(repo),
            invocation="pnpm --version",
            command_text="pnpm --version",
            shell=True,
            timeout_seconds=30,
            snapshot_id=captured.id,
            snapshot_ref=captured.ref,
            expected_commit_sha=captured.commit_sha,
        ),
        FilesystemArtifactStore(tmp_path / "artifacts"),
    )

    assert result.status == "passed"
    assert result.classification == "passed"
    assert result.dependency_provisioning[0].strategy == "pnpm_install"
    assert result.dependency_provisioning[0].status == "provisioned"


@pytest.mark.asyncio
async def test_env_assignment_prefix_is_not_treated_as_missing_executable(tmp_path: Path) -> None:
    result = await execute_check_workspace(
        CheckWorkspaceExecutionRequest(
            source_worktree_path=str(tmp_path),
            invocation="CHECK_ENV_PREFIX=ok true",
            command_text="CHECK_ENV_PREFIX=ok true",
            shell=True,
            timeout_seconds=5,
        ),
        FilesystemArtifactStore(tmp_path / "artifacts"),
    )

    assert result.status == "passed"
    assert result.classification == "passed"
    assert result.exit_code == 0


@pytest.mark.asyncio
async def test_check_workspace_cancellation_drains_process_and_cleans_snapshot(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    (repo / "candidate.txt").write_text("snapshot-value", encoding="utf-8")
    subprocess.run(["git", "add", "candidate.txt"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test User",
            "commit",
            "-m",
            "candidate",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    captured = snapshot(repo, "candidate snapshot")
    started = tmp_path / "check-started"
    command = f"touch {shlex.quote(str(started))}; sleep 60"
    request = CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation=command,
        command_text=command,
        shell=True,
        timeout_seconds=120,
        snapshot_id=captured.id,
        snapshot_ref=captured.ref,
        expected_commit_sha=captured.commit_sha,
    )

    task = asyncio.create_task(
        execute_check_workspace(request, FilesystemArtifactStore(tmp_path / "artifacts"))
    )
    async with asyncio.timeout(10):
        while not started.exists():
            if task.done():
                await task
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    worktrees = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "orchestrator-check-snapshot-" not in worktrees


@pytest.mark.asyncio
async def test_execute_check_command_records_real_process_failure(tmp_path: Path) -> None:
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(tmp_path),
        node_payload={
            "command_definition": {
                "id": "fail-check",
                "cmd": "printf fail-error >&2; exit 7",
                "timeout_seconds": 5,
            },
        },
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    value = cast(dict[str, Any], record["value"])
    assert value["status"] == "failed"
    assert value["classification"] == "failed"
    assert value["exit_code"] == 7
    assert value["stderr_tail"] == "fail-error"
    assert value["stdout_tail"] == ""


@pytest.mark.asyncio
async def test_execute_check_command_classifies_missing_tool_as_environment_issue(
    tmp_path: Path,
) -> None:
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(tmp_path),
        node_payload={
            "command_definition": {
                "id": "missing-tool",
                "cmd": "definitely_missing_graph_tool_12345 --version",
                "timeout_seconds": 5,
            },
        },
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    value = cast(dict[str, Any], record["value"])
    assert value["status"] == "failed"
    assert value["classification"] == "tool_unavailable"
    assert value["exit_code"] is None
    assert "check executable" in value["stderr_tail"]


@pytest.mark.asyncio
async def test_execute_check_command_resolves_bound_dynamic_feature_oracle(tmp_path: Path) -> None:
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(tmp_path),
        node_payload={
            "command_binding": "dynamic_feature_hidden_oracle",
        },
        graph_events=[
            _event(
                "node_created",
                {
                    "node_id": "routine-snapshot",
                    "kind": "routine_snapshot",
                    "state": "completed",
                    "snapshot": {
                        "dynamic_feature": {
                            "hidden_oracle_command": "printf bound-oracle",
                        }
                    },
                },
                1,
            )
        ],
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    value = cast(dict[str, Any], record["value"])
    assert value["status"] == "passed"
    assert value["command_id"] == "check-1"
    assert value["command_binding"] == "dynamic_feature_hidden_oracle"
    assert value["command"]["source"] == "dynamic_feature_hidden_oracle_binding"
    assert value["stdout_tail"] == "bound-oracle"


@pytest.mark.asyncio
async def test_check_dispatch_reports_unavailable_binding_as_terminal_contract_failure(
    tmp_path: Path,
) -> None:
    context = _context(
        node_id="check-blank-oracle",
        node_kind="check",
        worktree_path=str(tmp_path),
        node_payload={"command_binding": "dynamic_feature_hidden_oracle"},
        graph_events=[
            _event(
                "node_created",
                {
                    "node_id": "routine-snapshot",
                    "kind": "routine_snapshot",
                    "state": "completed",
                    "snapshot": {
                        "dynamic_feature": {
                            "hidden_oracle_command": "",
                            "acceptance_command": "uv run pytest tests -q",
                        }
                    },
                },
                1,
            )
        ],
    )
    executor = RecordingExecutor()

    await executor._run_check(context)

    assert executor.submitted_checks == []
    assert len(executor.failures) == 1
    assert "non-empty hidden_oracle_command" in executor.failures[0]


@pytest.mark.asyncio
async def test_dynamic_acceptance_runs_mechanically_despite_passed_verification(
    tmp_path: Path,
) -> None:
    graph_events = [
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "routine_snapshot",
                "state": "completed",
                "snapshot": {
                    "dynamic_feature": {
                        "acceptance_command": "definitely_missing_duplicate_acceptance_tool",
                        "hidden_oracle_command": "",
                    }
                },
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-1",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-1",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "candidate_record_ids": ["candidate-1"],
                "task_region_id": "task-1",
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
            2,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-verification-check",
                "to_node_id": "check-1",
                "to_port": "verification_evidence",
                "record_ids": ["verification-1"],
            },
            3,
        ),
    ]
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(tmp_path),
        graph_events=graph_events,
        node_payload={
            "task_region_id": "task-1",
            "command_binding": "dynamic_feature_acceptance",
        },
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    value = cast(dict[str, Any], record["value"])
    assert value["status"] == "failed"
    assert value["classification"] == "tool_unavailable"
    assert value["exit_code"] is None
    assert "check executable" in value["stderr_tail"]
    assert "citation_mode" not in value
    assert record["evaluated_record_ids"] == ["verification-1", "candidate-1"]


def test_bound_check_rejects_a_file_state_without_git_identity(tmp_path: Path) -> None:
    graph_events = [
        _event(
            "node_created",
            {"node_id": "check-1", "kind": "check", "state": "planned"},
            1,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": "snapshot-1",
                "verdict": "captured",
            },
            2,
        ),
        _event(
            "input_bound",
            {"to_node_id": "check-1", "to_port": "file_state", "record_ids": ["file-state-1"]},
            3,
        ),
    ]
    context = _context(
        node_id="check-1", node_kind="check", worktree_path=str(tmp_path), graph_events=graph_events
    )
    with pytest.raises(CheckCommandBindingError, match="snapshot"):
        _bound_file_state_snapshot(context)


@pytest.mark.asyncio
async def test_execute_check_command_cites_bound_verification_and_region_file_state(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "value.txt").write_text("accepted\n", encoding="utf-8")
    subprocess.run(["git", "add", "value.txt"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )
    captured = snapshot(repo, "cited snapshot")
    graph_events = [
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "task-1",
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-1",
                "kind": "check",
                "state": "planned",
                "task_region_id": "task-1",
            },
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-1",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-1",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "candidate_record_ids": ["candidate-1"],
                "evaluated_record_ids": ["candidate-1"],
                "task_region_id": "task-1",
                "outcome": "passed",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "R1", "grade": "A"}],
                },
            },
            3,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": captured.id,
                "base_snapshot_id": "routine-snapshot",
                "task_region_id": "task-1",
                "git": {
                    "ref": captured.ref,
                    "commit_sha": captured.commit_sha,
                    "tree_sha": captured.tree_sha,
                },
                "verdict": "captured",
            },
            4,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-verification-check",
                "to_node_id": "check-1",
                "to_port": "verification_evidence",
                "record_ids": ["verification-1"],
            },
            5,
        ),
    ]
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(repo),
        graph_events=graph_events,
        node_payload={
            "task_region_id": "task-1",
            "command_definition": {
                "id": "runtime-check",
                "cmd": "printf runtime-ok",
                "timeout_seconds": 5,
            },
        },
    )

    record = await _execute_check_command(context, FilesystemArtifactStore(tmp_path / "artifacts"))

    assert record["candidate_id"] == "candidate-1"
    assert record["candidate_record_ids"] == ["candidate-1"]
    assert record["file_state_record_ids"] == ["file-state-1"]
    assert record["evaluated_record_ids"] == ["verification-1", "candidate-1", "file-state-1"]
    value = cast(dict[str, Any], record["value"])
    assert value["candidate_record_ids"] == ["candidate-1"]
    assert value["file_state_record_ids"] == ["file-state-1"]
    assert value["evaluated_record_ids"] == [
        "verification-1",
        "candidate-1",
        "file-state-1",
    ]


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_final_acceptance_snapshot_rejects_stale_receipt_basis_after_correction(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "acceptance-repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    (repo / "candidate.txt").write_text("original", encoding="utf-8")
    original_snapshot = snapshot(repo, "original candidate")
    (repo / "candidate.txt").write_text("corrected", encoding="utf-8")
    corrected_snapshot = snapshot(repo, "corrected candidate")
    check_started = tmp_path / "check-started"
    queued_command = {
        "id": "acceptance",
        "argv": ["sh", "-c", f"printf started > {shlex.quote(str(check_started))}"],
        "timeout_seconds": 5,
    }
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-a",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "batch-1",
                "semantic_stage": "effectful_batch",
                "declared_batch_id": "batch-1",
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-a",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "batch-1",
                "semantic_stage": "effectful_batch",
                "declared_batch_id": "batch-1",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "final-acceptance",
                "kind": "check",
                "state": "planned",
                "task_region_id": "batch-1",
                "semantic_stage": "final_acceptance",
                "command_binding": "dynamic_feature_acceptance",
                "command_definition": queued_command,
            },
            3,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-a",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-a",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": original_snapshot.id,
                "candidate_id": "candidate-a",
                "task_region_id": "batch-1",
                "git": {
                    "ref": original_snapshot.ref,
                    "commit_sha": original_snapshot.commit_sha,
                    "tree_sha": original_snapshot.tree_sha,
                },
                "verdict": "captured",
            },
            4,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-a",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-a",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-a",
                "task_region_id": "batch-1",
                "file_state_record_ids": ["file-a"],
                "value": {"summary": "A", "file_state_record_ids": ["file-a"]},
            },
            5,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "report-a",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-a",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-a",
                "candidate_record_ids": ["candidate-a"],
                "file_state_record_ids": ["file-a"],
                "evaluated_record_ids": ["candidate-a", "file-a", "check-a-result"],
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
            6,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "verifier-a-to-final",
                "to_node_id": "final-acceptance",
                "to_port": "verification_report_batch_1",
                "record_ids": ["report-a"],
            },
            7,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-a",
                "kind": "check",
                "state": "completed",
                "task_region_id": "batch-1",
                "declared_batch_id": "batch-1",
            },
            8,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "candidate-a-to-verifier-a",
                "from_node_id": "worker-a",
                "from_port": "candidate",
                "to_node_id": "verifier-a",
                "to_port": "candidate_under_test",
            },
            9,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "check-a-to-verifier-a",
                "from_node_id": "check-a",
                "from_port": "check_result",
                "to_node_id": "verifier-a",
                "to_port": "check_result_1",
            },
            10,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-a-result",
                "record_kind": "check",
                "record_type": "check_result",
                "producer_node_id": "check-a",
                "port": "check_result",
                "schema": "CheckResult",
                "candidate_id": "candidate-a",
                "status": "passed",
                "value": {"status": "passed"},
            },
            11,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "check-a-to-verifier-a",
                "to_node_id": "verifier-a",
                "to_port": "check_result_1",
                "record_ids": ["check-a-result"],
            },
            12,
        ),
    ]
    context_a = replace(
        _context(
            node_id="final-acceptance",
            node_kind="check",
            worktree_path=str(repo),
            node_payload={
                "task_region_id": "batch-1",
                "semantic_stage": "final_acceptance",
                "command_binding": "dynamic_feature_acceptance",
                "command_definition": queued_command,
            },
            graph_projection=_project(events),
        ),
        base_snapshot_id=original_snapshot.id,
    )
    assert _bound_file_state_snapshot(context_a) == (
        original_snapshot.id,
        original_snapshot.ref,
    )
    assert _accepted_snapshot_git_identity(
        context_a, (original_snapshot.id, original_snapshot.ref)
    ) == (original_snapshot.commit_sha, original_snapshot.tree_sha)
    assert (
        _accepted_snapshot_git_identity(
            context_a, (original_snapshot.id, "refs/orchestrator/snapshots/wrong")
        )
        is None
    )
    for missing in ("commit_sha", "tree_sha"):
        missing_identity_events = []
        for event in events:
            if (
                event.event_type == "file_state_accepted"
                and event.payload.get("record_id") == "file-a"
            ):
                payload = dict(event.payload)
                git = dict(cast(dict[str, Any], payload["git"]))
                git.pop(missing)
                payload["git"] = git
                event = event.model_copy(update={"payload": payload})
            missing_identity_events.append(event)
        missing_identity_events.append(
            _event(
                "lease_granted",
                {
                    "lease_id": "lease-1",
                    "node_id": "final-acceptance",
                    "generation": 1,
                    "execution_id": "exec-1",
                    "base_snapshot_id": original_snapshot.id,
                },
                13,
            )
        )
        missing_context = replace(
            context_a,
            node_payload={
                **context_a.node_payload,
                "command_definition": {"id": "acceptance", "cmd": "true", "timeout_seconds": 5},
            },
            graph_projection=_project(missing_identity_events),
        )
        with pytest.raises(CheckCommandBindingError, match="accepted commit identity"):
            await _execute_check_command(
                missing_context, FilesystemArtifactStore(tmp_path / f"artifacts-{missing}")
            )
    failed_report_events = []
    for event in events:
        if (
            event.event_type == "output_record_accepted"
            and event.payload.get("record_id") == "report-a"
        ):
            payload = dict(event.payload)
            payload.update({"outcome": "failed", "value": {"outcome": "failed"}})
            event = event.model_copy(update={"payload": payload})
        failed_report_events.append(event)
    failed_report_context = replace(context_a, graph_projection=_project(failed_report_events))
    with pytest.raises(ValueError, match="exact passing batch verification reports"):
        _bound_file_state_snapshot(failed_report_context)
    unbound_context = replace(
        context_a,
        graph_projection=_project(
            [
                event
                for event in events
                if not (
                    event.event_type == "input_bound"
                    and event.payload.get("to_node_id") == "final-acceptance"
                )
            ]
        ),
    )
    with pytest.raises(ValueError, match="requires bound batch verification reports"):
        _bound_file_state_snapshot(unbound_context)

    ambiguous_events = []
    for event in events:
        if (
            event.event_type != "output_record_accepted"
            or event.payload.get("record_id") != "report-a"
        ):
            ambiguous_events.append(event)
            continue
        ambiguous_payload = dict(event.payload)
        ambiguous_payload["file_state_record_ids"] = ["file-a", "file-other"]
        ambiguous_events.append(event.model_copy(update={"payload": ambiguous_payload}))
    ambiguous_context = replace(context_a, graph_projection=_project(ambiguous_events))
    with pytest.raises(ValueError, match="exactly one final file-state record"):
        _bound_file_state_snapshot(ambiguous_context)

    correction_events = [
        _event(
            "node_created",
            {
                "node_id": "worker-b",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "correction-b",
                "semantic_stage": "corrective_work",
                "declared_batch_id": "batch-1",
                "base_snapshot_selection": "rejected_candidate",
                "base_snapshot_candidate_id": "candidate-a",
                "failed_candidate_id": "candidate-a",
                "failed_verification_record_id": "report-a",
                "correction_trigger": "failed_final_acceptance",
                "recovery_reason": "failed_verification",
                "recovery_of_node_id": "verifier-a",
                "recovery_of_record_id": "report-a",
            },
            20,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-b",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "correction-b",
                "semantic_stage": "corrective_work",
                "declared_batch_id": "batch-1",
                "failed_candidate_id": "candidate-a",
                "recovery_reason": "failed_verification",
                "recovery_of_node_id": "verifier-a",
                "recovery_of_record_id": "report-a",
            },
            21,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-b",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-b",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": corrected_snapshot.id,
                "candidate_id": "candidate-b",
                "task_region_id": "correction-b",
                "git": {
                    "ref": corrected_snapshot.ref,
                    "commit_sha": corrected_snapshot.commit_sha,
                    "tree_sha": corrected_snapshot.tree_sha,
                },
                "verdict": "captured",
            },
            22,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-b",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-b",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-b",
                "task_region_id": "correction-b",
                "file_state_record_ids": ["file-b"],
                "supersedes_task_region_id": "batch-1",
                "value": {"summary": "B", "file_state_record_ids": ["file-b"]},
            },
            23,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "report-b",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-b",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-b",
                "candidate_record_ids": ["candidate-b"],
                "file_state_record_ids": ["file-b"],
                "evaluated_record_ids": ["candidate-b", "file-b", "check-b-result"],
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
            24,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-b",
                "kind": "check",
                "state": "completed",
                "task_region_id": "correction-b",
                "declared_batch_id": "batch-1",
            },
            25,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "candidate-b-to-verifier-b",
                "from_node_id": "worker-b",
                "from_port": "candidate",
                "to_node_id": "verifier-b",
                "to_port": "candidate_under_test",
            },
            26,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "check-b-to-verifier-b",
                "from_node_id": "check-b",
                "from_port": "check_result",
                "to_node_id": "verifier-b",
                "to_port": "check_result_1",
            },
            27,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-b-result",
                "record_kind": "check",
                "record_type": "check_result",
                "producer_node_id": "check-b",
                "port": "check_result",
                "schema": "CheckResult",
                "candidate_id": "candidate-b",
                "status": "passed",
                "value": {"status": "passed"},
            },
            28,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "check-b-to-verifier-b",
                "to_node_id": "verifier-b",
                "to_port": "check_result_1",
                "record_ids": ["check-b-result"],
            },
            29,
        ),
    ]
    stale_context = replace(context_a, graph_projection=_project([*events, *correction_events]))
    with pytest.raises(ValueError, match="stale batch verification evidence"):
        _bound_file_state_snapshot(stale_context)

    rebound = _event(
        "input_bound",
        {
            "edge_id": "verifier-b-to-final",
            "to_node_id": "final-acceptance",
            "to_port": "verification_report_batch_1",
            "record_ids": ["report-b"],
            "binding_policy": "bind_latest",
        },
        30,
    )
    engine = create_engine(tmp_path / "correction-authority.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )

    async def schedule_graph(run_id: str, facts: list[EventEnvelope]) -> list[EventEnvelope]:
        async with sessions() as session:
            await GraphEventStore(session).append_events(run_id, 0, facts)
            await session.commit()
        result = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"base_snapshot_id": "routine-snapshot", "max_grants": 1},
        )
        return result.events

    try:
        # Store accepts only causal histories: each referenced check record
        # must already exist when its verification report is persisted.
        initial_report = next(
            event
            for event in events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_id") == "report-a"
        )
        initial_binding = next(
            event
            for event in events
            if event.event_type == "input_bound"
            and event.payload.get("to_node_id") == "final-acceptance"
        )
        initial_edge = _event(
            "edge_created",
            {
                "edge_id": "verifier-a-to-final",
                "from_node_id": "verifier-a",
                "from_port": "verification_report",
                "to_node_id": "final-acceptance",
                "to_port": "verification_report_batch_1",
            },
            13,
        )
        ordered_events = [
            event for event in events if event not in (initial_report, initial_binding)
        ] + [initial_report, initial_edge, initial_binding]
        correction_report = next(
            event
            for event in correction_events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_id") == "report-b"
        )
        correction_edge = _event(
            "edge_created",
            {
                "edge_id": "verifier-b-to-final",
                "from_node_id": "verifier-b",
                "from_port": "verification_report",
                "to_node_id": "final-acceptance",
                "to_port": "verification_report_batch_1",
                "binding_policy": "bind_latest",
            },
            31,
        )
        ordered_corrections = [
            event for event in correction_events if event != correction_report
        ] + [correction_report, correction_edge]
        # Missing and stale report bindings must never gain a lease.
        missing_events = [event for event in ordered_events if event != initial_binding]
        for variant_id, facts, expected_reason in (
            (
                "missing-report",
                missing_events,
                "missing_required_input:verification_report_batch_1",
            ),
            (
                "stale-report",
                [*ordered_events, *ordered_corrections],
                "missing_or_inconsistent_final_acceptance_snapshot_evidence",
            ),
        ):
            rejected = await schedule_graph(variant_id, facts)
            assert not any(event.event_type == "lease_granted" for event in rejected)
            assert any(
                event.event_type == "node_deferred"
                and event.payload.get("node_id") == "final-acceptance"
                and event.payload.get("reason") == expected_reason
                for event in rejected
            ), [(event.event_type, event.payload) for event in rejected]

        # The controller accepts a lease on A before a later correction binds B.
        scheduled = await schedule_graph("run-1", ordered_events)
        original_lease = next(
            event
            for event in scheduled
            if event.event_type == "lease_granted"
            and event.payload.get("node_id") == "final-acceptance"
        )
        assert original_lease.payload["base_snapshot_id"] == original_snapshot.id
        assert original_lease.payload["resource_claims"] == []
        queued_context = replace(
            context_a,
            graph_projection=await controller.read_projection("run-1"),
            graph_events=[*ordered_events, *scheduled],
            lease_id=str(original_lease.payload["lease_id"]),
            lease_generation=int(original_lease.payload["generation"]),
            execution_id=str(original_lease.payload["execution_id"]),
        )
        lock = asyncio.Lock()
        await lock.acquire()
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "queued-check-artifacts"),
            worktree_execution_lock=lock,
        )
        queued_check = asyncio.create_task(executor._run_check_serialized(queued_context))
        try:
            await asyncio.sleep(0)
            assert not queued_check.done()
            async with sessions() as session:
                await GraphEventStore(session).append_events(
                    "run-1",
                    await controller.current_position("run-1"),
                    [*ordered_corrections, rebound],
                )
                await session.commit()
            corrected_context = replace(
                queued_context,
                graph_projection=await controller.read_projection("run-1"),
                graph_events=[*ordered_events, *scheduled, *ordered_corrections, rebound],
                node_payload={
                    **context_a.node_payload,
                    "command_definition": {
                        "id": "acceptance",
                        "argv": ["sh", "-c", 'test "$(cat candidate.txt)" = corrected'],
                        "timeout_seconds": 5,
                    },
                },
            )
            assert _bound_file_state_snapshot(corrected_context) == (
                corrected_snapshot.id,
                corrected_snapshot.ref,
            )
            with pytest.raises(CheckCommandBindingError, match="leased snapshot read"):
                await _execute_check_command(
                    corrected_context,
                    FilesystemArtifactStore(tmp_path / "changed-authority-artifacts"),
                )
            # A conflicting outbox context cannot claim B while the exact lease
            # persisted by the scheduler still authorizes A.
            conflicting_context = replace(corrected_context, base_snapshot_id=corrected_snapshot.id)
            with pytest.raises(CheckCommandBindingError, match="active lease identity"):
                await _execute_check_command(
                    conflicting_context,
                    FilesystemArtifactStore(tmp_path / "conflicting-lease-artifacts"),
                )
        finally:
            lock.release()
            await queued_check
        assert not check_started.exists()
        async with sessions() as session:
            observed = await GraphEventStore(session).read_run_light("run-1")
        assert any(
            event.event_type == "agent_died"
            and "leased snapshot read" in str(event.payload.get("reason"))
            for event in observed
        )
        assert any(
            event.event_type == "lease_revoked"
            and event.payload.get("lease_id") == original_lease.payload["lease_id"]
            for event in observed
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_executor_runs_check_node_without_agent_submit(tmp_path: Path) -> None:
    context = _context(
        node_id="check-1",
        node_kind="check",
        worktree_path=str(tmp_path),
        node_payload={
            "command_definition": {
                "id": "runtime-check",
                "cmd": "printf runtime-ok",
                "timeout_seconds": 5,
            },
        },
    )
    executor = RecordingExecutor()

    await executor._run_check(context)

    assert executor.started == [context]
    assert executor.submitted == []
    assert executor.failures == []
    assert len(executor.submitted_checks) == 1
    check_context, record = executor.submitted_checks[0]
    assert check_context is context
    value = cast(dict[str, Any], record["value"])
    assert value["status"] == "passed"
    assert value["stdout_tail"] == "runtime-ok"


@pytest.mark.asyncio
async def test_dispatch_routes_final_gate_without_agent() -> None:
    context = _context(node_id="gate-final", node_kind="final_gate")
    executor = RecordingExecutor()
    executor.dispatch_context = context

    await executor.dispatch(
        cast(
            Any,
            type(
                "Item",
                (),
                {
                    "kind": "agent_dispatch",
                    "run_id": context.run_id,
                    "event_id": context.dispatch_event_id,
                    "payload": {
                        "node_id": context.node_id,
                        "lease_id": context.lease_id,
                        "generation": context.lease_generation,
                        "execution_id": context.execution_id,
                        "base_snapshot_id": context.base_snapshot_id,
                    },
                },
            )(),
        )
    )
    await executor.wait_for_all()

    assert executor.final_gates == [context]
    assert executor.submitted == []
    assert executor.submitted_checks == []


@pytest.mark.asyncio
async def test_dispatch_routes_join_without_agent() -> None:
    context = _context(node_id="join-1", node_kind="join")
    executor = RecordingExecutor()
    executor.dispatch_context = context

    await executor.dispatch(
        cast(
            Any,
            type(
                "Item",
                (),
                {
                    "kind": "agent_dispatch",
                    "run_id": context.run_id,
                    "event_id": context.dispatch_event_id,
                    "payload": {
                        "node_id": context.node_id,
                        "lease_id": context.lease_id,
                        "generation": context.lease_generation,
                        "execution_id": context.execution_id,
                        "base_snapshot_id": context.base_snapshot_id,
                    },
                },
            )(),
        )
    )
    await executor.wait_for_all()

    assert executor.joins == [context]
    assert executor.submitted == []
    assert executor.submitted_checks == []


@pytest.mark.asyncio
async def test_generic_planner_submit_without_patch_is_rejected() -> None:
    context = _context(node_id="planner-1", node_kind="planner", node_role="planner")
    executor = RecordingExecutor()
    agent = OutputAgent([])

    await executor._run_agent(context, agent)

    assert executor.submitted == []
    assert executor.graph_patches == []
    assert len(executor.failures) == 1
    assert "submission_format_rejected" in executor.failures[0]
    assert "planner nodes must call submit_graph_patch before submit" in executor.failures[0]


@pytest.mark.asyncio
async def test_gap_planner_submit_without_patch_is_rejected() -> None:
    context = _context(node_id="gap-planner-1", node_kind="planner", node_role="gap_planner")
    executor = RecordingExecutor()
    agent = OutputAgent([])

    await executor._run_agent(context, agent)

    assert executor.submitted == []
    assert executor.graph_patches == []
    assert len(executor.failures) == 1
    assert "submission_format_rejected" in executor.failures[0]
    assert "planner nodes must call submit_graph_patch before submit" in executor.failures[0]


@pytest.mark.asyncio
async def test_special_planner_roles_can_submit_without_graph_patch() -> None:
    for role in ("fan_out_reader", "fan_out_join"):
        context = _context(node_id=f"{role}-1", node_kind="planner", node_role=role)
        executor = RecordingExecutor()
        agent = OutputAgent([])

        await executor._run_agent(context, agent)

        assert executor.submitted == [context]
        assert executor.graph_patches == []
        assert executor.failures == []


class _FakeCommandResult:
    def __init__(self, events: list[Any]) -> None:
        self.events = events
        self.outbox_items: list[Any] = []
        self.projection_position = 1


def _locked_operational_error() -> OperationalError:
    return OperationalError(
        "INSERT INTO events_v2 ...",
        {},
        sqlite3.OperationalError("database is locked"),
    )


class LockedOnceController:
    """Fails the first ``handle_command`` call with a locked DB error, then succeeds."""

    def __init__(self, fail_times: int = 1) -> None:
        self.calls = 0
        self._fail_times = fail_times

    async def read_projection(self, _run_id: str) -> GraphProjection:
        return initial_projection()

    async def handle_command(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, Any] | None = None,
        *,
        context: GraphCommandContext | None = None,
    ) -> _FakeCommandResult:
        assert context is not None
        self.calls += 1
        if self.calls <= self._fail_times:
            raise _locked_operational_error()
        return _FakeCommandResult([])


class AlwaysNonLockedErrorController:
    """Raises a non-lock OperationalError that must never be retried."""

    def __init__(self) -> None:
        self.calls = 0

    async def read_projection(self, _run_id: str) -> GraphProjection:
        return initial_projection()

    async def handle_command(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, Any] | None = None,
        *,
        context: GraphCommandContext | None = None,
    ) -> _FakeCommandResult:
        assert context is not None
        self.calls += 1
        raise OperationalError("SELECT 1", {}, sqlite3.OperationalError("no such table"))


@pytest.mark.asyncio
async def test_handle_command_retry_stale_retries_locked_operational_error_then_succeeds() -> None:
    controller = LockedOnceController(fail_times=1)
    executor = GraphDispatchExecutor(
        cast(async_sessionmaker[AsyncSession], object()),
        cast(Any, controller),
        cast(Any, object()),
        worktree_path="/tmp/worktree",
        artifact_store=FilesystemArtifactStore(Path("/tmp/test-graph-artifacts")),
        utcnow=FakeClock().now,
    )

    result = await executor._handle_command_retry_stale(
        "run-1",
        0,
        "record_heartbeat",
        {"lease_id": "lease-1"},
    )

    assert controller.calls == 2
    assert result.events == []


@pytest.mark.asyncio
async def test_handle_command_retry_stale_reraises_non_locked_operational_error_immediately() -> (
    None
):
    controller = AlwaysNonLockedErrorController()
    executor = GraphDispatchExecutor(
        cast(async_sessionmaker[AsyncSession], object()),
        cast(Any, controller),
        cast(Any, object()),
        worktree_path="/tmp/worktree",
        artifact_store=FilesystemArtifactStore(Path("/tmp/test-graph-artifacts")),
        utcnow=FakeClock().now,
    )

    with pytest.raises(OperationalError):
        await executor._handle_command_retry_stale("run-1", 0, "record_heartbeat", {})

    assert controller.calls == 1
