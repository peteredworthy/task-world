"""Disposable runtime fixtures for reliable-plan product qualification.

These fixtures deliberately live beside the production graph runtime.  The
qualification runner uses real controller, dispatcher, Git, and SQLite
collaborators; tests only invoke its public entry points.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
from typing import Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.config import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime.controller import (
    DEFAULT_GRAPH_JOURNAL_MAX_BYTES,
    GraphController,
)
from orchestrator.graph_runtime.dispatch import (
    GraphDispatchContext,
    SelectedRunnerGraphToolCatalog,
    StaticGraphAgentFactory,
)
from orchestrator.runners import (
    AgentMetadataCallback,
    AgentRunner,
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
    SubmissionInvocation,
    SubmitCallback,
    ensure_gitignore,
    seed_default_agents,
)


JoinedCaseId = Literal[
    "single-batch",
    "dependent-batches",
    "plan-amendment",
    "smoke",
    "correction",
    "blocked",
    "cancellation-restart",
    "defective-candidate",
    "defective-verifier",
]


class JoinedQualificationError(RuntimeError):
    """The deterministic joined case violated its declared product oracle."""


class BatchSpec(BaseModel):
    """One scripted implementation batch for a joined runtime case."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str
    path: str
    expected: bytes
    depends_on: tuple[str, ...] = ()


class SqliteGraphProbe:
    """A disposable real controller and SQLite database for a scenario."""

    def __init__(self, root: Path, scenario_number: int) -> None:
        nonce = uuid4().hex[:8]
        self.run_id = f"reliable-plan-s{scenario_number}-{nonce}"
        self.clock = FakeClock()
        self.ids = SequentialIdGenerator()
        self.engine: AsyncEngine = create_engine(root / f"{self.run_id}.db")
        self.sessions: async_sessionmaker[AsyncSession] = create_session_factory(self.engine)
        self.controller = GraphController(
            self.sessions,
            self.clock,
            self.ids,
            auto_dispatch=False,
            journal_max_bytes=DEFAULT_GRAPH_JOURNAL_MAX_BYTES,
        )

    async def initialize(self) -> None:
        await init_db(self.engine)
        async with self.sessions() as session:
            await seed_default_agents(session)

    async def close(self) -> None:
        await self.engine.dispose()


@dataclass(frozen=True)
class JoinedGitFixture:
    """One committed repository and isolated worktree used by a joined case."""

    repository: Path
    worktree: Path
    baseline: str


