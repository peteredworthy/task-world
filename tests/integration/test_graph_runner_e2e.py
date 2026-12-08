from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.graph import task_region_id, task_units_view
from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore, StoredArtifactRef
from orchestrator.config.enums import AgentRunnerType
from orchestrator.config.models import RoutineConfig
from orchestrator.db import (
    EventV2Model,
    GraphOutboxModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    EventEnvelope,
    file_state_records_view,
    accepted_output_records_by_node_port_view,
    cache_authority_binding,
    leases_view,
    node_states_view,
    execution_attempts_view,
    projection_from_checkpoint,
    projection_to_checkpoint,
    project_graph_outcome,
    project_graph_projection_snapshot,
    project_residue_report,
    project_task_states,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxItem,
    OutboxDispatcher,
    RecoveryReport,
    RunnerOwnedProcessRegistry,
    assemble_graph_dispatch_context,
    recover,
    reconcile_runtime,
    seed_run,
)
from orchestrator.runners import AgentRunner, SubmissionAcknowledgement, SubmissionInvocation
from orchestrator.runners.errors import AgentNotAvailableError
from orchestrator.runners.types import (
    AgentMetadataCallback,
    AgentRunnerInfo,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    RunnerRuntimeObservationCapability,
    SubmitCallback,
)
from orchestrator.state import create_run_from_routine
from tests.run_metadata_fixtures import persist_run_fixture

pytestmark = pytest.mark.e2e


class FixedClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now += timedelta(seconds=seconds)


class SequentialIds:
    def __init__(self, start: int = 1) -> None:
        self._next = start

    def next_id(self, prefix: str = "") -> str:
        value = f"{prefix}-{self._next}"
        self._next += 1
        return value


class AgentFactory:
    def __init__(self, agents: dict[str, AgentRunner]) -> None:
        self._agents = agents

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        return self._agents[context.node_kind]


def _scripted_runner_info(name: str) -> AgentRunnerInfo:
    """Describe the real in-process ownership used by these scripted adapters."""
    return AgentRunnerInfo(
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        name=name,
        runtime_observation=RunnerRuntimeObservationCapability(
            mode="non_process_owning",
            reason="scripted runner executes in-process and is awaited by the executor",
        ),
    )


class ScriptedCloseSupport:
    """A real, exact-ID close receiver for the in-process scripted adapters."""

    def __init__(self) -> None:
        self._active_execution_id: str | None = None
        self._close_request_id: str | None = None

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    def _bind_execution(self, context: ExecutionContext) -> None:
        self._active_execution_id = context.execution_id

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match the active scripted execution")
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"scripted-turn:{request.execution_id}",
            disposition="stop_sent",
        )


class SubmitAgent(ScriptedCloseSupport):
    def __init__(self) -> None:
        super().__init__()

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("submit")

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
        self._bind_execution(context)
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )

    async def cancel(self) -> None:
        return None


class ClosingSubmitAgent(SubmitAgent):
    """Scripted runner that observes the exact staged close before returning."""

    def __init__(self) -> None:
        self.execution_id: str | None = None
        self.close_request_id: str | None = None

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self.execution_id:
            raise ValueError("close request does not match this execution")
        self.close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"closing-submit:{request.execution_id}",
            disposition="stop_sent",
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
        self.execution_id = context.execution_id
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self.close_request_id is not None else None
            ),
            completion_close_request_id=self.close_request_id,
        )


class ExpiredReceiptRetryAgent(ClosingSubmitAgent):
    """Lose the first callback response, then retry after the close deadline."""

    def __init__(self, clock: FixedClock) -> None:
        super().__init__()
        self.clock = clock
        self.close_calls = 0
        self.receipts: list[SubmissionAcknowledgement] = []

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_calls += 1
        return await super().request_execution_close(request)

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
        self.execution_id = context.execution_id
        first = await on_submit()
        assert first is not None
        self.receipts.append(first)
        self.clock.advance(181)
        second = await on_submit()
        assert second is not None
        self.receipts.append(second)
        return ExecutionResult(
            success=True,
            completion_cause="terminal_answer_completed",
            completion_close_request_id=self.close_request_id,
        )


class ConcurrentReceiptRetryAgent(ClosingSubmitAgent):
    """Retry one durable receipt concurrently after staging has committed."""

    def __init__(self) -> None:
        super().__init__()
        self.second_read_started = asyncio.Event()
        self.close_calls = 0
        self.receipts: list[SubmissionAcknowledgement] = []

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_calls += 1
        return await super().request_execution_close(request)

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
        self.execution_id = context.execution_id
        invocation = SubmissionInvocation(
            execution_id=context.execution_id,
            answer_attempt_id=f"attempt:{context.execution_id}",
            transport_channel="scripted_runner",
            transport_session_id=f"session:{context.execution_id}",
            transport_request_id=f"request:{context.execution_id}",
            arguments=None,
        )
        first = await on_submit(invocation)
        self.receipts.append(first)
        retry_tasks = [asyncio.create_task(on_submit(invocation)) for _ in range(2)]
        self.receipts.extend(await asyncio.gather(*retry_tasks))
        return ExecutionResult(
            success=True,
            completion_cause="terminal_answer_completed",
            completion_close_request_id=self.close_request_id,
        )


class RejectedSubmitThenReturnAgent(SubmitAgent):
    """Receives real callback rejection feedback, then returns normally."""

    def __init__(self) -> None:
        super().__init__()
        self.rejection: str | None = None
        self.initial_readmes: list[str] = []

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
        del on_output, on_grade, on_agent_metadata, on_escalation
        readme = Path(context.working_dir, "README.md")
        self.initial_readmes.append(readme.read_text())
        if self.rejection is not None:
            readme.write_text("candidate is ready\n")
            return await super().execute(context, on_checklist_update, on_submit)
        self._bind_execution(context)
        readme.write_text("candidate is broken\n")
        try:
            await on_submit()
        except ValueError as exc:
            self.rejection = str(exc)
        return ExecutionResult(success=True)


class RetainedAcknowledgementSubmitAgent(SubmitAgent):
    """Captures the initial staged receipt; later reads use a fresh context."""

    def __init__(self) -> None:
        self.acknowledgements: list[SubmissionAcknowledgement] = []
        self.execution_id: str | None = None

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
        self._bind_execution(context)
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self.execution_id = context.execution_id
        acknowledgement = await on_submit()
        assert acknowledgement is not None
        self.acknowledgements.append(acknowledgement)
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class ResidueSubmitAgent(SubmitAgent):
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
        self._bind_execution(context)
        Path(context.working_dir, "real-run-residue.txt").write_text("residue\n")
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class CacheBudgetSubmitAgent(SubmitAgent):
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
        self._bind_execution(context)
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        cache = Path(context.working_dir, "node_modules", "dependency")
        cache.mkdir(parents=True)
        (cache / "id_rsa").write_text("secret", encoding="utf-8")
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class PlannerSubmitAgent(SubmitAgent):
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
        self._bind_execution(context)
        assert context.graph_patch_callback is not None
        feedback = await context.graph_patch_callback(
            {
                "patch_id": f"{context.node_id}-noop",
                "base_graph_position": 0,
                "ops": [],
            }
        )
        assert "accepted" in feedback
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class RecordingPlannerAgent(PlannerSubmitAgent):
    """A planner that records which nodes reached it."""

    def __init__(self) -> None:
        super().__init__()
        self.node_ids: list[str] = []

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
        self.node_ids.append(context.node_id)
        return await super().execute(context, on_checklist_update, on_submit)


class GradingAgent(ScriptedCloseSupport):
    def __init__(self, grade: str) -> None:
        super().__init__()
        self._grade = grade

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("grader")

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
        self._bind_execution(context)
        if on_grade is not None:
            await on_grade("req-1", self._grade, None)
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )

    async def cancel(self) -> None:
        return None


class GradingAgentByRecordId(GradingAgent):
    """Grades requirement `req-1` by its record id, as a live verifier did."""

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
        self._bind_execution(context)
        if on_grade is not None:
            await on_grade("requirement-step-1-task-1-req-1", "C", "first look")
            await on_grade("requirement_requirement-step-1-task-1-req-1", self._grade, None)
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class RevisingWorkerAgent(SubmitAgent):
    """Writes one file per attempt and records what each attempt started with."""

    def __init__(self, *, crash_on_attempts: frozenset[int] = frozenset()) -> None:
        super().__init__()
        self.prompts: list[str] = []
        self.files_at_start: list[list[str]] = []
        self._crash_on_attempts = crash_on_attempts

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
        self._bind_execution(context)
        attempt = len(self.prompts) + 1
        self.prompts.append(context.prompt)
        worktree = Path(context.working_dir)
        self.files_at_start.append(sorted(path.name for path in worktree.glob("attempt-*.txt")))
        (worktree / f"attempt-{attempt}.txt").write_text(f"attempt {attempt}\n")
        if attempt in self._crash_on_attempts:
            raise RuntimeError(f"runner crashed during attempt {attempt}")
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class ScriptedUnitWorkerAgent(SubmitAgent):
    """Scripted submissions, unfinished returns, stalls, and crashes."""

    def __init__(self, plan: dict[str, list[str]]) -> None:
        super().__init__()
        self._plan = {node_id: list(steps) for node_id, steps in plan.items()}
        self.attempts: dict[str, int] = {}
        self.prompts: dict[str, list[str]] = {}
        self.files_at_start: dict[str, list[list[str]]] = {}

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
        self._bind_execution(context)
        node_id = str(context.node_id)
        attempt = self.attempts.get(node_id, 0) + 1
        self.attempts[node_id] = attempt
        self.prompts.setdefault(node_id, []).append(context.prompt)
        worktree = Path(context.working_dir)
        prefix = f"{node_id}-attempt-"
        self.files_at_start.setdefault(node_id, []).append(
            sorted(path.name for path in worktree.glob(f"{prefix}*.txt"))
        )
        step = self._plan[node_id].pop(0)
        if step != "stall":
            (worktree / f"{prefix}{attempt}.txt").write_text(f"{node_id} attempt {attempt}\n")
        if step == "crash":
            raise RuntimeError(f"{node_id} attempt {attempt} crashed")
        if step in {"exit", "stall"}:
            report = f"{node_id} attempt {attempt}: half done, out of turns."
            if step == "stall":
                report = "Recorded builder activity.\n" * 85 + report
            return ExecutionResult(
                success=True,
                output_lines=[report],
            )
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class EscalationPlannerAgent(ScriptedCloseSupport):
    """Submits one recovery plan for an exhausted task unit, as a planner would."""

    def __init__(self, action: str, guidance: str) -> None:
        super().__init__()
        self._action = action
        self._guidance = guidance
        self.prompts: list[str] = []

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("escalation-planner")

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
        self._bind_execution(context)
        self.prompts.append(context.prompt)
        await on_submit(
            {
                "outputs": {
                    "recovery_plan": {
                        "action": self._action,
                        "responsible_actor": "escalation_planner",
                        "graph_changes": [],
                        "reason": self._guidance,
                    }
                }
            }
        )
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )

    async def cancel(self) -> None:
        return None


def _two_step_unit_routine() -> RoutineConfig:
    def task(step: int) -> dict[str, object]:
        return {
            "id": f"task-{step}",
            "title": f"Step {step} work",
            "task_context": f"Produce the step {step} change.",
            "retry": {"max_attempts": 3},
            "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
            "verifier": {"rubric": [{"id": "req-1", "text": "Does it satisfy req-1?"}]},
        }

    return RoutineConfig.model_validate(
        {
            "id": "graph-runner-units",
            "name": "Graph Runner Units",
            "steps": [
                {"id": f"step-{step}", "title": f"Step {step}", "tasks": [task(step)]}
                for step in (1, 2)
            ],
        }
    )


class ContextWritingWorkerAgent(SubmitAgent):
    """Writes the files each node is scripted to write and records its prompts."""

    def __init__(self, writes: dict[str, dict[str, str]]) -> None:
        super().__init__()
        self._writes = writes
        self.prompts: dict[str, list[str]] = {}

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
        self._bind_execution(context)
        node_id = str(context.node_id)
        self.prompts.setdefault(node_id, []).append(context.prompt)
        for relative, text in self._writes.get(node_id, {}).items():
            path = Path(context.working_dir, relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


_CONTEXT_INTENT = "Players can pause the garden clock from the settings menu."


def _context_from_routine() -> RoutineConfig:
    """Step 1 writes an intent file; step 2's task text refers to it as context."""

    def task(step: int, extra: dict[str, object]) -> dict[str, object]:
        return {
            "id": f"task-{step}",
            "title": f"Step {step} work",
            "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
            "verifier": {"rubric": [{"id": "req-1", "text": "Does it satisfy req-1?"}]},
            **extra,
        }

    return RoutineConfig.model_validate(
        {
            "id": "graph-runner-context",
            "name": "Graph Runner Context",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [task(1, {"task_context": "Write docs/intent.md."})],
                },
                {
                    "id": "step-2",
                    "title": "Step 2",
                    "tasks": [
                        task(
                            2,
                            {
                                "task_context": "Build it.\n\nINTENT:\n{{context.intent}}",
                                "context_from": [{"artifact": "docs/intent.md", "as": "intent"}],
                            },
                        )
                    ],
                },
            ],
        }
    )


