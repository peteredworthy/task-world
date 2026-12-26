"""Pure-kernel driver for decision-v1 plans.

An answer goes through the real decision compiler, and the compiled patch and
records through the real command applier, as they do when the kernel finalizes
an execution. So a test can reach any point of a plan without a database, a
runner or a dispatch. The runner boundary protocol (baseline, staging, witness)
is left out: executions here have no recorded boundary.
Load ``events`` into a store to continue from there through production dispatch.
"""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass, field, replace
from typing import Any

from orchestrator.git import PreparedSnapshot
from orchestrator.graph import (
    Actor,
    ActorKind,
    PatchCommandContext,
    compile_implementation_plan,
    CandidateRecord,
    EventEnvelope,
    FakeClock,
    GraphCommandContext,
    GraphProjection,
    SequentialIdGenerator,
    apply_command,
    ResolvedCorrectionDecisionContext,
    canonical_decision_answer,
    check_command_invocation,
    compile_decision,
    file_state_records_view,
    initial_projection,
    node_kinds_view,
    node_payload_view,
    node_states_view,
    output_record_payloads_view,
    reduce_event,
    resolve_decision_applicability,
    resolve_decision_context,
    resolve_verification_decision_context,
    validate_check_command_binding,
)
from orchestrator.graph_runtime import GraphDispatchContext
from orchestrator.graph_runtime.prompts import (
    _add_evaluated_record_citations,
    _evaluated_record_citations,
    _output_records_for_submit,
)
from tests.unit.graph_task_unit_harness import durable_event
from tests.unit.test_initial_planning_decision import _durable_initial_events

_OID = "a" * 40


def _snapshot(snapshot_id: str) -> PreparedSnapshot:
    return PreparedSnapshot(
        id=snapshot_id,
        ref=f"refs/orchestrator/snapshots/{snapshot_id}",
        commit_sha=_OID,
        tree_sha=_OID,
    )


def planned_batch(key: str = "core", **changes: Any) -> dict[str, Any]:
    return {
        "key": key,
        "objective": f"Implement the bounded {key} change.",
        "scope": ["src/core.py"],
        "requirements": ["r1"],
        "acceptance": [f"The {key} change is present."],
        "checks": [{"name": f"{key} check", "command_definition": {"argv": ["true"]}}],
        **changes,
    }