def git(path: Path, *args: str) -> str:
    """Run Git against the disposable qualification repository."""
    result = subprocess.run(["git", *args], cwd=path, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise JoinedQualificationError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def create_joined_git_fixture(root: Path, case_id: JoinedCaseId) -> JoinedGitFixture:
    """Create the committed source and isolated worktree for one real run."""
    repository = root / "repository"
    worktree = root / "worktree"
    repository.mkdir(parents=True)
    (repository / "CASE_SPEC.md").write_text(
        f"Execute the deterministic decision-v1 case {case_id}.\n", encoding="utf-8"
    )
    git(repository, "init", "-q", "-b", "main")
    git(repository, "config", "user.name", "Joined Qualification")
    git(repository, "config", "user.email", "joined@example.invalid")
    git(repository, "add", "CASE_SPEC.md")
    git(repository, "commit", "-q", "-m", "Create joined qualification fixture")
    baseline = git(repository, "rev-parse", "HEAD")
    git(
        repository,
        "worktree",
        "add",
        "-q",
        "-b",
        f"orchestrator/joined-{case_id}-{uuid4().hex[:8]}",
        str(worktree),
    )
    ensure_gitignore(worktree, ".orchestrator/")
    return JoinedGitFixture(repository=repository, worktree=worktree, baseline=baseline)


def create_oracle(root: Path, batches: tuple[Any, ...], *, upto: int | None = None) -> Path:
    """Create an executable, real acceptance oracle for selected batches."""
    selected = batches if upto is None else batches[:upto]
    token = "final" if upto is None else str(upto)
    path = root / f"oracle-{token}.sh"
    lines = ["#!/bin/sh", "set -eu"]
    for batch in selected:
        expected = root / f"expected-{batch.key}.txt"
        expected.write_bytes(batch.expected)
        lines.extend([f"test -f {batch.path}", f"cmp -s {batch.path} {expected}"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class JoinedScriptedAgentFactory:
    """Construct the scripted agent adapter used by the real dispatch path."""

    def __init__(
        self,
        case_id: JoinedCaseId,
        batches: tuple[Any, ...],
        batch_oracles: tuple[Path, ...],
    ) -> None:
        self.case_id = case_id
        self.batches = batches
        self.batch_oracles = batch_oracles
        self.successor_count = 0
        self.interventions = 0
        self.corrected = False
        self.worker_started = asyncio.Event()
        self.release_worker = asyncio.Event()
        self._building: GraphDispatchContext | None = None
        self._static = StaticGraphAgentFactory(
            AgentRunnerType.CODEX_SERVER,
            {"model": "scripted", "reasoning_effort": "low"},
            graph_tool_catalog=SelectedRunnerGraphToolCatalog(
                AgentRunnerType.CODEX_SERVER,
                {"model": "scripted", "reasoning_effort": "low"},
            ),
            runner_builder=self._build,
        )

    def plan_answer(self) -> dict[str, Any]:
        return {
            "summary": f"Execute {self.case_id} through bounded decision-v1 batches.",
            "batches": [
                {
                    "key": batch.key,
                    "objective": f"Create {batch.path} with the exact expected bytes.",
                    "scope": [batch.path],
                    "requirements": ["r1"],
                    "depends_on": list(batch.depends_on),
                    "acceptance": [f"The exact oracle for {batch.path} passes."],
                    "checks": [
                        {
                            "name": f"exact oracle for {batch.path}",
                            "command_definition": {
                                "id": f"joined-{batch.key}-oracle",
                                "cmd": str(self.batch_oracles[index]),
                            },
                        }
                    ],
                    "review_points": [f"Only the declared {batch.path} scope is changed."],
                }
                for index, batch in enumerate(self.batches)
            ],
        }

    def preflight(
        self,
        context: GraphDispatchContext,
        execution_context: ExecutionContext,
        *,
        graph_mcp_available: bool,
    ) -> None:
        self._static.preflight(context, execution_context, graph_mcp_available=graph_mcp_available)

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        self._building = context
        try:
            return self._static.create_runner(context)
        finally:
            self._building = None

    def _build(
        self,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        *,
        run_id: str,
        phase: str,
    ) -> AgentRunner:
        del agent_runner_config, run_id, phase
        if agent_runner_type != AgentRunnerType.CODEX_SERVER or self._building is None:
            raise JoinedQualificationError("joined runner factory lost its dispatch")
        return JoinedScriptedRunner(self, self._building)


class JoinedScriptedRunner:
    def __init__(self, factory: JoinedScriptedAgentFactory, dispatch: GraphDispatchContext) -> None:
        self._factory = factory
        self._dispatch = dispatch
        self._close_requested: set[str] = set()
        self._close_request_id: str | None = None

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            name="joined-decision-v1-scripted",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="Scripted work runs as a joined graph-executor coroutine.",
            ),
        )

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=10,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._dispatch.execution_id:
            raise JoinedQualificationError("close request did not match joined execution")
        self._close_requested.add(request.execution_id)
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"joined-scripted-{request.execution_id}",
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
        contract = context.submission_contract
        if contract is None or contract.interaction_contract != "decision-v1":
            raise JoinedQualificationError("joined qualification dispatched outside decision-v1")
        authored = [output for output in contract.outputs if output.required]
        if len(authored) != 1:
            raise JoinedQualificationError("joined decision requires exactly one authored output")
        output = authored[0]
        answer = await self._answer(context, output.semantic_role)
        submit = cast(Callable[[SubmissionInvocation], Awaitable[Any]], on_submit)
        acknowledgement = await submit(
            SubmissionInvocation(
                execution_id=context.execution_id or "missing-execution",
                answer_attempt_id="joined-answer-1",
                transport_channel="codex_dynamic_tool",
                transport_session_id=f"joined-{self._factory.case_id}",
                transport_request_id=f"request-{context.execution_id}",
                arguments={"outputs": {output.port: answer}},
            )
        )
        if acknowledgement.disposition != "durably_staged":
            raise JoinedQualificationError(acknowledgement.message)
        return ExecutionResult(
            success=True,
            completion_cause="terminal_answer_completed",
            completion_close_request_id=self._close_request_id,
        )

    async def _answer(self, context: ExecutionContext, family: str | None) -> dict[str, Any]:
        if family == "discovery_brief":
            return {
                "questions": ["Which exact files and dependency order satisfy this case?"],
                "rationale": "The committed fixture and mandatory checks define the boundary.",
                "paths_to_inspect": ["CASE_SPEC.md"],
            }
        if family == "implementation_plan":
            return self._factory.plan_answer()
        if family == "batch_decision":
            self._factory.successor_count += 1
            if self._factory.case_id == "blocked":
                return {
                    "disposition": "blocked",
                    "blocker": {
                        "reason": "Required operator input is absent.",
                        "needed_information": ["Provide the external approval token."],
                        "evidence": [],
                    },
                }
            if self._factory.case_id == "plan-amendment" and self._factory.successor_count == 1:
                return {
                    "disposition": "revise_plan",
                    "reason": "Independent review needs one additional acceptance obligation.",
                    "amendment": {
                        "refinements": [
                            {
                                "batch": "amended",
                                "acceptance": ["The amended acceptance obligation is verified."],
                            }
                        ],
                        "additional_batches": [],
                    },
                }
            return {
                "disposition": "proceed",
                "implementation_notes": "Implement the exact selected batch.",
            }
        if family == "work_result":
            await self._write_candidate(context)
            return {"status": "ready", "summary": "The bounded candidate is ready."}
        if family == "verification_decision":
            aliases = _aliases(context.prompt, "o")
            if not aliases:
                raise JoinedQualificationError("joined verifier has no obligations")
            failed = self._verification_should_fail()
            return {
                "findings": [
                    {
                        "obligation": alias,
                        "grade": "F" if failed else "A",
                        "reason": (
                            "The defective candidate or verifier negative fails this obligation."
                            if failed
                            else "The exact candidate and bound receipts satisfy this obligation."
                        ),
                        "evidence": [],
                    }
                    for alias in aliases
                ]
            }
        if family == "correction_decision":
            evidence = _aliases(context.prompt, "e")
            if not evidence:
                raise JoinedQualificationError(
                    "joined correction prompt has no offered evidence aliases"
                )
            if self._factory.case_id in {"defective-candidate", "defective-verifier"}:
                self._factory.interventions += 1
                return {
                    "disposition": "escalate",
                    "blocker": {
                        "reason": "The negative control must remain blocked.",
                        "needed_information": ["Operator disposition for the failed evidence."],
                        "evidence": evidence,
                    },
                }
            scope_aliases = _aliases(context.prompt, "s")
            if not scope_aliases:
                raise JoinedQualificationError(
                    "joined correction prompt has no offered scope-item aliases"
                )
            self._factory.interventions += 1
            return {
                "disposition": "corrective_work",
                "diagnosis": "The first candidate failed its exact mandatory evidence.",
                "remedy": "Repair only the selected batch output.",
                "scope_items_to_repair": scope_aliases,
                "evidence": evidence,
            }
        raise JoinedQualificationError(f"unexpected joined answer family {family!r}")

    async def _write_candidate(self, context: ExecutionContext) -> None:
        stage = self._dispatch.node_payload.get("semantic_stage")
        if self._factory.case_id == "cancellation-restart":
            self._factory.worker_started.set()
            await self._factory.release_worker.wait()
        batch_id = self._dispatch.node_payload.get("declared_batch_id")
        batch = next(
            (item for item in self._factory.batches if item.key == batch_id),
            self._factory.batches[0],
        )
        defective = self._factory.case_id in {"correction", "defective-candidate"} and (
            stage != "corrective_work"
        )
        target = Path(context.working_dir) / batch.path
        await asyncio.to_thread(
            _write_bytes, target, b"defective\n" if defective else batch.expected
        )
        if stage == "corrective_work":
            self._factory.corrected = True

    def _verification_should_fail(self) -> bool:
        stage = self._dispatch.node_payload.get("semantic_stage")
        if stage == "plan_verification":
            return False
        is_batch_verifier = (
            self._dispatch.node_payload.get("role") == "verifier" and stage == "effectful_batch"
        )
        if self._factory.case_id == "defective-verifier" and is_batch_verifier:
            return True
        if self._factory.case_id in {"correction", "defective-candidate"}:
            return is_batch_verifier and not self._factory.corrected
        return False

    async def request_terminal_answer_completion(self) -> None:
        return None

    async def cancel(self) -> None:
        self._factory.release_worker.set()

    def get_quota(self, fetcher: Any | None = None) -> Any | None:
        del fetcher
        return None


def _aliases(prompt: str, prefix: Literal["e", "o", "s"]) -> list[str]:
    return list(
        dict.fromkeys(
            [
                *re.findall(rf'"alias"\s*:\s*"({prefix}[1-9][0-9]*)"', prompt),
                *re.findall(rf'"({prefix}[1-9][0-9]*)"\s*:', prompt),
            ]
        )
    )


def _write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


__all__ = [
    "BatchSpec",
    "JoinedCaseId",
    "JoinedGitFixture",
    "JoinedQualificationError",
    "JoinedScriptedAgentFactory",
    "JoinedScriptedRunner",
    "SqliteGraphProbe",
    "create_joined_git_fixture",
    "create_oracle",
    "git",
]