class ManyFilesWorkerAgent(SubmitAgent):
    """Writes many new files, past the old inline manifest and inventory ceilings."""

    def __init__(self, count: int) -> None:
        super().__init__()
        self._count = count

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
        generated = Path(context.working_dir) / "generated"
        generated.mkdir(exist_ok=True)
        for index in range(self._count):
            (generated / f"file-{index:04d}.txt").write_text(f"{index}\n")
        return await super().execute(
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )


class SequencedGradingAgent(ScriptedCloseSupport):
    """Grades each verification with the next scripted grade and records its prompt."""

    def __init__(self, grades: list[str]) -> None:
        super().__init__()
        self._grades = list(grades)
        self.prompts: list[str] = []

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("sequenced-grader")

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
        self._bind_execution(context)
        self.prompts.append(context.prompt)
        if on_grade is not None:
            await on_grade("req-1", self._grades.pop(0), "scripted review")
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )

    async def cancel(self) -> None:
        return None


class BlockingSubmitAgent(ScriptedCloseSupport):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.fail_after_release = False

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("blocking")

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
        self._bind_execution(context)
        self.started.set()
        await self.release.wait()
        if self.fail_after_release:
            raise RuntimeError("scripted runner terminated before submission")
        await on_submit()
        return ExecutionResult(success=True)

    async def cancel(self) -> None:
        self.release.set()


class CancellationMutatingAgent(ScriptedCloseSupport):
    """Keeps ownership until the test permits cancellation to finish."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.cancellation_started = asyncio.Event()
        self.finish_cancellation = asyncio.Event()

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("cancel-mutating")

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
        self._bind_execution(context)
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            Path(context.working_dir, "README.md").write_text("mutation during cancellation\n")
            self.cancellation_started.set()
            await self.finish_cancellation.wait()
            raise

        raise AssertionError("cancellation-mutating runner unexpectedly completed")

    async def cancel(self) -> None:
        return None


class RaisingAgent(ScriptedCloseSupport):
    def __init__(self) -> None:
        super().__init__()

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("raising")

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
        self._bind_execution(context)
        Path(context.working_dir, "README.md").write_text("changed by raising runner\n")
        raise RuntimeError("runner exploded")

    async def cancel(self) -> None:
        return None


class UnavailableRunnerAgent(RaisingAgent):
    """Models a Codex transport failure after its diagnostic has been scrubbed."""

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
        del (
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )
        raise AgentNotAvailableError(
            "codex_server",
            "codex app-server process terminated unexpectedly; pid=4242; "
            "exit_code=17; thread_id=thr_test; last_rpc=turn/start id=3; "
            "stderr_tail=<CODEX_HOME>/auth.json api_key=<redacted>",
        )


class MutatingNoSubmitAgent(ScriptedCloseSupport):
    def __init__(self) -> None:
        super().__init__()

    @property
    def info(self) -> AgentRunnerInfo:
        return _scripted_runner_info("mutating")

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
        self._bind_execution(context)
        Path(context.working_dir, "README.md").write_text("changed by managed runner\n")
        return ExecutionResult(success=True)

    async def cancel(self) -> None:
        return None


class SubmitThenFailAgent(SubmitAgent):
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
        self._bind_execution(context)
        Path(context.working_dir, "README.md").write_text("changed before failed result\n")
        await on_submit()
        return ExecutionResult(success=False)


class SubmitThenMutateBoundaryAgent(SubmitAgent):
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
        self._bind_execution(context)
        Path(context.working_dir, "README.md").write_text("changed before submission\n")
        await on_submit()
        Path(context.working_dir, "README.md").write_text("changed after submission\n")
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class StagedThenUnsuccessfulAgent(SubmitAgent):
    """Stages output, then waits before its unsuccessful exit is observable."""

    def __init__(self) -> None:
        self.staged = asyncio.Event()
        self.return_unsuccessfully = asyncio.Event()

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
        self._bind_execution(context)
        Path(context.working_dir, "README.md").write_text("changed before failed result\n")
        await on_submit()
        self.staged.set()
        await self.return_unsuccessfully.wait()
        return ExecutionResult(success=False)


class StagedThenSuccessfulAgent(SubmitAgent):
    """Stages output, then waits so the durable callback artifact can be faulted."""

    def __init__(self) -> None:
        self.staged = asyncio.Event()
        self.finish = asyncio.Event()

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match this staged scripted execution")
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="staged-test-turn",
            disposition="stop_sent",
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
        self._bind_execution(context)
        Path(context.working_dir, "README.md").write_text("changed before submission\n")
        await on_submit()
        self.staged.set()
        await self.finish.wait()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )


class IgnoredToUntrackedStagedAgent(SubmitAgent):
    def __init__(self) -> None:
        self.staged = asyncio.Event()
        self.finish = asyncio.Event()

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
        self._bind_execution(context)
        Path(context.working_dir, ".gitignore").write_text("")
        await on_submit()
        self.staged.set()
        await self.finish.wait()
        return ExecutionResult(success=False)


@pytest.fixture
async def file_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    engine = create_engine(tmp_path / "graph-runner.db")
    await init_db(engine)
    yield engine, create_session_factory(engine)
    await engine.dispose()


def _routine(*, max_attempts: int = 3, scan_budget: dict[str, int] | None = None) -> RoutineConfig:
    payload: dict[str, object] = {
        "id": "graph-runner",
        "name": "Graph Runner",
        "steps": [
            {
                "id": "step-1",
                "title": "Step 1",
                "tasks": [
                    {
                        "id": "task-1",
                        "title": "Touch the repo",
                        "task_context": "Produce one implementation candidate.",
                        "retry": {"max_attempts": max_attempts},
                        "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
                        "verifier": {
                            "rubric": [
                                {
                                    "id": "req-1",
                                    "text": "Does the candidate satisfy req-1?",
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }
    if scan_budget is not None:
        payload["file_state_policy"] = {"scan_budget": scan_budget}
    return RoutineConfig.model_validate(payload)


def _cache_transition_routine(max_attempts: int) -> RoutineConfig:
    routine = _routine(max_attempts=max_attempts).model_dump(mode="json")
    routine["file_state_policy"] = {
        "declarations": [
            {
                "pattern": "custom-cache/**",
                "classification": "tool_cache",
                "source_kinds": ["ignored", "untracked"],
            }
        ]
    }
    return RoutineConfig.model_validate(routine)


def _parallel_artifact_routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "graph-parallel-artifacts",
            "name": "Graph Parallel Artifacts",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "docs",
                            "title": "Docs artifact",
                            "task_context": "Write docs/out.txt only.",
                            "artifacts": [{"path": "docs/out.txt"}],
                        },
                        {
                            "id": "tests",
                            "title": "Tests artifact",
                            "task_context": "Write tests/out.txt only.",
                            "artifacts": [{"path": "tests/out.txt"}],
                        },
                    ],
                }
            ],
        }
    )


def _create_repo(path: Path) -> None:
    """Create the one immutable repository template for this test module."""
    path.mkdir()
    (path / "README.md").write_text("# tmp repo\n")
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "add", "README.md"], cwd=path, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path: Path) -> None:
    """Create an independent repository for integration modules importing this helper."""
    _create_repo(path)


@pytest.fixture(scope="module")
def runner_repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One read-only Git seed, copied into each independently-owned test repo."""
    template = tmp_path_factory.mktemp("graph_runner_e2e_repo") / "repo"
    _create_repo(template)
    return template


def _copy_repo(template: Path, path: Path) -> None:
    """Create an isolated working repository without repeating Git setup."""
    shutil.copytree(template, path)


def test_runner_repo_template_copies_are_isolated(
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """A test's Git mutation must never flow back into the shared seed."""
    repo = tmp_path / "isolated-repo"
    _copy_repo(runner_repo_template, repo)

    (repo / "README.md").write_text("# changed\n")

    assert (runner_repo_template / "README.md").read_text() == "# tmp repo\n"
    assert (
        subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=runner_repo_template,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        == ""
    )


async def _read_events(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
):
    async with session_factory() as session:
        return await GraphEventStore(session).read_run(run_id)


async def _read_staged_output_records(
    event: EventEnvelope,
    artifact_store: FilesystemArtifactStore,
) -> list[dict[str, object]]:
    """Resolve a new staged callback through its public content-addressed store."""
    assert "payload" not in event.payload
    ref = StoredArtifactRef.model_validate(event.payload["payload_ref"])
    content = await artifact_store.read(ref)
    payload = json.loads(content.decode("utf-8"))
    assert isinstance(payload, dict)
    records = payload.get("output_records")
    assert isinstance(records, list)
    assert all(isinstance(record, dict) for record in records)
    return [cast(dict[str, object], record) for record in records]


async def _read_outbox_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[GraphOutboxModel]:
    async with session_factory() as session:
        result = await session.execute(
            select(GraphOutboxModel).order_by(GraphOutboxModel.outbox_id)
        )
        return list(result.scalars())


async def _seed_active_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    clock: FixedClock,
    ids: SequentialIds,
    routine: RoutineConfig | None = None,
    *,
    task_units: bool = False,
) -> GraphController:
    await seed_run(
        session_factory,
        routine or _routine(),
        run_id=run_id,
        clock=clock,
        id_gen=ids,
        task_units=task_units,
    )
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    position = await controller.current_position(run_id)
    accepted = await controller.handle_command(run_id, position, "accept_run")
    await controller.handle_command(run_id, accepted.projection_position, "start")
    return controller


async def _schedule_dispatch_and_wait(
    controller: GraphController,
    dispatcher: OutboxDispatcher,
    executor: GraphDispatchExecutor,
    run_id: str,
) -> None:
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await executor.wait_for_all()