@dataclass
class DecisionRun:
    """A started decision-v1 run, driven one execution at a time."""

    run_config: dict[str, Any] = field(default_factory=dict)
    task_units: bool = True
    run_id: str = "initial-decision"
    baseline: PreparedSnapshot = field(default_factory=lambda: _snapshot("run-baseline"))
    clock: FakeClock = field(default_factory=FakeClock)
    ids: SequentialIdGenerator = field(default_factory=SequentialIdGenerator)
    events: list[EventEnvelope] = field(default_factory=list)
    projection: GraphProjection = field(default_factory=initial_projection)

    def start(self) -> DecisionRun:
        self.command(
            "seed_compiled_events",
            {
                "events": [
                    item.model_copy(update={"run_id": self.run_id})
                    for item in _durable_initial_events(
                        extra_run_config=self.run_config, task_units=self.task_units
                    )
                ]
            },
        )
        self.command("accept_run", {})
        self.command("start", {})
        return self

    def fork(self) -> DecisionRun:
        """An independent continuation from here, so tests can share a prefix."""
        return replace(self, clock=copy(self.clock), ids=copy(self.ids), events=[*self.events])

    def command(
        self,
        command_type: str,
        payload: dict[str, Any],
        context: GraphCommandContext | None = None,
    ) -> list[EventEnvelope]:
        """Apply one accepted command; positions match a durable store's."""
        emitted = apply_command(
            self.projection,
            self.events,
            command_type,
            payload,
            context
            or GraphCommandContext(run_id=self.run_id, current_graph_position=len(self.events)),
            self.clock,
            self.ids,
        )
        durable: list[EventEnvelope] = []
        for event in emitted:
            assert "rejected" not in event.event_type, (command_type, event.payload)
            event = durable_event(event, len(self.events) + 1)
            self.projection = reduce_event(self.projection, event, enforce_relationships=True)
            self.events.append(event)
            durable.append(event)
        return durable

    def nodes(self, stage: str, kind: str) -> list[str]:
        """The nodes of this stage and kind that have not run yet."""
        states = node_states_view(self.projection)
        return sorted(
            node_id
            for node_id, node_kind in node_kinds_view(self.projection).items()
            if node_kind == kind
            and states[node_id] in {"planned", "ready"}
            and (node_payload_view(self.projection, node_id) or {}).get("semantic_stage") == stage
        )

    def node(self, stage: str, kind: str) -> str:
        (node_id,) = self.nodes(stage, kind)
        return node_id

    def lease(self, node_id: str) -> GraphDispatchContext:
        granted = self.command(
            "schedule_tick",
            {
                "max_grants": 1,
                "lease_seconds": 3600,
                "base_snapshot_id": self.baseline.id,
                "priorities": {node_id: 100},
            },
        )
        lease = next(item.payload for item in granted if item.event_type == "lease_granted")
        assert lease["node_id"] == node_id, lease
        node = node_payload_view(self.projection, node_id)
        assert node is not None
        return GraphDispatchContext(
            run_id=self.run_id,
            node_id=node_id,
            node_kind=str(node["kind"]),
            node_role=str(node["role"]),
            node_payload=node,
            requirements=[],
            worktree_path="/tmp/decision-run",
            lease_id=str(lease["lease_id"]),
            lease_generation=int(lease["generation"]),
            execution_id=str(lease["execution_id"]),
            base_snapshot_id=str(lease["base_snapshot_id"]),
            dispatch_event_id=f"dispatch-{lease['execution_id']}",
            cache_authority_hash=str(lease["cache_authority_hash"]),
            graph_projection=self.projection,
            graph_events=list(self.events),
        )

    # -- executions ----------------------------------------------------------------

    def answer(
        self, node_id: str, answer: dict[str, Any], *, candidate: PreparedSnapshot | None = None
    ) -> list[EventEnvelope]:
        """Run one model-backed node to its accepted answer.

        A worker's ``candidate`` is the snapshot it leaves behind.
        """
        context = self.lease(node_id)
        execution = _execution(context)
        self.command("acknowledge_start", execution)
        applicability = resolve_decision_applicability(self.projection, node_id)
        assert applicability is not None
        family = applicability.family
        canonical = canonical_decision_answer(family, answer)
        ops: list[dict[str, Any]] = []
        completion = "completed"
        if family == "implementation_plan":
            plan = compile_implementation_plan(
                self.projection,
                node_id=node_id,
                execution_id=context.execution_id,
                answer=canonical,
            )
            patch_id, actor_role, ops = plan.patch_id, "controller", list(plan.ops)
            records = [plan.semantic_record.model_dump(mode="json", by_alias=True)]
        else:
            compiled = compile_decision(
                self.projection,
                node_id=node_id,
                decision_request_id=f"request-{context.execution_id}",
                base_graph_position=len(self.events),
                answer=canonical,
            )
            patch_id, actor_role = compiled.patch_id, "planner"
            completion = compiled.completion_state
            records = [
                item.model_dump(mode="json", by_alias=True) for item in compiled.output_records
            ]
            if family == "work_result":
                staged = candidate or _snapshot(f"staged-{context.execution_id}")
                records += [*_output_records_for_submit(context, []), _file_state(context, staged)]
            elif family != "verification_decision":
                ops = list(compiled.ops)
        accepted: list[EventEnvelope] = []
        if ops:
            accepted += self.command(
                "submit_patch",
                {"patch_id": patch_id, "base_graph_position": len(self.events), "ops": ops},
                PatchCommandContext(
                    run_id=self.run_id,
                    current_graph_position=len(self.events),
                    actor=Actor(
                        kind=ActorKind.CONTROLLER, id="decision-compiler", role="decision-compiler"
                    ),
                    proposed_by_node_id=node_id,
                    actor_role=actor_role,
                ),
            )
        accepted += self.command(
            "submit_callback",
            {
                **execution,
                "base_snapshot_id": context.base_snapshot_id,
                "observed_graph_position": len(self.events),
                "idempotency_key": f"request-{context.execution_id}:submit",
                "payload": {"output_records": records},
                "new_state": completion,
            },
        )
        return accepted

    def verify(
        self,
        node_id: str,
        grade: str = "A",
        reason: str = "The exact bound evidence was assessed.",
    ) -> list[EventEnvelope]:
        """Grade every obligation the verifier is offered; `reason` explains the first."""
        obligations = resolve_verification_decision_context(
            self.projection, node_id
        ).obligation_table
        return self.answer(
            node_id,
            {
                "findings": [
                    {
                        "obligation": item.alias,
                        "grade": grade,
                        "reason": reason if index == 0 else "Assessed with the first obligation.",
                        "evidence": [],
                    }
                    for index, item in enumerate(obligations)
                ]
            },
        )

    def check(
        self, node_id: str, status: str = "passed", *, stdout: str = ""
    ) -> list[EventEnvelope]:
        """Record the result of one runtime-owned check."""
        context = self.lease(node_id)
        self.command("acknowledge_start", _execution(context))
        node = context.node_payload
        command = validate_check_command_binding(node, self.events, projection=self.projection)
        assert command is not None
        invocation = check_command_invocation(command)
        assert invocation is not None
        citations = _evaluated_record_citations(context)
        candidate = output_record_payloads_view(self.projection)[
            citations["candidate_record_ids"][-1]
        ]
        assert isinstance(candidate, CandidateRecord)
        source = file_state_records_view(self.projection)[candidate.file_state_record_ids[-1]]
        assert source.git is not None
        checkout = f"/tmp/{context.execution_id}"
        record = _add_evaluated_record_citations(
            {
                "record_id": f"check-{context.execution_id}",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": node_id,
                "port": "check_result",
                "schema": "CheckResult",
                "candidate_id": candidate.candidate_id,
                "task_region_id": str(node.get("task_region_id") or node_id),
                "attempt_number": int(node.get("attempt_number", 0)),
                "value": {
                    "status": status,
                    "classification": status,
                    "command_id": str(command.get("id") or node_id),
                    "command_binding": command.get("command_binding")
                    or node.get("command_binding"),
                    "command_text": invocation[1],
                    "command": command,
                    "worktree_path": context.worktree_path,
                    "source_worktree_path": context.worktree_path,
                    "execution_worktree_path": checkout,
                    "base_snapshot_id": context.base_snapshot_id,
                    "execution_snapshot_id": source.snapshot_id,
                    "execution_snapshot_ref": source.git.ref,
                    "execution_id": context.execution_id,
                    "exit_code": 0 if status == "passed" else 1,
                    "duration_ms": 0,
                    "stdout_tail": stdout,
                    "stderr_tail": "",
                    "stdout_truncated": False,
                    "stderr_truncated": False,
                    "timeout_seconds": float(command.get("timeout_seconds", 300)),
                    "environment_policy": {
                        "cwd": checkout,
                        "env": "inherited",
                        "shell": invocation[2],
                        "source_worktree_path": context.worktree_path,
                        "snapshot_id": source.snapshot_id,
                        "dependency_provisioning": [],
                    },
                    "source": command.get("source") or "node_command_definition",
                },
            },
            citations,
            value=True,
        )
        return self.command(
            "submit_callback",
            {
                **_execution(context),
                "base_snapshot_id": context.base_snapshot_id,
                "observed_graph_position": context.graph_position,
                "idempotency_key": f"check-{context.execution_id}",
                "new_state": "completed",
                "complete_node": True,
                "payload": {"output_records": [record]},
            },
        )

    def propose_plan(self, *batches: dict[str, Any]) -> DecisionRun:
        """Discover a plan of these batches and leave it for independent review."""
        self.answer(
            "planner-plan",
            {
                "questions": [],
                "rationale": "The specification fully describes the work.",
                "paths_to_inspect": [self.run_config.get("feature_spec_path", "docs/spec.md")],
            },
        )
        self.answer(
            self.node("discovery", "worker"),
            {"summary": "A bounded delivery plan.", "batches": list(batches)},
        )
        return self

    def plan(self, *batches: dict[str, Any]) -> DecisionRun:
        """Discover and independently accept a plan of these batches."""
        self.propose_plan(*batches)
        self.verify(self.node("plan_verification", "verifier"))
        return self

    def release_batch(self, planner: str | None = None) -> list[EventEnvelope]:
        """Let the successor planner release the next batch of the accepted plan."""
        return self.answer(
            planner or self.node("successor_planning", "planner"),
            {"disposition": "proceed", "implementation_notes": "Deliver the next batch."},
        )

    def work(self, node_id: str, *, candidate: PreparedSnapshot | None = None) -> None:
        self.answer(
            node_id,
            {"status": "ready", "summary": "The candidate is ready."},
            candidate=candidate,
        )

    def request_correction(self, node_id: str) -> list[EventEnvelope]:
        """Ask for the whole failed batch to be repaired, citing all bound evidence."""
        context = resolve_decision_context(self.projection, node_id)
        assert isinstance(context, ResolvedCorrectionDecisionContext)
        return self.answer(
            node_id,
            {
                "disposition": "corrective_work",
                "diagnosis": "The review rejected the candidate.",
                "remedy": "Repair the candidate within the approved scope.",
                "scope_items_to_repair": list(context.scope_item_aliases()),
                "evidence": sorted(dict(context.evidence_aliases.object_items())),
            },
        )

    def amend_failed_batch(self, key: str, *checks: dict[str, Any]) -> str:
        """Add checks to a rejected batch by a verified plan amendment, then release it.

        Returns the planner that releases the rework.
        """
        (gap,) = (
            node_id
            for node_id in self.nodes("gap_planning", "planner")
            if node_id.startswith("planner-gap-batch-")
        )
        self.answer(
            gap,
            {
                "disposition": "plan_revision",
                "reason": "The rejected batch needs an executable inspection.",
                "amendment": {
                    "refinements": [
                        {
                            "batch": key,
                            "checks": [
                                {"name": f"added check {index}", "command_definition": command}
                                for index, command in enumerate(checks, 1)
                            ],
                        }
                    ]
                },
            },
        )
        self.verify(self.node("plan_verification", "verifier"))
        successor = self.node("successor_planning", "planner")
        self.release_batch(successor)
        return successor

    def final_gate(self) -> list[EventEnvelope]:
        (node_id,) = (
            node_id
            for node_id, kind in node_kinds_view(self.projection).items()
            if kind == "final_gate" and node_states_view(self.projection)[node_id] != "retired"
        )
        execution = _execution(self.lease(node_id))
        self.command("acknowledge_start", execution)
        del execution["execution_id"]
        return self.command("evaluate_final_gate", execution)

    def record(self, producer: str, record_type: str) -> Any:
        """The latest accepted record of this type from one node."""
        return max(
            (
                item
                for item in output_record_payloads_view(self.projection).values()
                if item.producer_node_id == producer and item.record_type == record_type
            ),
            key=lambda item: item.graph_position or 0,
        )


def _execution(context: GraphDispatchContext) -> dict[str, Any]:
    return {
        "node_id": context.node_id,
        "execution_id": context.execution_id,
        "lease_id": context.lease_id,
        "lease_generation": context.lease_generation,
    }


def _file_state(context: GraphDispatchContext, snapshot: PreparedSnapshot) -> dict[str, Any]:
    return {
        "record_id": f"file-state-{context.execution_id}",
        "record_kind": "file_state",
        "record_type": "file_state",
        "producer_node_id": context.node_id,
        "port": "file_state",
        "schema": "FileStateRecord",
        "snapshot_id": snapshot.id,
        "base_snapshot_id": context.base_snapshot_id,
        "verdict": "captured",
        "git": {
            "commit_sha": snapshot.commit_sha,
            "tree_sha": snapshot.tree_sha,
            "ref": snapshot.ref,
            "no_commit_reason": None,
        },
        "paths": [],
    }