@pytest.mark.asyncio
async def test_graph_runner_builder_verifier_pass_accepts_task(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-pass"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-pass"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": ResidueSubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    assert project_task_states(events) == {task_region_id("step-1", "task-1"): "accepted"}
    residue_report = project_residue_report(events)
    assert residue_report["real-run-residue.txt"][0]["classification"] == "unknown_untracked"
    execution_ids = {
        str(event.payload["execution_id"])
        for event in events
        if event.event_type == "runner_baseline_recorded"
    }
    assert len(execution_ids) == 2
    for execution_id in execution_ids:
        baseline_event = next(
            event
            for event in events
            if event.event_type == "runner_baseline_recorded"
            and event.payload.get("execution_id") == execution_id
        )
        lease_id = str(baseline_event.payload["lease_id"])
        execution_events = [
            event
            for event in events
            if event.payload.get("execution_id") == execution_id
            or (event.event_type == "lease_released" and event.payload.get("lease_id") == lease_id)
        ]
        event_types = [event.event_type for event in execution_events]
        assert event_types.count("runner_submission_staged") == 1
        assert event_types.count("runner_completion_witnessed") == 1
        assert event_types.count("runner_execution_finalized") == 1
        assert event_types.count("callback_accepted") == 1
        assert event_types.count("lease_released") == 1
        assert not {
            "runner_recovery_requested",
            "runner_recovery_completed",
            "runtime_retry_scheduled",
            "agent_died",
        }.intersection(event_types)
        positions = {
            event.event_type: event.position
            for event in execution_events
            if event.event_type
            in {
                "runner_submission_staged",
                "runner_completion_witnessed",
                "runner_execution_finalized",
                "callback_accepted",
                "lease_released",
            }
        }
        assert (
            positions["runner_submission_staged"]
            < positions["runner_completion_witnessed"]
            < positions["runner_execution_finalized"]
            < positions["callback_accepted"]
            < positions["lease_released"]
        )


@pytest.mark.asyncio
async def test_duplicate_runner_callback_reads_back_finalized_acknowledgement(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """A retained production callback reports temporal truth across finalization."""
    _, session_factory = file_db
    repo = tmp_path / "repo-submit-ack-readback"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-submit-ack-readback"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = RetainedAcknowledgementSubmitAgent()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    assert [item.disposition for item in agent.acknowledgements] == ["durably_staged"]
    assert "not yet accepted" in agent.acknowledgements[0].message
    assert agent.execution_id is not None
    attempt = execution_attempts_view(await controller.read_projection(run_id))[agent.execution_id]
    fresh_context = await executor._reattached_execution_context(run_id, attempt)
    final_acknowledgement = await executor._read_submission_acknowledgement(fresh_context)
    assert final_acknowledgement is not None
    assert final_acknowledgement.disposition == "finalized_accepted"
    assert final_acknowledgement.execution_id == agent.acknowledgements[0].execution_id
    assert final_acknowledgement.graph_position is not None

    events = await _read_events(session_factory, run_id)
    execution_id = final_acknowledgement.execution_id
    staged = next(
        event
        for event in events
        if event.event_type == "runner_submission_staged"
        and event.payload.get("execution_id") == execution_id
    )
    finalized = next(
        event
        for event in events
        if event.event_type == "runner_execution_finalized"
        and event.payload.get("execution_id") == execution_id
    )
    assert staged.payload["disposition"] == "durably_staged"
    assert finalized.payload["disposition"] == "finalized_accepted"
    projection = await controller.read_projection(run_id)
    attempt = execution_attempts_view(projection)[str(execution_id)]
    assert attempt.completion_disposition == "finalized_accepted"


@pytest.mark.asyncio
async def test_exact_receipt_retry_after_close_deadline_does_not_redeliver_stop(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-expired-receipt-retry"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    run_id = "graph-runner-expired-receipt-retry"
    controller = await _seed_active_run(session_factory, run_id, clock, SequentialIds())
    agent = ExpiredReceiptRetryAgent(clock)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-expired-retry"),
        utcnow=clock.now,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    assert [receipt.disposition for receipt in agent.receipts] == [
        "durably_staged",
        "durably_staged",
    ]
    assert agent.close_calls == 1
    events = await _read_events(session_factory, run_id)
    assert sum(event.event_type == "runner_submission_staged" for event in events) == 1
    assert sum(event.event_type == "runner_completion_witnessed" for event in events) == 1


@pytest.mark.asyncio
async def test_concurrent_exact_receipt_after_stage_commit_does_not_redeliver_stop(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-concurrent-receipt-retry"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    run_id = "graph-runner-concurrent-receipt-retry"
    controller = await _seed_active_run(session_factory, run_id, clock, SequentialIds())
    agent = ConcurrentReceiptRetryAgent()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-concurrent-retry"),
        utcnow=clock.now,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    assert [receipt.disposition for receipt in agent.receipts] == ["durably_staged"] * 3
    assert all(receipt.execution_id == agent.execution_id for receipt in agent.receipts)
    assert agent.close_calls == 1
    events = await _read_events(session_factory, run_id)
    assert sum(event.event_type == "runner_submission_staged" for event in events) == 1
    assert sum(event.event_type == "runner_close_requested" for event in events) == 1


@pytest.mark.asyncio
async def test_parallel_worker_start_acknowledgements_retry_stale_positions(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-parallel-start"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-parallel-start"
    controller = await _seed_active_run(
        session_factory,
        run_id,
        clock,
        ids,
        routine=_parallel_artifact_routine(),
    )
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitAgent()}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 2, "base_snapshot_id": "snapshot-parallel"},
    )
    await dispatcher.dispatch_pending()
    await executor.wait_for_all()

    events = await _read_events(session_factory, run_id)
    lease_grants = [event for event in events if event.event_type == "lease_granted"]
    assert [event.payload["node_id"] for event in lease_grants] == [
        "worker-step-1-docs",
        "worker-step-1-tests",
    ]
    assert not any(event.event_type == "agent_died" for event in events)
    assert len([event for event in events if event.event_type == "callback_accepted"]) == 2


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_runner_verifier_fail_needs_revision(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-fail"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-fail"
    controller = await _seed_active_run(session_factory, run_id, clock, ids, task_units=False)
    planner = RecordingPlannerAgent()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("C"), "planner": planner}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    region_id = task_region_id("step-1", "task-1")
    assert project_task_states(events)[region_id] == "needs_revision"
    assert not planner.node_ids
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    events = await _read_events(session_factory, run_id)
    recovery_nodes = [
        str(event.payload["node_id"])
        for event in events
        if event.event_type == "node_created"
        and event.payload.get("recovery_reason") == "failed_verification"
    ]
    assert len(recovery_nodes) == 1
    assert planner.node_ids == recovery_nodes
    assert (
        node_states_view(await controller.read_projection(run_id))[recovery_nodes[0]] == "completed"
    )


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_runner_dispatches_the_controller_recovery_planner(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Run f6a543f9, defect 1: the controller's gap planner reaches its runner.

    It used to fail at dispatch with "decision target does not declare its
    canonical routine snapshot input", which paused the run on a failed node.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-recovery-planner"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-recovery-planner"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    planner = RecordingPlannerAgent()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("C"), "planner": planner}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(3):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    recovery = [
        str(event.payload["node_id"])
        for event in events
        if event.event_type == "node_created"
        and event.payload.get("recovery_reason") == "failed_verification"
    ]
    assert len(recovery) == 1
    assert planner.node_ids == recovery
    assert not [
        event.payload
        for event in events
        if event.event_type in {"lease_revoked", "node_state_changed"}
        and event.payload.get("node_id") == recovery[0]
        and (
            event.payload.get("trigger") == "dispatch_failed"
            or "routine snapshot" in str(event.payload.get("reason", ""))
        )
    ]
    states = node_states_view(await controller.read_projection(run_id))
    assert states[recovery[0]] == "completed"


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_runner_unit_revises_failed_candidate_in_place(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """A failed verdict reopens the same builder on its own work, not a rollback."""
    _, session_factory = file_db
    repo = tmp_path / "repo-unit-revision"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-unit-revision"
    controller = await _seed_active_run(session_factory, run_id, clock, ids, task_units=True)
    worker = RevisingWorkerAgent()
    verifier = SequencedGradingAgent(["C", "A"])
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": worker, "verifier": verifier}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(4):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    region_id = task_region_id("step-1", "task-1")
    unit = task_units_view(await controller.read_projection(run_id))[region_id]
    assert (unit.unit.status, unit.unit.revision, unit.unit.accepted_candidate_id) == (
        "closed",
        2,
        "candidate-step-1-task-1-2",
    )
    assert unit.task_state == "accepted"
    assert worker.files_at_start == [[], ["attempt-1.txt"]]
    projection = await controller.read_projection(run_id)
    worker_file_states = sorted(
        (
            record
            for record in file_state_records_view(projection).values()
            if record.producer_node_id == "worker-step-1-task-1"
        ),
        key=lambda record: record.graph_position or 0,
    )
    # Revision 2's recorded lineage starts from candidate 1, not the run baseline.
    first, second = worker_file_states
    assert second.base_snapshot_id == first.snapshot_id
    assert "revision:" not in worker.prompts[0]
    assert "revision: attempt 2 of 3." in worker.prompts[1]
    assert "Revision 2 of 3" not in verifier.prompts[0]
    assert "Revision 2 of 3: the previous candidate" in verifier.prompts[1]
    events = await _read_events(session_factory, run_id)
    assert not [
        event
        for event in events
        if event.event_type == "node_created" and event.payload.get("kind") == "planner"
    ]


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_runner_unit_run_survives_a_failed_verdict_and_an_incomplete_exit(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """The f6a543f9 shape completes after a failed review and two builder hand-backs.

    Only the failed review spends a revision. Both builders continue on their
    saved work and the downstream verifier sees a single submitted candidate.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-unit-shape"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-unit-shape"
    controller = await _seed_active_run(
        session_factory, run_id, clock, ids, _two_step_unit_routine(), task_units=True
    )
    step_one, step_two = "worker-step-1-task-1", "worker-step-2-task-2"
    worker = ScriptedUnitWorkerAgent(
        {step_one: ["submit", "submit"], step_two: ["exit", "exit", "submit"]}
    )
    verifier = SequencedGradingAgent(["C", "A", "A"])
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": worker, "verifier": verifier}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(8):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    assert set(project_task_states(events).values()) == {"accepted"}
    units = task_units_view(await controller.read_projection(run_id))
    assert sorted((facts.unit.status, facts.unit.revision) for facts in units.values()) == [
        ("closed", 1),
        ("closed", 2),
    ]
    assert worker.files_at_start[step_one] == [[], [f"{step_one}-attempt-1.txt"]]
    assert worker.files_at_start[step_two] == [
        [],
        [f"{step_two}-attempt-1.txt"],
        [f"{step_two}-attempt-1.txt", f"{step_two}-attempt-2.txt"],
    ]
    retry_prompt = worker.prompts[step_two][1]
    assert "ended without submitting" in retry_prompt
    assert "half done, out of turns." in retry_prompt
    assert [
        event.payload["candidate_id"]
        for event in events
        if event.event_type == "output_record_accepted"
        and event.payload.get("producer_node_id") == step_two
        and event.payload.get("record_type") == "candidate"
    ] == ["candidate-step-2-task-2-1"]
    assert len(verifier.prompts) == 3
    event_types = [event.event_type for event in events]
    assert "runner_recovery_requested" not in event_types
    checkpoints = [
        event.payload for event in events if event.event_type == "task_builder_checkpointed"
    ]
    assert [(event["revision"], event["changed_path_count"]) for event in checkpoints] == [
        (1, 1),
        (1, 1),
    ]
    assert not [
        event
        for event in events
        if event.event_type == "node_created" and event.payload.get("kind") == "planner"
    ]


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_builder_stall_holds_the_worktree_and_resumes_the_same_review_revision(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    engine, sessions = file_db
    repo = tmp_path / "repo-stalled-builder"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    routine = _two_step_unit_routine()
    first, second = routine.steps
    first = first.model_copy(update={"tasks": [*first.tasks, *second.tasks]})
    routine = routine.model_copy(update={"steps": [first]})
    run_id = "stalled-builder"
    controller = await _seed_active_run(
        sessions, run_id, clock, SequentialIds(), routine, task_units=True
    )
    builder = "worker-step-1-task-1"
    sibling = "worker-step-1-task-2"
    worker = ScriptedUnitWorkerAgent(
        {builder: ["exit", "stall", "exit", "stall", "submit"], sibling: ["submit"]}
    )
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": worker, "verifier": SequencedGradingAgent(["A", "A"])}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)

    for _ in range(2):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    projection = await controller.read_projection(run_id)
    assert worker.attempts == {builder: 2}
    assert node_states_view(projection)[builder] == "planned"
    assert not accepted_output_records_by_node_port_view(projection).get(builder)

    for _ in range(3):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    projection = await controller.read_projection(run_id)
    states = node_states_view(projection)
    assert states[builder] == "suspended"
    assert worker.attempts == {builder: 4}
    assert not accepted_output_records_by_node_port_view(projection).get(builder)
    blocked = project_graph_outcome(
        run_id, project_graph_projection_snapshot([], projection=projection)
    ).blocked_reason
    assert blocked == (
        f"task_builder_paused: {builder} "
        "(Builder ended without submitting. Work was saved in a checkpoint.)"
    )
    for command in ("pause", "pause"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)

    run = create_run_from_routine(routine, repo_name=repo.name, source_branch="main")
    run.id = run_id
    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    async with sessions() as session:
        await persist_run_fixture(session, run)
        await session.commit()
    assert engine.url.database is not None
    app = create_app(db_path=engine.url.database)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/runs/{run_id}")
            assert response.status_code == 200, response.text
            body = response.json()
            builder_task, sibling_task = body["steps"][0]["tasks"]
            assert body["status"] == "paused"
            assert "resume" in body["available_actions"]
            assert builder_task["status"] == "paused"
            assert builder_task["pending_action_type"] is None
            assert sibling_task["status"] == "pending"
            pending = await client.get(f"/api/runs/{run_id}/pending-actions")
            assert pending.status_code == 200 and pending.json() == []
    finally:
        await app.state.engine.dispose()

    for command in ("resume", "resume"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)
    for _ in range(5):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    projection = await controller.read_projection(run_id)
    facts = task_units_view(projection)[task_region_id("step-1", "task-1")]
    assert (facts.unit.status, facts.unit.revision) == ("closed", 1)
    assert "then call submit before ending" in worker.prompts[builder][0]
    assert "pick up the next unfinished action" in worker.prompts[builder][2]
    assert "attempt 2: half done, out of turns." in worker.prompts[builder][2]
    assert worker.files_at_start[builder][-1] == [
        f"{builder}-attempt-1.txt",
        f"{builder}-attempt-3.txt",
    ]
    assert worker.attempts[sibling] == 1
    assert [
        (item.revision, item.changed_path_count, item.paused)
        for item in facts.unit.builder_checkpoints
    ] == [(1, 1, False), (1, 0, False), (1, 1, False), (1, 0, True)]


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_graph_runner_renders_task_context_from_an_earlier_step_file(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Defect 4: `{{context.intent}}` reaches the worker and verifier as the file's text."""
    _, session_factory = file_db
    repo = tmp_path / "repo-context"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-context"
    controller = await _seed_active_run(
        session_factory, run_id, clock, ids, _context_from_routine()
    )
    step_one, step_two = "worker-step-1-task-1", "worker-step-2-task-2"
    worker = ContextWritingWorkerAgent(
        {step_one: {"docs/intent.md": _CONTEXT_INTENT}, step_two: {"feature.txt": "done\n"}}
    )
    verifier = SequencedGradingAgent(["A", "A"])
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": worker, "verifier": verifier}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(6):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    assert set(project_task_states(events).values()) == {"accepted"}
    worker_prompt = worker.prompts[step_two][0]
    assert f"INTENT:\n{_CONTEXT_INTENT}" in worker_prompt
    assert "{{context." not in worker_prompt
    step_two_review = verifier.prompts[1]
    assert f"INTENT:\n{_CONTEXT_INTENT}" in step_two_review
    assert "{{context." not in step_two_review


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_runner_restores_frozen_context_alias_for_every_task_phase(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "repo-frozen-context"
    _copy_repo(runner_repo_template, repo)
    intent = "Preserve the accepted requirement during recovery."
    path = repo / "docs" / "changes" / "scope.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"## Intent\n{intent}\n## Other\nOutside the requested section.\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Add context source"], cwd=repo, check=True)

    frozen = _routine(max_attempts=1).model_dump(mode="json", by_alias=True)
    task = frozen["steps"][0]["tasks"][0]
    task["task_context"] = "INTENT:\n{{context.saved_intent}}"
    task["context_from"] = [{"artifact": "docs/{{feature}}/scope.md", "section": "Intent"}]
    compiled_without_alias = RoutineConfig.model_validate(frozen)
    # The old compile had already lost the name, while run creation retained
    # the exact project-routine response used as its starting template.
    task["context_from"][0]["as_name"] = "saved_intent"
    config = {"feature": "changes", "task_units": True}
    run = create_run_from_routine(
        compiled_without_alias, repo_name=repo.name, source_branch="main", config=config
    )
    run.routine_embedded = frozen
    clock, ids = FixedClock(), SequentialIds()
    run_id = run.id
    async with sessions() as session:
        await persist_run_fixture(session, run)
        await session.commit()
    await seed_run(
        sessions,
        compiled_without_alias,
        run_id=run_id,
        clock=clock,
        id_gen=ids,
        run_config=config,
        task_units=True,
    )
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(
        run_id, await controller.current_position(run_id), "accept_run"
    )
    await controller.handle_command(run_id, accepted.projection_position, "start")

    builder = "worker-step-1-task-1"
    worker = ContextWritingWorkerAgent({builder: {"change.txt": "done\n"}})
    verifier = SequencedGradingAgent(["F"])
    escalation = EscalationPlannerAgent("pause", "Wait for operator review.")
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": worker, "verifier": verifier, "oversight": escalation}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    for _ in range(5):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    assert len(worker.prompts[builder]) == len(verifier.prompts) == len(escalation.prompts) == 1
    for prompt in (worker.prompts[builder][0], verifier.prompts[0], escalation.prompts[0]):
        assert f"INTENT:\n{intent}" in prompt
        assert "{{context.saved_intent}}" not in prompt
        assert "Outside the requested section." not in prompt


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_graph_runner_accepts_grades_given_by_requirement_record_id(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Tier B (2026-12-02): a verifier graded `requirement-s-02-t-01-r1`.

    The kernel refused it as an unrepresented requirement and failed the node
    with no retry, stopping a units-off run. The id names one requirement, so
    it is graded as that requirement; the later of two grades stands.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-record-id-grade"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-record-id-grade"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgentByRecordId("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(3):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    assert set(project_task_states(events).values()) == {"accepted"}
    (report,) = [
        event.payload
        for event in events
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "verification_report"
    ]
    assert report["value"]["grades"] == [{"requirement_id": "req-1", "grade": "A"}]


def _ordinary_change() -> dict[str, str]:
    """About 8 KB of text in five files, the size of tier B's failed submissions."""
    code_line = 'def part_{0}(text: str) -> str:\n    return text.replace("\\t", " ")  # é\n'
    test_line = 'def test_part_{0}() -> None:\n    assert part_{0}("a\\tb") == "a b"\n\n'
    prose = 'The duration parser accepts “1h30m” and ISO 8601 "PT1H30M" forms.\n'
    return {
        "tidbits/durations.py": "".join(code_line.format(i) for i in range(36)),
        "tests/test_durations.py": "".join(test_line.format(i) for i in range(24)),
        "docs/durations/intent.md": prose * 30,
        "docs/durations/success-criteria.md": prose * 26,
        "docs/durations/plan.md": prose * 4,
    }


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_graph_runner_accepts_an_ordinary_few_file_change(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Tier B (2026-12-02): an 8 KB, five-file change outgrew the event envelope.

    The store copied each file-state record's body, candidate inspection
    included, into its nested `payload`, so a 17 KB inspection made a 36 KB
    event and every real implementation step crashed on submit.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-ordinary-change"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-ordinary-change"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    worker = ContextWritingWorkerAgent({"worker-step-1-task-1": _ordinary_change()})
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": worker, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(3):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    assert set(project_task_states(events).values()) == {"accepted"}
    (file_state,) = [
        event.payload
        for event in events
        if event.event_type == "file_state_accepted"
        and event.payload.get("producer_node_id") == "worker-step-1-task-1"
    ]
    inspection = next(
        value
        for key, value in file_state["git"]["diff_summary"].items()
        if not key.endswith("_sha256")
    )
    assert len([entry for entry in inspection["entries"] if entry["content_complete"]]) >= 4
    assert file_state["payload"]["file_state_value_owner"] == "event.payload"
    assert "git" not in file_state["payload"]


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_graph_runner_refuses_to_dispatch_without_a_required_context_file(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """A referenced required source that is missing fails dispatch and names the path."""
    _, session_factory = file_db
    repo = tmp_path / "repo-context-missing"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-context-missing"
    controller = await _seed_active_run(
        session_factory, run_id, clock, ids, _context_from_routine()
    )
    worker = ContextWritingWorkerAgent({})
    verifier = SequencedGradingAgent(["A"])
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": worker, "verifier": verifier}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(4):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    assert list(worker.prompts) == ["worker-step-1-task-1"]
    events = await _read_events(session_factory, run_id)
    reasons = [
        str(event.payload.get("reason"))
        for event in events
        if event.payload.get("node_id") == "worker-step-2-task-2"
    ]
    assert any(
        "required context source 'intent' was not found in the worktree: docs/intent.md" in reason
        for reason in reasons
    ), reasons


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_graph_runner_unit_crash_budget_resets_on_each_revision(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Two crashes in each of two revisions fit a crash budget of three.

    Revisions and crashes are separate budgets: the second revision's crashes
    must not be counted against the first's.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-unit-crash-budget"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-unit-crash-budget"
    controller = await _seed_active_run(session_factory, run_id, clock, ids, task_units=True)
    builder = "worker-step-1-task-1"
    worker = ScriptedUnitWorkerAgent(
        {builder: ["crash", "crash", "submit", "crash", "crash", "submit"]}
    )
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": worker, "verifier": SequencedGradingAgent(["C", "A"])}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(16):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    unit = task_units_view(await controller.read_projection(run_id))[
        task_region_id("step-1", "task-1")
    ]
    assert (unit.unit.status, unit.unit.revision) == ("closed", 2)
    assert worker.attempts[builder] == 6


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_runner_escalation_planner_grants_a_guided_attempt(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """An exhausted unit goes to its escalation planner before the operator.

    The planner, built from the contract registry with its routine snapshot
    bound, dispatches through production; its retry grants two more attempts
    and its guidance reaches the builder, which then passes.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-unit-escalation"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-unit-escalation"
    controller = await _seed_active_run(
        session_factory, run_id, clock, ids, _routine(max_attempts=1), task_units=True
    )
    builder = "worker-step-1-task-1"
    worker = ScriptedUnitWorkerAgent({builder: ["submit", "submit"]})
    planner = EscalationPlannerAgent("retry", "Write the missing test before the feature.")
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory(
            {
                "worker": worker,
                "verifier": SequencedGradingAgent(["C", "A"]),
                "oversight": planner,
            }
        ),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    for _ in range(8):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    unit = task_units_view(await controller.read_projection(run_id))[
        task_region_id("step-1", "task-1")
    ]
    assert (unit.unit.status, unit.unit.revision, unit.unit.revision_budget) == ("closed", 2, 3)
    assert [directive.source for directive in unit.unit.directives] == ["escalation_planner"]
    assert len(planner.prompts) == 1
    assert "Attempts used: 1 of 1." in planner.prompts[0]
    # Workers open with the Builder's system prompt; the escalation planner,
    # whose job is to decide the unit's next step, must not.
    assert worker.prompts[builder][0].startswith("You are a Builder agent.")
    assert planner.prompts[0].startswith("A task used all of its attempts")
    assert "Write the missing test before the feature." in worker.prompts[builder][1]


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(240)
async def test_graph_runner_accepts_a_change_of_two_hundred_files(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """A change past the old ~150-path ceiling stages, finalizes and is accepted.

    Run f6a543f9's builder changed 311 files. Inline manifests and file-state
    inventories exceeded the 32 KiB event envelope, so the builder could not
    finalize and was left running.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-many-files"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-many-files"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": ManyFilesWorkerAgent(200), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events = await _read_events(session_factory, run_id)
    assert project_task_states(events) == {task_region_id("step-1", "task-1"): "accepted"}
    event_types = [event.event_type for event in events]
    assert "runner_boundary_manifest_recorded" in event_types
    assert "file_state_paths_recorded" in event_types
    assert "runner_recovery_requested" not in event_types
    assert max(len(event.model_dump_json().encode()) for event in events) <= 32 * 1024


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_runner_crash_during_a_revision_keeps_the_previous_candidate(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """A crash in revision 2 recovers to that execution's start, which holds candidate 1.

    The retry continues the revision (same candidate id, same findings) and sees
    the crash as this revision's prior failure.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-unit-revision-crash"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-unit-revision-crash"
    controller = await _seed_active_run(session_factory, run_id, clock, ids, task_units=True)
    worker = RevisingWorkerAgent(crash_on_attempts=frozenset({2}))
    verifier = SequencedGradingAgent(["C", "A"])
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": worker, "verifier": verifier}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    # worker, verifier (fails), worker crashes, recovery, worker retry, verifier (passes)
    for _ in range(6):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    unit = task_units_view(await controller.read_projection(run_id))[
        task_region_id("step-1", "task-1")
    ]
    assert (unit.unit.status, unit.unit.revision) == ("closed", 2)
    assert worker.files_at_start == [[], ["attempt-1.txt"], ["attempt-1.txt"]]
    assert "prior_attempt_failure" not in worker.prompts[1]
    assert "runner crashed during attempt 2" in worker.prompts[2]
    assert "revision: attempt 2 of 3." in worker.prompts[2]


@pytest.mark.asyncio
async def test_graph_runner_restart_quiesces_live_builder_before_recovery(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-restart-live-owner"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-restart-live-owner"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = CancellationMutatingAgent()
    registry = RunnerOwnedProcessRegistry()
    running: dict[str, asyncio.Task[None]] = {}
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        running_executions=running,
        process_registry=registry,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(agent.started.wait(), timeout=2)
    owner_task = next(iter(running.values()))
    restarted_controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    restarted_executor = GraphDispatchExecutor(
        session_factory,
        restarted_controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=registry,
    )
    restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, clock)
    try:
        report = await recover(session_factory, restarted_dispatcher, run_id=run_id)
        reconciliation = asyncio.create_task(
            reconcile_runtime(
                restarted_controller,
                restarted_executor,
                report,
                restarted_dispatcher,
            )
        )
        await asyncio.wait_for(agent.cancellation_started.wait(), timeout=2)
        assert not reconciliation.done()
        assert (repo / "README.md").read_text() == "mutation during cancellation\n"
        events_while_owner_live = await _read_events(session_factory, run_id)
        assert not any(
            event.event_type == "runner_recovery_completed" for event in events_while_owner_live
        )

        agent.finish_cancellation.set()
        await asyncio.wait_for(reconciliation, timeout=2)
        await asyncio.wait_for(asyncio.gather(owner_task, return_exceptions=True), timeout=2)
        events = await _read_events(session_factory, run_id)
        assert any(
            event.event_type == "runner_recovery_requested"
            and event.payload.get("reason") == "runner_died"
            for event in events
        )
        assert any(event.event_type == "runner_recovery_completed" for event in events)
        assert (repo / "README.md").read_text() == "# tmp repo\n"
        await asyncio.sleep(0.05)
        assert (repo / "README.md").read_text() == "# tmp repo\n"
        await _schedule_dispatch_and_wait(
            restarted_controller,
            restarted_dispatcher,
            restarted_executor,
            run_id,
        )
        await _schedule_dispatch_and_wait(
            restarted_controller,
            restarted_dispatcher,
            restarted_executor,
            run_id,
        )

        events = await _read_events(session_factory, run_id)
        assert project_task_states(events) == {task_region_id("step-1", "task-1"): "accepted"}
    finally:
        agent.finish_cancellation.set()
        if not owner_task.done():
            owner_task.cancel()
        await asyncio.gather(owner_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_graph_runner_restart_marks_missing_builder_dead_and_redispatches(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-dead"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-dead"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    builder = BlockingSubmitAgent()
    builder.fail_after_release = True
    running: dict[str, asyncio.Task[None]] = {}
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": builder, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        running_executions=running,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(builder.started.wait(), timeout=2)
    builder.release.set()
    await executor.wait_for_all()
    try:
        restarted_controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
        restarted_executor = GraphDispatchExecutor(
            session_factory,
            restarted_controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, clock)
        report = await recover(session_factory, restarted_dispatcher, run_id=run_id)
        await reconcile_runtime(
            restarted_controller, restarted_executor, report, restarted_dispatcher
        )

        recovered_events = await _read_events(session_factory, run_id)
        assert any(
            event.event_type == "runner_recovery_requested"
            and event.payload.get("reason") == "runner_died"
            for event in recovered_events
        )
        assert any(event.event_type == "runner_recovery_completed" for event in recovered_events)

        await _schedule_dispatch_and_wait(
            restarted_controller,
            restarted_dispatcher,
            restarted_executor,
            run_id,
        )
        await _schedule_dispatch_and_wait(
            restarted_controller,
            restarted_dispatcher,
            restarted_executor,
            run_id,
        )

        events = await _read_events(session_factory, run_id)
        assert project_task_states(events) == {task_region_id("step-1", "task-1"): "accepted"}
        assert not any(event.event_type == "agent_died" for event in events)
    finally:
        await executor.wait_for_all()


@pytest.mark.asyncio
async def test_reconcile_runtime_preserves_currently_redispatched_agent(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Recovery must not quiesce work it just dispatched on the new executor."""
    _, session_factory = file_db
    repo = tmp_path / "repo-current-redispatch"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-current-redispatch"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = BlockingSubmitAgent()
    registry = RunnerOwnedProcessRegistry()
    running: dict[str, asyncio.Task[None]] = {}
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        running_executions=running,
        process_registry=registry,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending(run_id=run_id)
    await asyncio.wait_for(agent.started.wait(), timeout=2)
    execution_task = next(iter(running.values()))
    try:
        report = await recover(session_factory, dispatcher, run_id=run_id)
        await asyncio.wait_for(
            reconcile_runtime(controller, executor, report, dispatcher),
            timeout=2,
        )

        assert not execution_task.done()
        events = await _read_events(session_factory, run_id)
        assert not any(event.event_type == "runner_recovery_requested" for event in events)
    finally:
        agent.release.set()
        await executor.wait_for_all()


@pytest.mark.asyncio
async def test_runner_refusal_quiesces_mutating_owner_before_recovery(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Recovery cannot restore while a refused live owner can still mutate."""
    _, session_factory = file_db
    repo = tmp_path / "repo-refusal-quiescence"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-refusal-quiescence"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = CancellationMutatingAgent()
    registry = RunnerOwnedProcessRegistry()
    running: dict[str, asyncio.Task[None]] = {}
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        running_executions=running,
        process_registry=registry,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(agent.started.wait(), timeout=2)
    old_task = next(iter(running.values()))
    restarted_controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    restarted_executor = GraphDispatchExecutor(
        session_factory,
        restarted_controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=registry,
    )
    restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, clock)
    try:
        report = await recover(session_factory, restarted_dispatcher, run_id=run_id)
        reconciliation = asyncio.create_task(
            reconcile_runtime(
                restarted_controller,
                restarted_executor,
                report,
                restarted_dispatcher,
            )
        )
        await asyncio.wait_for(agent.cancellation_started.wait(), timeout=2)
        assert not reconciliation.done()
        assert (repo / "README.md").read_text() == "mutation during cancellation\n"
        events_while_owner_live = await _read_events(session_factory, run_id)
        assert not any(
            event.event_type == "runner_recovery_requested" for event in events_while_owner_live
        )

        agent.finish_cancellation.set()
        await asyncio.wait_for(reconciliation, timeout=2)
        assert old_task.done()

        events = await _read_events(session_factory, run_id)
        assert any(
            event.event_type == "runner_recovery_requested"
            and event.payload.get("reason") == "runner_died"
            for event in events
        )
        assert any(event.event_type == "runner_recovery_completed" for event in events)
        assert (repo / "README.md").read_text() == "# tmp repo\n"
        await _schedule_dispatch_and_wait(
            restarted_controller, restarted_dispatcher, restarted_executor, run_id
        )
        await _schedule_dispatch_and_wait(
            restarted_controller, restarted_dispatcher, restarted_executor, run_id
        )
        assert project_task_states(await _read_events(session_factory, run_id)) == {
            task_region_id("step-1", "task-1"): "accepted"
        }
    finally:
        agent.finish_cancellation.set()
        if not old_task.done():
            old_task.cancel()
        await asyncio.gather(old_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_reconcile_runtime_skips_lease_already_recovered_by_another_driver(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-reconcile-stale"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-reconcile-stale"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    projection = await controller.read_projection(run_id)
    active_lease = next(
        iter((lease for lease in leases_view(projection).values() if lease.state == "active"))
    )
    stale_lease = {
        "run_id": run_id,
        "lease_id": active_lease.lease_id,
        "node_id": active_lease.node_id,
        "generation": active_lease.generation,
        "execution_id": active_lease.execution_id,
        "classification": "awaiting_start_ack",
    }

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "agent_died",
        {
            "lease_id": str(stale_lease["lease_id"]),
            "execution_id": str(stale_lease["execution_id"]),
            "reason": "other_driver_already_reconciled",
        },
    )

    stale_report = RecoveryReport(
        redispatched=[],
        pending_cleanups=[],
        awaiting_start_ack=[stale_lease],
        awaiting_callback=[],
    )
    await reconcile_runtime(controller, executor, stale_report)

    events = await _read_events(session_factory, run_id)
    assert len([event for event in events if event.event_type == "agent_died"]) == 1
    assert not any(event.event_type == "command_rejected" for event in events)


@pytest.mark.asyncio
async def test_graph_runner_exception_requests_recovery_before_retry(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-raise"
    _copy_repo(runner_repo_template, repo)
    (repo / "unrelated-dirt.txt").write_text("preserve me\n")
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-raise"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    failing_executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": RaisingAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    failing_dispatcher = OutboxDispatcher(session_factory, failing_executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await failing_dispatcher.dispatch_pending()
    await failing_executor.wait_for_all()

    events_after_failure = await _read_events(session_factory, run_id)
    baselines = [
        event for event in events_after_failure if event.event_type == "runner_baseline_recorded"
    ]
    assert len(baselines) == 1
    execution_id = str(baselines[0].payload["execution_id"])
    recovery_requests = [
        event
        for event in events_after_failure
        if event.event_type == "runner_recovery_requested"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_requests) == 1
    recovery_request = recovery_requests[0]
    assert recovery_request.payload["reason"] == "runner_died"
    assert recovery_request.payload["error_detail"] == "runner exploded"
    assert not any(
        event.payload.get("execution_id") == execution_id
        and event.event_type
        in {
            "runner_submission_staged",
            "runner_execution_finalized",
            "callback_accepted",
            "agent_died",
        }
        for event in events_after_failure
    )
    projection_after_failure = await controller.read_projection(run_id)
    node_id = str(recovery_request.payload["node_id"])
    assert (
        accepted_output_records_by_node_port_view(projection_after_failure)
        .get(node_id, {})
        .get("candidate", [])
        == []
    )
    assert node_states_view(projection_after_failure).get(node_id) != "ready"

    recovery_rows = [
        row
        for row in await _read_outbox_rows(session_factory)
        if row.kind == "runner_recovery" and row.payload["execution_id"] == execution_id
    ]
    assert len(recovery_rows) == 1
    assert recovery_rows[0].status == "pending"
    assert (repo / "README.md").read_text() == "changed by raising runner\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"

    completed = await failing_dispatcher.dispatch_pending(
        run_id=run_id, allowed_kinds=frozenset({"runner_recovery"})
    )
    assert [item.kind for item in completed] == ["runner_recovery"]

    events = await _read_events(session_factory, run_id)
    completions = [
        event
        for event in events
        if event.event_type == "runner_recovery_completed"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(completions) == 1
    lease_revoked = next(
        event
        for event in events
        if event.event_type == "lease_revoked" and event.payload.get("execution_id") == execution_id
    )
    retry_scheduled = next(
        event
        for event in events
        if event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
    )
    retry_ready = next(
        event
        for event in events
        if event.event_type == "node_state_changed"
        and event.payload.get("node_id") == node_id
        and event.payload.get("new_state") == "ready"
        and event.payload.get("trigger") == "runner_recovery_completed_retry_scheduled"
    )
    assert (
        completions[0].position
        < lease_revoked.position
        < retry_scheduled.position
        < retry_ready.position
    )
    assert (repo / "README.md").read_text() == "# tmp repo\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"
    projection_after_recovery = await controller.read_projection(run_id)
    assert not any(
        lease.execution_id == execution_id
        for lease in (
            lease
            for lease in leases_view(projection_after_recovery).values()
            if lease.state == "active"
        )
    )
    assert node_states_view(projection_after_recovery).get(node_id) == "ready"


@pytest.mark.asyncio
async def test_managed_runner_transport_failure_persists_before_recovery(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """A sanitized Codex transport error remains visible after recovery begins."""
    _, session_factory = file_db
    repo = tmp_path / "repo-transport-failure"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-transport-failure"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": UnavailableRunnerAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    async with session_factory() as session:
        rows = list(
            (
                await session.execute(
                    select(EventV2Model)
                    .where(
                        EventV2Model.event_type.in_(["agent_error", "runner_recovery_requested"])
                    )
                    .order_by(EventV2Model.position)
                )
            ).scalars()
        )

    error_row = next(row for row in rows if row.event_type == "agent_error")
    recovery_row = next(
        row
        for row in rows
        if row.event_type == "runner_recovery_requested" and run_id in row.aggregate_id
    )
    payload = json.loads(error_row.payload)
    assert error_row.position < recovery_row.position
    assert payload["run_id"] == run_id
    assert payload["task_id"] == "task-1"
    assert payload["node_id"] == "worker-step-1-task-1"
    assert payload["execution_id"]
    assert payload["error_type"] == "AgentNotAvailableError"
    assert "pid=4242" in payload["error_message"]
    assert "<CODEX_HOME>" in payload["error_message"]
    assert "super-secret" not in payload["error_message"]


@pytest.mark.asyncio
async def test_cache_descendants_are_opaque_to_tiny_byte_budget_across_restart(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Cache contents stay opaque while the compiled byte budget survives replay."""
    _, session_factory = file_db
    repo = tmp_path / "repo-cache-budget"
    _copy_repo(runner_repo_template, repo)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text(f"{exclude.read_text(encoding='utf-8')}node_modules/\n", encoding="utf-8")
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-cache-budget"
    controller = await _seed_active_run(
        session_factory,
        run_id,
        clock,
        ids,
        _routine(scan_budget={"max_entries": 10, "max_bytes": 1}),
    )
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": CacheBudgetSubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    events_before_restart = await _read_events(session_factory, run_id)
    baseline = next(
        event for event in events_before_restart if event.event_type == "runner_baseline_recorded"
    )
    execution_id = str(baseline.payload["execution_id"])
    staged = next(
        event
        for event in events_before_restart
        if event.event_type == "runner_submission_staged"
        and event.payload.get("execution_id") == execution_id
    )
    finalized = next(
        event
        for event in events_before_restart
        if event.event_type == "runner_execution_finalized"
        and event.payload.get("execution_id") == execution_id
    )
    expected_root = [{"path": "node_modules", "kind": "ignored"}]
    expected_evidence = [{"path": "node_modules", "kind": "ignored"}]
    assert baseline.payload["cache_status_evidence"] == []
    assert staged.payload["cache_status_evidence"] == expected_evidence
    assert staged.payload["boundary_entries"] == []
    assert finalized.payload["cache_status_evidence"] == expected_evidence
    assert finalized.payload["boundary_entries"] == []
    execution_event_types = {
        event.event_type
        for event in events_before_restart
        if event.payload.get("execution_id") == execution_id
    }
    assert {
        "runner_baseline_recorded",
        "runner_submission_staged",
        "runner_completion_witnessed",
        "runner_execution_finalized",
        "callback_accepted",
    }.issubset(execution_event_types)
    assert not {
        "agent_died",
        "runner_recovery_requested",
        "runner_recovery_completed",
        "runtime_retry_scheduled",
    }.intersection(execution_event_types)
    projection_before_restart = await controller.read_projection(run_id)
    attempt_before_restart = execution_attempts_view(projection_before_restart)[execution_id]
    assert attempt_before_restart.state == "finalized"
    assert attempt_before_restart.baseline_cache_roots == ()
    assert [(root.path, root.kind) for root in attempt_before_restart.staged_cache_roots] == [
        (root["path"], root["kind"]) for root in expected_root
    ]
    assert [(root.path, root.kind) for root in attempt_before_restart.final_cache_roots] == [
        (root["path"], root["kind"]) for root in expected_root
    ]
    assert node_states_view(projection_before_restart)["worker-step-1-task-1"] == "completed"
    assert accepted_output_records_by_node_port_view(projection_before_restart)[
        "worker-step-1-task-1"
    ]["candidate"]
    authority_before_restart = cache_authority_binding(projection_before_restart)
    assert authority_before_restart.policy.scan_budget.max_entries == 10
    assert authority_before_restart.policy.scan_budget.max_bytes == 1
    assert (repo / "node_modules" / "dependency" / "id_rsa").exists()

    # A fresh runtime reconstructs the tiny policy and finalized cache evidence
    # from durable events without inspecting cache descendants.
    restarted = GraphController(session_factory, clock, ids, auto_dispatch=False)
    replayed_projection = await restarted.read_projection(run_id)
    replayed_authority = cache_authority_binding(replayed_projection)
    assert replayed_authority.policy.scan_budget == authority_before_restart.policy.scan_budget
    replayed_attempt = execution_attempts_view(replayed_projection)[execution_id]
    assert replayed_attempt == attempt_before_restart
    assert (repo / "node_modules" / "dependency" / "id_rsa").exists()


@pytest.mark.asyncio
async def test_prebaseline_cache_descendants_are_opaque_to_tiny_entry_budget(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-prebaseline-cache-budget"
    _copy_repo(runner_repo_template, repo)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text(
        f"{exclude.read_text(encoding='utf-8')}ui/node_modules/\n",
        encoding="utf-8",
    )
    cache = repo / "ui" / "node_modules" / "dependency"
    cache.mkdir(parents=True)
    for index in range(12):
        (cache / f"entry-{index:02d}.js").write_text("module.exports = 1\n", encoding="utf-8")
    routine = RoutineConfig.model_validate(
        {
            "id": "prebaseline-cache-budget",
            "name": "Prebaseline Cache Budget",
            "file_state_policy": {"scan_budget": {"max_entries": 10, "max_bytes": 1_073_741_824}},
            "steps": [{"id": "plan", "kind": "planner", "title": "Plan", "tasks": []}],
        }
    )
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-prebaseline-cache-budget"
    controller = await _seed_active_run(session_factory, run_id, clock, ids, routine)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"planner": PlannerSubmitAgent()}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending(run_id=run_id)
    await executor.wait_for_all()

    events = await _read_events(session_factory, run_id)
    baseline = next(
        event
        for event in events
        if event.event_type == "runner_baseline_recorded"
        and event.payload.get("node_id") == "planner-plan"
    )
    execution_id = str(baseline.payload["execution_id"])
    expected_root = [{"path": "ui/node_modules", "kind": "ignored"}]
    expected_evidence = [{"path": "ui/node_modules", "kind": "ignored"}]
    assert baseline.payload["cache_status_evidence"] == expected_evidence
    assert baseline.payload["entries"] == []
    for event_type in (
        "runner_submission_staged",
        "runner_completion_witnessed",
        "runner_execution_finalized",
    ):
        boundary = next(
            event
            for event in events
            if event.event_type == event_type and event.payload.get("execution_id") == execution_id
        )
        assert boundary.payload["cache_status_evidence"] == expected_evidence
    execution_event_types = {
        event.event_type for event in events if event.payload.get("execution_id") == execution_id
    }
    assert "callback_accepted" in execution_event_types
    assert not {
        "agent_died",
        "runner_recovery_requested",
        "runner_recovery_completed",
        "runtime_retry_scheduled",
    }.intersection(execution_event_types)
    projection = await controller.read_projection(run_id)
    assert node_states_view(projection)["planner-plan"] == "completed"
    attempt = execution_attempts_view(projection)[execution_id]
    assert attempt.state == "finalized"
    for roots in (
        attempt.baseline_cache_roots,
        attempt.staged_cache_roots,
        attempt.final_cache_roots,
    ):
        assert [(root.path, root.kind) for root in roots] == [
            (root["path"], root["kind"]) for root in expected_root
        ]
    authority = cache_authority_binding(projection)
    assert authority.policy.scan_budget.max_entries == 10
    assert authority.policy.scan_budget.max_bytes == 1_073_741_824
    checkpoint_projection = projection_from_checkpoint(projection_to_checkpoint(projection))
    assert cache_authority_binding(checkpoint_projection) == authority
    assert execution_attempts_view(checkpoint_projection)[execution_id] == attempt


@pytest.mark.asyncio
async def test_graph_runner_unsuccessful_result_recovers_staged_submission_before_retry(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-unsuccessful-result"
    _copy_repo(runner_repo_template, repo)
    (repo / "unrelated-dirt.txt").write_text("preserve me\n")
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-unsuccessful-result"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    artifact_store = FilesystemArtifactStore(tmp_path / "artifacts")
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitThenFailAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=artifact_store,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await executor.wait_for_all()

    events_before_recovery = await _read_events(session_factory, run_id)
    baselines = [
        event for event in events_before_recovery if event.event_type == "runner_baseline_recorded"
    ]
    assert len(baselines) == 1
    execution_id = str(baselines[0].payload["execution_id"])
    staged = [
        event
        for event in events_before_recovery
        if event.event_type == "runner_submission_staged"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(staged) == 1
    staged_records = await _read_staged_output_records(staged[0], artifact_store)
    staged_record_ids = {str(record["record_id"]) for record in staged_records}
    assert staged_record_ids

    recovery_requests = [
        event
        for event in events_before_recovery
        if event.event_type == "runner_recovery_requested"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_requests) == 1
    recovery_request = recovery_requests[0]
    assert recovery_request.payload["reason"] == "runner_died"
    assert recovery_request.payload["error_detail"] == ("runner returned an unsuccessful result")
    node_id = str(recovery_request.payload["node_id"])
    assert not any(
        event.event_type == "agent_died" and event.payload.get("execution_id") == execution_id
        for event in events_before_recovery
    )
    assert not any(
        event.event_type in {"output_record_accepted", "file_state_accepted"}
        and event.payload.get("record_id") in staged_record_ids
        for event in events_before_recovery
    )
    assert not any(
        event.event_type in {"callback_accepted", "runner_execution_finalized"}
        and event.payload.get("execution_id") == execution_id
        for event in events_before_recovery
    )
    assert not any(
        event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
        for event in events_before_recovery
    )
    assert node_states_view(await controller.read_projection(run_id)).get(node_id) != "ready"
    assert (repo / "README.md").read_text() == "changed before failed result\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"

    recovery_rows = [
        row
        for row in await _read_outbox_rows(session_factory)
        if row.kind == "runner_recovery" and row.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_rows) == 1
    assert recovery_rows[0].status == "pending"

    completed = await dispatcher.dispatch_pending(
        run_id=run_id, allowed_kinds=frozenset({"runner_recovery"})
    )
    assert [item.kind for item in completed] == ["runner_recovery"]

    events = await _read_events(session_factory, run_id)
    completions = [
        event
        for event in events
        if event.event_type == "runner_recovery_completed"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(completions) == 1
    assert not any(
        event.event_type in {"output_record_accepted", "file_state_accepted"}
        and event.payload.get("record_id") in staged_record_ids
        for event in events
    )
    assert not any(
        event.event_type in {"callback_accepted", "runner_execution_finalized"}
        and event.payload.get("execution_id") == execution_id
        for event in events
    )
    lease_revoked = next(
        event
        for event in events
        if event.event_type == "lease_revoked" and event.payload.get("execution_id") == execution_id
    )
    retry_scheduled = next(
        event
        for event in events
        if event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
    )
    retry_ready = next(
        event
        for event in events
        if event.event_type == "node_state_changed"
        and event.payload.get("node_id") == node_id
        and event.payload.get("new_state") == "ready"
        and event.payload.get("trigger") == "runner_recovery_completed_retry_scheduled"
    )
    assert (
        completions[0].position
        < lease_revoked.position
        < retry_scheduled.position
        < retry_ready.position
    )
    assert (repo / "README.md").read_text() == "# tmp repo\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"
    projection_after_recovery = await controller.read_projection(run_id)
    assert not any(
        lease.execution_id == execution_id
        for lease in (
            lease
            for lease in leases_view(projection_after_recovery).values()
            if lease.state == "active"
        )
    )


@pytest.fixture
def submission_gate_repo(tmp_path: Path, runner_repo_template: Path) -> Path:
    repo = tmp_path / "repo-rejected-submit"
    _copy_repo(runner_repo_template, repo)
    (repo / "README.md").write_text("ready\n")
    config_dir = repo / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        'test_command: "grep -q ready README.md"\n', encoding="utf-8"
    )
    subprocess.run(
        ["git", "add", "README.md", ".task-world/config.yaml"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "configure gate",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return repo


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_unit_builder_repairs_rejected_submission_from_checkpoint(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    submission_gate_repo: Path,
) -> None:
    _, sessions = file_db
    clock = FixedClock()
    run_id = "unit-gate-repair"
    controller = await _seed_active_run(sessions, run_id, clock, SequentialIds(), task_units=True)
    agent = RejectedSubmitThenReturnAgent()
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=submission_gate_repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    assert agent.rejection is not None
    assert '"rejection_category":"candidate_check_failed"' in agent.rejection
    events = await _read_events(sessions, run_id)
    (checkpoint,) = [
        event.payload for event in events if event.event_type == "task_builder_checkpointed"
    ]
    assert (checkpoint["reason"], checkpoint["revision"], checkpoint["paused"]) == (
        "local_repair",
        1,
        False,
    )
    projection = await controller.read_projection(run_id)
    assert not accepted_output_records_by_node_port_view(projection).get("worker-step-1-task-1")
    assert not any(event.event_type == "runner_recovery_requested" for event in events)

    for _ in range(2):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    projection = await controller.read_projection(run_id)
    unit = task_units_view(projection)[task_region_id("step-1", "task-1")].unit
    assert (unit.status, unit.revision, unit.accepted_candidate_id) == (
        "closed",
        1,
        "candidate-step-1-task-1-1",
    )
    assert agent.initial_readmes == ["ready\n", "candidate is broken\n"]


@pytest.mark.asyncio
async def test_normal_return_after_gate_rejection_preserves_candidate_failure_without_retry(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    submission_gate_repo: Path,
) -> None:
    _, session_factory = file_db
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-rejected-submit"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = RejectedSubmitThenReturnAgent()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=submission_gate_repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    assert agent.rejection is not None
    assert '"rejection_category":"candidate_check_failed"' in agent.rejection
    assert '"durable_audit_reference":"graph-event:' in agent.rejection
    events = await _read_events(session_factory, run_id)
    request = next(event for event in events if event.event_type == "runner_recovery_requested")
    assert request.payload["reason"] == "candidate_check_failed"
    assert request.payload["reason"] != "runner_died"
    execution_id = str(request.payload["execution_id"])
    before = execution_attempts_view(await controller.read_projection(run_id))[execution_id]
    assert before.recovery_snapshot_id is not None
    assert before.recovery_snapshot_ref is not None

    await dispatcher.dispatch_pending(run_id=run_id, allowed_kinds=frozenset({"runner_recovery"}))
    recovered_projection = await controller.read_projection(run_id)
    after = execution_attempts_view(recovered_projection)[execution_id]
    assert after.recovery_reason == "candidate_check_failed"
    # The submission gate rejected before it could stage an exact candidate
    # identity.  A retry would invent corrective authority without a retained
    # candidate input, so recovery keeps the rejection inspectable and fails
    # the worker rather than scheduling another model execution.
    assert after.retry_scheduled is False
    assert node_states_view(recovered_projection)["worker-step-1-task-1"] == "failed"
    assert any(
        event.event_type == "node_state_changed"
        and event.payload.get("node_id") == "worker-step-1-task-1"
        and event.payload.get("trigger") == "semantic_correction_not_authorized"
        and event.payload.get("reason")
        == "candidate correction requires the staged candidate input"
        for event in await _read_events(session_factory, run_id)
    )
    assert not any(
        event.event_type == "cleanup_requested"
        and event.payload.get("snapshot_role") == "recovery"
        and event.payload.get("execution_id") == execution_id
        for event in await _read_events(session_factory, run_id)
    )


@pytest.mark.asyncio
async def test_graph_runner_success_without_submit_requests_managed_recovery_before_retry(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-no-submit"
    _copy_repo(runner_repo_template, repo)
    (repo / "unrelated-dirt.txt").write_text("preserve me\n")
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-no-submit"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": MutatingNoSubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await executor.wait_for_all()

    events_before_recovery = await _read_events(session_factory, run_id)
    baselines = [
        event for event in events_before_recovery if event.event_type == "runner_baseline_recorded"
    ]
    assert len(baselines) == 1
    execution_id = str(baselines[0].payload["execution_id"])
    recovery_requests = [
        event
        for event in events_before_recovery
        if event.event_type == "runner_recovery_requested"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_requests) == 1
    recovery_request = recovery_requests[0]
    assert recovery_request.payload["reason"] == "runner_died"
    assert recovery_request.payload["error_detail"] == ("agent exited without a successful submit")
    node_id = str(recovery_request.payload["node_id"])
    assert not any(
        event.payload.get("execution_id") == execution_id
        and event.event_type
        in {
            "runner_submission_staged",
            "runner_execution_finalized",
            "callback_accepted",
            "agent_died",
        }
        for event in events_before_recovery
    )
    projection_before_recovery = await controller.read_projection(run_id)
    recovery_attempt = execution_attempts_view(projection_before_recovery)[execution_id]
    assert recovery_attempt.recovery_error_detail == "agent exited without a successful submit"
    checkpoint_attempt = execution_attempts_view(
        projection_from_checkpoint(projection_to_checkpoint(projection_before_recovery))
    )[execution_id]
    assert checkpoint_attempt.recovery_error_detail == ("agent exited without a successful submit")
    assert (
        accepted_output_records_by_node_port_view(projection_before_recovery)
        .get(node_id, {})
        .get("candidate", [])
        == []
    )
    assert node_states_view(projection_before_recovery).get(node_id) != "ready"
    assert not any(
        event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
        for event in events_before_recovery
    )
    assert (repo / "README.md").read_text() == "changed by managed runner\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"

    recovery_rows = [
        row
        for row in await _read_outbox_rows(session_factory)
        if row.kind == "runner_recovery" and row.payload["execution_id"] == execution_id
    ]
    assert len(recovery_rows) == 1
    assert recovery_rows[0].status == "pending"

    completed = await dispatcher.dispatch_pending(
        run_id=run_id, allowed_kinds=frozenset({"runner_recovery"})
    )
    assert [item.kind for item in completed] == ["runner_recovery"]

    events = await _read_events(session_factory, run_id)
    completions = [
        event
        for event in events
        if event.event_type == "runner_recovery_completed"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(completions) == 1
    assert not any(
        event.event_type == "output_record_accepted"
        and event.payload.get("producer_node_id") == node_id
        for event in events
    )
    assert (
        accepted_output_records_by_node_port_view(await controller.read_projection(run_id))
        .get(node_id, {})
        .get("candidate", [])
        == []
    )
    lease_revoked = next(
        event
        for event in events
        if event.event_type == "lease_revoked" and event.payload.get("execution_id") == execution_id
    )
    retry_scheduled = next(
        event
        for event in events
        if event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
    )
    retry_ready = next(
        event
        for event in events
        if event.event_type == "node_state_changed"
        and event.payload.get("node_id") == node_id
        and event.payload.get("new_state") == "ready"
        and event.payload.get("trigger") == "runner_recovery_completed_retry_scheduled"
    )
    assert (
        completions[0].position
        < lease_revoked.position
        < retry_scheduled.position
        < retry_ready.position
    )
    assert (repo / "README.md").read_text() == "# tmp repo\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"
    projection_after_recovery = await controller.read_projection(run_id)
    assert not any(
        lease.execution_id == execution_id
        for lease in (
            lease
            for lease in leases_view(projection_after_recovery).values()
            if lease.state == "active"
        )
    )

    scheduled = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    dispatch_event = next(
        event for event in scheduled.events if event.event_type == "agent_dispatch_requested"
    )
    dispatch_item = OutboxItem(
        outbox_id=0,
        event_id=dispatch_event.event_id,
        run_id=run_id,
        kind="agent_dispatch",
        payload={"event_id": dispatch_event.event_id, "run_id": run_id, **dispatch_event.payload},
        status="pending",
        attempts=0,
        created_at=clock.now(),
        updated_at=clock.now(),
        next_attempt_at=None,
        last_error=None,
    )
    redispatch_context = await assemble_graph_dispatch_context(
        session_factory,
        dispatch_item,
        worktree_path=str(repo),
    )
    redispatch_prompt = executor._execution_context(redispatch_context).prompt
    assert '"prior_attempt_failure"' in redispatch_prompt
    assert "agent exited without a successful submit" in redispatch_prompt


@pytest.mark.asyncio
async def test_graph_runner_boundary_mismatch_recovers_without_publishing_staged_submission(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-boundary-mismatch"
    _copy_repo(runner_repo_template, repo)
    (repo / "unrelated-dirt.txt").write_text("preserve me\n")
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-boundary-mismatch"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    artifact_store = FilesystemArtifactStore(tmp_path / "artifacts")
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitThenMutateBoundaryAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=artifact_store,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await executor.wait_for_all()

    events_before_recovery = await _read_events(session_factory, run_id)
    baseline = [
        event for event in events_before_recovery if event.event_type == "runner_baseline_recorded"
    ]
    assert len(baseline) == 1
    execution_id = str(baseline[0].payload["execution_id"])
    staged = [
        event
        for event in events_before_recovery
        if event.event_type == "runner_submission_staged"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(staged) == 1
    staged_records = await _read_staged_output_records(staged[0], artifact_store)
    assert {record["record_kind"] for record in staged_records} == {"output", "file_state"}
    staged_record_ids = {str(record["record_id"]) for record in staged_records}

    mismatch = next(
        event
        for event in events_before_recovery
        if event.event_type == "runner_boundary_mismatch"
        and event.payload.get("execution_id") == execution_id
    )
    recovery_request = next(
        event
        for event in events_before_recovery
        if event.event_type == "runner_recovery_requested"
        and event.payload.get("execution_id") == execution_id
    )
    assert mismatch.payload["reason"] == "boundary_mismatch"
    assert recovery_request.payload["reason"] == "boundary_mismatch"
    node_id = str(recovery_request.payload["node_id"])
    assert not any(
        event.event_type in {"runner_execution_finalized", "callback_accepted"}
        and event.payload.get("execution_id") == execution_id
        for event in events_before_recovery
    )
    assert not any(
        event.event_type in {"output_record_accepted", "file_state_accepted"}
        and event.payload.get("record_id") in staged_record_ids
        for event in events_before_recovery
    )
    assert not any(
        event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
        for event in events_before_recovery
    )
    assert node_states_view(await controller.read_projection(run_id)).get(node_id) != "ready"
    recovery_rows = [
        row
        for row in await _read_outbox_rows(session_factory)
        if row.kind == "runner_recovery" and row.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_rows) == 1
    assert recovery_rows[0].status == "pending"
    assert (repo / "README.md").read_text() == "changed after submission\n"

    completed = await dispatcher.dispatch_pending(
        run_id=run_id, allowed_kinds=frozenset({"runner_recovery"})
    )
    assert [item.kind for item in completed] == ["runner_recovery"]

    events = await _read_events(session_factory, run_id)
    recovery_completed = next(
        event
        for event in events
        if event.event_type == "runner_recovery_completed"
        and event.payload.get("execution_id") == execution_id
    )
    lease_revoked = next(
        event
        for event in events
        if event.event_type == "lease_revoked" and event.payload.get("execution_id") == execution_id
    )
    retry_scheduled = next(
        event
        for event in events
        if event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
    )
    retry_ready = next(
        event
        for event in events
        if event.event_type == "node_state_changed"
        and event.payload.get("node_id") == node_id
        and event.payload.get("new_state") == "ready"
        and event.payload.get("trigger") == "runner_recovery_completed_retry_scheduled"
    )
    assert (
        recovery_completed.position
        < lease_revoked.position
        < retry_scheduled.position
        < retry_ready.position
    )
    assert recovery_request.payload["max_attempts"] == 3
    assert retry_ready.payload["attempt_number"] == 2
    assert (repo / "README.md").read_text() == "# tmp repo\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"
    projection = await controller.read_projection(run_id)
    assert (
        accepted_output_records_by_node_port_view(projection).get(node_id, {}).get("candidate", [])
        == []
    )
    assert not any(
        event.event_type in {"output_record_accepted", "file_state_accepted"}
        and event.payload.get("record_id") in staged_record_ids
        for event in events
    )
    assert not any(
        event.event_type == "callback_accepted"
        and event.payload.get("execution_id") == execution_id
        for event in events
    )


@pytest.mark.asyncio
async def test_restart_recovers_cache_root_whose_ignore_kind_changed(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-cache-transition"
    _copy_repo(runner_repo_template, repo)
    (repo / ".gitignore").write_text("custom-cache/\n")
    subprocess.run(
        ["git", "add", ".gitignore"], cwd=repo, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "ignore cache",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    cache_file = repo / "custom-cache" / "entry"
    cache_file.parent.mkdir()
    cache_file.write_text("ephemeral\n")

    clock = FixedClock()
    ids = SequentialIds()
    run_id = "cache-kind-recovery"
    controller = await _seed_active_run(
        session_factory,
        run_id,
        clock,
        ids,
        routine=_cache_transition_routine(max_attempts=3),
    )
    agent = IgnoredToUntrackedStagedAgent()
    running: dict[str, asyncio.Task[None]] = {}
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        running_executions=running,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(agent.staged.wait(), timeout=2)
    agent.finish.set()
    await executor.wait_for_all()

    try:
        staged_events = await _read_events(session_factory, run_id)
        execution_id = str(
            next(
                event for event in staged_events if event.event_type == "runner_submission_staged"
            ).payload["execution_id"]
        )
        staged_projection = await controller.read_projection(run_id)
        staged_attempt = execution_attempts_view(staged_projection)[execution_id]
        assert [(root.path, root.kind) for root in staged_attempt.baseline_cache_roots] == [
            ("custom-cache", "ignored")
        ]
        assert [(root.path, root.kind) for root in staged_attempt.staged_cache_roots] == [
            ("custom-cache", "untracked")
        ]

        restarted_controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
        restarted_executor = GraphDispatchExecutor(
            session_factory,
            restarted_controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, clock)
        report = await recover(session_factory, restarted_dispatcher, run_id=run_id)
        await reconcile_runtime(
            restarted_controller, restarted_executor, report, restarted_dispatcher
        )

        events = await _read_events(session_factory, run_id)
        request = next(
            event
            for event in events
            if event.event_type == "runner_recovery_requested"
            and event.payload.get("execution_id") == execution_id
        )
        assert request.payload["recovery_scope"] == "selective"
        assert (
            not {
                "cache_roots",
                "observed_cache_roots",
                "authorized_cache_roots",
                "legacy_cache_root_paths",
            }
            & request.payload.keys()
        )
        assert request.payload["cache_status_evidence"] == [
            {"path": "custom-cache", "kind": "untracked"}
        ]
        assert request.payload["paths"] == [".gitignore", "custom-cache"]

        projection = await restarted_controller.read_projection(run_id)
        attempt = execution_attempts_view(projection)[execution_id]
        assert attempt.recovery_scope == "selective"
        assert attempt.recovery_paths == (".gitignore", "custom-cache")
        assert [(root.path, root.kind) for root in attempt.recovery_observed_cache_roots] == [
            ("custom-cache", "untracked")
        ]
        assert [(root.path, root.kind) for root in attempt.recovery_authorized_cache_roots] == [
            ("custom-cache", "untracked")
        ]
        assert projection_from_checkpoint(projection_to_checkpoint(projection)) == projection
        assert (repo / ".gitignore").read_text() == "custom-cache/\n"
        assert not cache_file.exists()

        completion = next(
            event
            for event in events
            if event.event_type == "runner_recovery_completed"
            and event.payload.get("execution_id") == execution_id
        )
        lease_revoked = next(
            event
            for event in events
            if event.event_type == "lease_revoked"
            and event.payload.get("execution_id") == execution_id
        )
        assert completion.position < lease_revoked.position
        retries = [
            event
            for event in events
            if event.event_type == "runtime_retry_scheduled"
            and event.payload.get("node_id") == attempt.node_id
        ]
        assert retries
        assert node_states_view(projection).get(attempt.node_id) == "ready"
    finally:
        await executor.wait_for_all()


@pytest.mark.asyncio
async def test_graph_runner_restart_recovers_orphaned_staged_submission_before_unobserved_failure(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-submit-failure"
    _copy_repo(runner_repo_template, repo)
    (repo / "unrelated-dirt.txt").write_text("preserve me\n")
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-submit-failure"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = StagedThenUnsuccessfulAgent()
    running: dict[str, asyncio.Task[None]] = {}
    artifact_store = FilesystemArtifactStore(tmp_path / "artifacts")
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=artifact_store,
        running_executions=running,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(agent.staged.wait(), timeout=2)
    agent.return_unsuccessfully.set()
    await executor.wait_for_all()

    try:
        events_before_recovery = await _read_events(session_factory, run_id)
        baselines = [
            event
            for event in events_before_recovery
            if event.event_type == "runner_baseline_recorded"
        ]
        assert len(baselines) == 1
        execution_id = str(baselines[0].payload["execution_id"])
        staged = [
            event
            for event in events_before_recovery
            if event.event_type == "runner_submission_staged"
            and event.payload["execution_id"] == execution_id
        ]
        assert len(staged) == 1
        staged_snapshot_ref = str(staged[0].payload["staged_snapshot_ref"])
        staged_payload_ref = StoredArtifactRef.model_validate(staged[0].payload["payload_ref"])
        staged_records = await _read_staged_output_records(staged[0], artifact_store)
        assert staged_records
        assert {record["record_kind"] for record in staged_records} == {"output", "file_state"}
        staged_record_ids = {str(record["record_id"]) for record in staged_records}

        restarted_controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
        restarted_executor = GraphDispatchExecutor(
            session_factory,
            restarted_controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, clock)
        report = await recover(session_factory, restarted_dispatcher, run_id=run_id)
        await reconcile_runtime(
            restarted_controller, restarted_executor, report, restarted_dispatcher
        )

        events = await _read_events(session_factory, run_id)
        recovery_requests = [
            event
            for event in events
            if event.event_type == "runner_recovery_requested"
            and event.payload.get("execution_id") == execution_id
        ]
        assert len(recovery_requests) == 1
        node_id = str(recovery_requests[0].payload["node_id"])
        assert not any(
            event.event_type in {"callback_accepted", "runner_execution_finalized"}
            and event.payload.get("execution_id") == execution_id
            for event in events
        )
        assert not any(
            event.event_type == "output_record_accepted"
            and event.payload.get("record_id") in staged_record_ids
            for event in events
        )
        assert (
            accepted_output_records_by_node_port_view(
                await restarted_controller.read_projection(run_id)
            )
            .get(node_id, {})
            .get("candidate", [])
            == []
        )
        assert (repo / "README.md").read_text() == "# tmp repo\n"
        assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"

        completions = [
            event
            for event in events
            if event.event_type == "runner_recovery_completed"
            and event.payload.get("execution_id") == execution_id
        ]
        assert len(completions) == 1
        assert completions[0].payload["disposition"] == "restored_unwitnessed"
        recovered_attempt = execution_attempts_view(
            await restarted_controller.read_projection(run_id)
        )[execution_id]
        assert recovered_attempt.completion_disposition == "restored_unwitnessed"
        assert recovered_attempt.staged_snapshot_ref == staged_snapshot_ref
        assert (
            subprocess.run(
                ["git", "show-ref", "--verify", "--quiet", staged_snapshot_ref],
                cwd=repo,
                check=False,
            ).returncode
            == 0
        )
        assert await artifact_store.read(staged_payload_ref)
        lease_revoked = next(
            event
            for event in events
            if event.event_type == "lease_revoked"
            and event.payload.get("execution_id") == execution_id
        )
        retry_scheduled = next(
            event
            for event in events
            if event.event_type == "runtime_retry_scheduled"
            and event.payload.get("node_id") == node_id
        )
        assert completions[0].position < lease_revoked.position < retry_scheduled.position
        assert (
            node_states_view(await restarted_controller.read_projection(run_id)).get(node_id)
            == "ready"
        )

        await _schedule_dispatch_and_wait(
            restarted_controller, restarted_dispatcher, restarted_executor, run_id
        )
        await _schedule_dispatch_and_wait(
            restarted_controller, restarted_dispatcher, restarted_executor, run_id
        )
        assert project_task_states(await _read_events(session_factory, run_id)) == {
            task_region_id("step-1", "task-1"): "accepted"
        }
    finally:
        await executor.wait_for_all()


async def _exercise_completion_witness_restart(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
    *,
    ref_fault: str,
) -> None:
    """Completion is witnessed only while the staged Git refs remain exact."""
    _, session_factory = file_db
    repo = tmp_path / f"repo-witness-{ref_fault}"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = f"graph-runner-witness-{ref_fault}"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = StagedThenSuccessfulAgent()
    artifact_store = FilesystemArtifactStore(tmp_path / f"artifacts-witness-{ref_fault}")
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=artifact_store,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(agent.staged.wait(), timeout=2)
    if ref_fault == "altered_staged":
        await dispatcher.dispatch_pending()
        staged_before_completion = next(
            event
            for event in await _read_events(session_factory, run_id)
            if event.event_type == "runner_submission_staged"
        )
        staged_execution_id = str(staged_before_completion.payload["execution_id"])
        attempt_before_completion = execution_attempts_view(
            await controller.read_projection(run_id)
        )[staged_execution_id]
        baseline_commit = subprocess.run(
            ["git", "rev-parse", str(attempt_before_completion.baseline_snapshot_ref)],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            [
                "git",
                "update-ref",
                str(staged_before_completion.payload["staged_snapshot_ref"]),
                baseline_commit,
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
    agent.finish.set()
    await executor.wait_for_all()
    try:
        assert any(
            event.event_type == "runner_submission_staged"
            for event in await _read_events(session_factory, run_id)
        )
        witnessed = await _read_events(session_factory, run_id)
        assert sum(event.event_type == "runner_completion_witnessed" for event in witnessed) == 1

        restarted_controller = GraphController(
            session_factory, clock, SequentialIds(start=1000), auto_dispatch=False
        )
        restarted_executor = GraphDispatchExecutor(
            session_factory,
            restarted_controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=artifact_store,
        )
        restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, clock)
        report = await recover(session_factory, restarted_dispatcher, run_id=run_id)
        await reconcile_runtime(
            restarted_controller, restarted_executor, report, restarted_dispatcher
        )
        events = await _read_events(session_factory, run_id)
        finalized = [event for event in events if event.event_type == "runner_execution_finalized"]
        recoveries = [event for event in events if event.event_type == "runner_recovery_requested"]
        if ref_fault == "none":
            assert len(finalized) == 1
            assert not recoveries
        else:
            assert not finalized
            assert len(recoveries) == 1
    finally:
        await executor.wait_for_all()


@pytest.mark.asyncio
async def test_restart_finalizes_exact_durable_completion_witness_once(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    await _exercise_completion_witness_restart(
        file_db, tmp_path, runner_repo_template, ref_fault="none"
    )


@pytest.mark.asyncio
async def test_completion_witness_restart_detects_mutated_staged_ref(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    await _exercise_completion_witness_restart(
        file_db, tmp_path, runner_repo_template, ref_fault="altered_staged"
    )


@pytest.mark.asyncio
async def test_graph_runner_corrupt_staged_callback_artifact_requests_managed_recovery(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-staged-callback-corrupt"
    _copy_repo(runner_repo_template, repo)
    (repo / "unrelated-dirt.txt").write_text("preserve me\n")
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-staged-callback-corrupt"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    agent = StagedThenSuccessfulAgent()
    artifact_root = tmp_path / "artifacts"
    artifact_store = FilesystemArtifactStore(artifact_root)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=artifact_store,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(agent.staged.wait(), timeout=2)

    staged_events = await _read_events(session_factory, run_id)
    staged = [event for event in staged_events if event.event_type == "runner_submission_staged"]
    assert len(staged) == 1
    assert "payload" not in staged[0].payload
    ref = StoredArtifactRef.model_validate(staged[0].payload["payload_ref"])
    execution_id = str(staged[0].payload["execution_id"])
    staged_snapshot_ref = str(staged[0].payload["staged_snapshot_ref"])
    digest = ref.content_hash.removeprefix("sha256:")
    blob_path = artifact_root / "sha256" / digest[:2] / digest[2:]
    blob_path.write_bytes(b"corrupt staged callback")

    agent.finish.set()
    await executor.wait_for_all()

    events_before_recovery = await _read_events(session_factory, run_id)
    recovery_requests = [
        event
        for event in events_before_recovery
        if event.event_type == "runner_recovery_requested"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_requests) == 1
    assert recovery_requests[0].payload["reason"] == "staged_artifact_corrupt"
    assert not any(
        event.event_type in {"callback_accepted", "runner_execution_finalized"}
        and event.payload.get("execution_id") == execution_id
        for event in events_before_recovery
    )
    recovery_rows = [
        row
        for row in await _read_outbox_rows(session_factory)
        if row.kind == "runner_recovery" and row.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_rows) == 1
    assert recovery_rows[0].status == "pending"
    assert (repo / "README.md").read_text() == "changed before submission\n"

    completed = await dispatcher.dispatch_pending(
        run_id=run_id, allowed_kinds=frozenset({"runner_recovery"})
    )
    assert [item.kind for item in completed] == ["runner_recovery"]

    events = await _read_events(session_factory, run_id)
    recovery_completions = [
        event
        for event in events
        if event.event_type == "runner_recovery_completed"
        and event.payload.get("execution_id") == execution_id
    ]
    assert len(recovery_completions) == 1
    assert recovery_completions[0].payload["disposition"] == "restored_artifact_corrupt"
    recovered_attempt = execution_attempts_view(await controller.read_projection(run_id))[
        execution_id
    ]
    assert recovered_attempt.completion_disposition == "restored_artifact_corrupt"
    assert recovered_attempt.staged_snapshot_ref == staged_snapshot_ref
    assert (
        subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", staged_snapshot_ref],
            cwd=repo,
            check=False,
        ).returncode
        == 0
    )
    assert (
        len(
            [
                event
                for event in events
                if event.event_type == "runner_recovery_requested"
                and event.payload.get("execution_id") == execution_id
            ]
        )
        == 1
    )
    assert not any(
        event.event_type in {"callback_accepted", "runner_execution_finalized"}
        and event.payload.get("execution_id") == execution_id
        for event in events
    )
    assert (repo / "README.md").read_text() == "# tmp repo\n"
    assert (repo / "unrelated-dirt.txt").read_text() == "preserve me\n"


@pytest.mark.asyncio
async def test_graph_runner_restart_orphaned_staged_submission_exhausts_original_retry_limit(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    """Restart recovery retains the compiled retry limit, rather than defaulting unlimited."""
    _, session_factory = file_db
    repo = tmp_path / "repo-staged-exhausted"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-staged-exhausted"
    controller = await _seed_active_run(
        session_factory, run_id, clock, ids, routine=_routine(max_attempts=1)
    )
    agent = StagedThenUnsuccessfulAgent()
    running: dict[str, asyncio.Task[None]] = {}
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        running_executions=running,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(agent.staged.wait(), timeout=2)
    agent.return_unsuccessfully.set()
    await executor.wait_for_all()

    try:
        restarted_controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
        restarted_executor = GraphDispatchExecutor(
            session_factory,
            restarted_controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, clock)
        report = await recover(session_factory, restarted_dispatcher, run_id=run_id)
        await reconcile_runtime(
            restarted_controller, restarted_executor, report, restarted_dispatcher
        )

        events = await _read_events(session_factory, run_id)
        execution_id = str(
            next(
                event for event in events if event.event_type == "runner_submission_staged"
            ).payload["execution_id"]
        )
        recovery_request = next(
            event
            for event in events
            if event.event_type == "runner_recovery_requested"
            and event.payload.get("execution_id") == execution_id
        )
        assert recovery_request.payload["max_attempts"] == 1
        recovery_completed = next(
            event
            for event in events
            if event.event_type == "runner_recovery_completed"
            and event.payload.get("execution_id") == execution_id
        )
        lease_revoked = next(
            event
            for event in events
            if event.event_type == "lease_revoked"
            and event.payload.get("execution_id") == execution_id
        )
        failed = next(
            event
            for event in events
            if event.event_type == "node_state_changed"
            and event.payload.get("new_state") == "failed"
            and event.payload.get("trigger") == "max_attempts_exhausted"
        )
        assert recovery_completed.position < lease_revoked.position < failed.position
        assert not any(event.event_type == "runtime_retry_scheduled" for event in events)
        assert (
            len([event for event in events if event.event_type == "agent_dispatch_requested"]) == 1
        )
        assert (repo / "README.md").read_text() == "# tmp repo\n"
    finally:
        await executor.wait_for_all()


@pytest.mark.asyncio
async def test_graph_runner_rejects_stale_generation_callback_through_stack(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-stale"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-stale"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    builder = BlockingSubmitAgent()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": builder, "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    scheduled = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await asyncio.wait_for(builder.started.wait(), timeout=2)

    dispatch_payload = scheduled.outbox_items[0].payload
    stale = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "submit_callback",
        {
            "node_id": str(dispatch_payload["node_id"]),
            "execution_id": str(dispatch_payload["execution_id"]),
            "lease_id": str(dispatch_payload["lease_id"]),
            "lease_generation": 0,
            "base_snapshot_id": str(dispatch_payload["base_snapshot_id"]),
            "observed_graph_position": await controller.current_position(run_id),
            "idempotency_key": "stale-generation",
            "payload_hash": "stale",
            "payload": {"payload_hash": "stale", "output_records": []},
        },
    )

    executor.cancel_all()

    assert [event.event_type for event in stale.events] == ["callback_rejected_stale"]


@pytest.mark.asyncio
async def test_graph_dispatch_requires_base_snapshot_id_without_inventing_identity(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-missing-snapshot"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-missing-snapshot"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock, max_attempts=1)

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "snapshot-custom"},
    )
    async with session_factory() as session:
        async with session.begin():
            result = await session.execute(
                select(GraphOutboxModel).where(GraphOutboxModel.run_id == run_id)
            )
            row = result.scalar_one()
            payload = dict(row.payload)
            payload.pop("base_snapshot_id")
            row.payload = payload

    await dispatcher.dispatch_pending()

    rows = await _read_outbox_rows(session_factory)
    failed = next(row for row in rows if row.run_id == run_id)
    assert failed.status == "failed"
    assert failed.last_error == "agent dispatch payload missing base_snapshot_id"

    events = await _read_events(session_factory, run_id)
    assert not any(
        event.event_type in {"callback_accepted", "callback_rejected_stale", "agent_died"}
        for event in events
    )
    assert not executor.is_running(str(failed.payload["execution_id"]))


@pytest.mark.asyncio
async def test_graph_dispatch_carries_projection_base_snapshot_id_to_callback(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-custom-snapshot"
    _copy_repo(runner_repo_template, repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "graph-runner-custom-snapshot"
    controller = await _seed_active_run(session_factory, run_id, clock, ids)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)

    scheduled = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await executor.wait_for_all()

    dispatch_payload = scheduled.outbox_items[0].payload
    events = await _read_events(session_factory, run_id)
    lease_granted = next(event for event in events if event.event_type == "lease_granted")
    assert lease_granted.payload["base_snapshot_id"] == "routine-snapshot-record"
    assert dispatch_payload["base_snapshot_id"] == "routine-snapshot-record"
    heartbeat_recorded = next(event for event in events if event.event_type == "heartbeat_recorded")
    assert heartbeat_recorded.payload["lease_id"] == dispatch_payload["lease_id"]
    assert heartbeat_recorded.payload["node_id"] == dispatch_payload["node_id"]
    assert heartbeat_recorded.payload["generation"] == dispatch_payload["generation"]
    assert heartbeat_recorded.payload["execution_id"] == dispatch_payload["execution_id"]
    lease_renewed = next(event for event in events if event.event_type == "lease_renewed")
    assert lease_renewed.payload["lease_id"] == dispatch_payload["lease_id"]
    assert any(event.event_type == "callback_accepted" for event in events)
    assert not any(event.event_type == "callback_rejected_stale" for event in events)
