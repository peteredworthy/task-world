"""Pure-kernel driver and invariant oracle for task-unit revision loops.

The harness compiles a routine with task units, then drives it through the real
command applier and projection reducer. It never touches a database or a
runner. A scripted outcome per evaluator decides each verdict.

The oracle checks invariants I1-I7 from
docs/plans/2026-11-29-task-revision-loop.md after every command.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from orchestrator.config import RoutineConfig
from orchestrator.graph import (
    EventEnvelope,
    boundary_manifest_hash,
    project_node_max_attempts,
    recovery_proof_hash,
    FakeClock,
    GraphCommandContext,
    GraphProjection,
    SequentialIdGenerator,
    TaskUnitFacts,
    apply_command,
    compile_routine,
    initial_projection,
    node_kinds_view,
    node_payload_view,
    project_graph_projection_snapshot,
    node_states_view,
    output_record_payloads_view,
    reduce_event,
    task_units_view,
)

Verdict = Literal["pass", "fail"]
TERMINAL_UNIT_STATES = frozenset({"closed", "exhausted"})
_TREE = "a" * 40
_FINGERPRINT = "sha256:" + "f" * 64


def changed_path_entries(prefix: str, count: int) -> list[dict[str, str]]:
    """`count` new files under `prefix`, as a runner boundary manifest lists them."""
    return [
        {
            "path": f"{prefix}/file-{index:04d}.txt",
            "kind": "untracked",
            "status": "added",
            "fingerprint": _FINGERPRINT,
            "file_type": "file",
        }
        for index in range(count)
    ]


def unit_routine(
    *,
    steps: int = 2,
    revision_budget: int = 3,
    rubric: bool = True,
    checks: tuple[str, ...] = ("lint",),
) -> RoutineConfig:
    """A routine whose every step has one task with a verifier and checks."""
    tasks_by_step = []
    for index in range(1, steps + 1):
        task: dict[str, Any] = {
            "id": f"T-{index:02d}",
            "title": f"Task {index}",
            "retry": {"max_attempts": revision_budget},
        }
        if rubric:
            task["verifier"] = {"rubric": [{"id": "R1", "text": "Does the change work?"}]}
            task["requirements"] = [{"id": "REQ-1", "desc": "The change works"}]
        if checks:
            task["auto_verify"] = {
                "items": [{"id": check_id, "cmd": "true"} for check_id in checks]
            }
        tasks_by_step.append({"id": f"S-{index:02d}", "title": f"Step {index}", "tasks": [task]})
    return RoutineConfig(id="unit-loop", name="Unit loop", steps=tasks_by_step)


@dataclass
class CommandResult:
    command_type: str
    events: list[EventEnvelope]


@dataclass
class UnitRun:
    """A seeded, started run driven one command at a time."""

    routine: RoutineConfig
    run_id: str = "unit-run"
    clock: FakeClock = field(default_factory=FakeClock)
    ids: SequentialIdGenerator = field(default_factory=SequentialIdGenerator)
    events: list[EventEnvelope] = field(default_factory=list)
    projection: GraphProjection = field(default_factory=initial_projection)
    after_command: list[Callable[[UnitRun, CommandResult], None]] = field(default_factory=list)
    # False compiles the legacy graph: no units, controller-created recovery.
    task_units: bool = True
    leases: dict[str, dict[str, Any]] = field(default_factory=dict)
    _snapshot_counter: int = 0

    def start(self) -> UnitRun:
        compiled = compile_routine(
            self.routine, self.clock, self.ids, run_id=self.run_id, task_units=self.task_units
        )
        self.command("seed_compiled_events", {"events": compiled})
        self.command("accept_run", {})
        self.command("start", {})
        return self

    def command(self, command_type: str, payload: dict[str, Any]) -> CommandResult:
        context = GraphCommandContext(
            run_id=self.run_id, current_graph_position=len(self.events) - 1
        )
        emitted = apply_command(
            self.projection, self.events, command_type, payload, context, self.clock, self.ids
        )
        positioned: list[EventEnvelope] = []
        for event in emitted:
            event = durable_event(event, len(self.events))
            self.projection = reduce_event(self.projection, event, enforce_relationships=True)
            self.events.append(event)
            positioned.append(event)
        result = CommandResult(command_type, positioned)
        for check in self.after_command:
            check(self, result)
        return result

    # -- driving -----------------------------------------------------------------

    def tick(self) -> list[str]:
        """Grant leases and acknowledge them. Returns the newly leased node ids."""
        result = self.command("schedule_tick", {"max_grants": 10, "lease_seconds": 600})
        leased: list[str] = []
        for event in result.events:
            if event.event_type != "lease_granted":
                continue
            node_id = str(event.payload["node_id"])
            self.leases[node_id] = dict(event.payload)
            acknowledged = self.command(
                "acknowledge_start",
                {
                    "node_id": node_id,
                    "lease_id": event.payload["lease_id"],
                    "lease_generation": event.payload["generation"],
                    "execution_id": event.payload["execution_id"],
                },
            )
            assert not _rejections(acknowledged.events), acknowledged.events
            leased.append(node_id)
        return leased

    def deliver(
        self,
        node_id: str,
        *,
        verdict: Verdict = "pass",
        candidate_id: str | None = None,
        incomplete_message: str | None = None,
        changed_paths: int = 0,
    ) -> CommandResult:
        """Complete one leased node with scripted records.

        `incomplete_message` delivers a worker's unfinished work as an
        incomplete candidate, as the runtime does after a clean exit without
        a submit. `changed_paths` gives a worker's file state that many new
        files; a few hundred is past the inline envelope limit (defect 3).
        """
        lease = self.leases.pop(node_id)
        self._snapshot_counter += 1
        payload = member_delivery_payload(
            self.projection,
            node_id,
            lease,
            verdict=verdict,
            sequence=self._snapshot_counter,
            observed_graph_position=len(self.events) - 1,
            candidate_id=candidate_id,
            incomplete_message=incomplete_message,
            changed_paths=changed_paths,
        )
        return self.command("submit_callback", payload)

    def crash(self, node_id: str, *, changed_paths: int = 0) -> list[CommandResult]:
        """Kill a leased node's runner after it changed `changed_paths` files.

        Runs the runtime's crash protocol: record the execution's baseline,
        request recovery as `runner_died`, then complete the restore by
        removing the new files. The node retries on its crash budget.
        """
        lease = self.leases.pop(node_id)
        execution = {
            "execution_id": str(lease["execution_id"]),
            "node_id": node_id,
            "lease_id": str(lease["lease_id"]),
            "lease_generation": int(lease["generation"]),
        }
        baseline_snapshot_id = str(lease["base_snapshot_id"])
        cache_authority = str(lease["cache_authority_hash"])
        results = [
            self.command(
                "record_runner_baseline",
                {
                    **execution,
                    "baseline_snapshot_id": baseline_snapshot_id,
                    "baseline_snapshot_ref": f"refs/orchestrator/snapshots/{baseline_snapshot_id}",
                    "baseline_commit_sha": _TREE,
                    "baseline_tree_sha": _TREE,
                    "entries": [],
                    "boundary_hash": boundary_manifest_hash(_TREE, [], [], cache_authority),
                    "cache_authority_hash": cache_authority,
                    "cache_roots": [],
                },
            )
        ]
        final_entries = changed_path_entries(f"crash-{execution['execution_id']}", changed_paths)
        requested = self.command(
            "request_runner_recovery",
            {
                **execution,
                "reason": "runner_died",
                "max_attempts": project_node_max_attempts(self.projection)[node_id],
                "retry_after_recovery": True,
                "final_tree_sha": _TREE,
                "boundary_hash": boundary_manifest_hash(_TREE, final_entries, [], cache_authority),
                "boundary_entries": final_entries,
                "cache_authority_hash": cache_authority,
            },
        )
        results.append(requested)
        request = next(
            event.payload
            for event in requested.events
            if event.event_type == "runner_recovery_requested"
        )
        paths = [str(path) for path in request["paths"]]
        recovery = {
            **execution,
            "recovery_id": str(request["recovery_id"]),
            "baseline_snapshot_id": str(request["baseline_snapshot_id"]),
            "baseline_tree_sha": str(request["baseline_tree_sha"]),
        }
        proof = recovery_proof_hash(
            requested_paths=tuple(paths),
            restored_paths=(),
            removed_paths=tuple(paths),
            **recovery,
        )
        results.append(
            self.command(
                "complete_runner_recovery",
                {
                    **recovery,
                    "requested_paths": paths,
                    "proof_hash": proof,
                    "restored_paths": [],
                    "removed_paths": paths,
                },
            )
        )
        return results

    # -- reading -----------------------------------------------------------------

    def unit_for(self, node_id: str) -> TaskUnitFacts:
        for facts in task_units_view(self.projection).values():
            if node_id in facts.unit.member_node_ids:
                return facts
        raise AssertionError(f"{node_id} is not a unit member")

    def units(self) -> dict[str, TaskUnitFacts]:
        return task_units_view(self.projection)

    def states(self) -> dict[str, str]:
        return node_states_view(self.projection)


def member_delivery_payload(
    projection: GraphProjection,
    node_id: str,
    lease: dict[str, Any],
    *,
    verdict: Verdict,
    sequence: int,
    observed_graph_position: int,
    candidate_id: str | None = None,
    incomplete_message: str | None = None,
    changed_paths: int = 0,
) -> dict[str, Any]:
    """Build the submit_callback payload a unit member's runner would send.

    An escalation planner (`oversight` node) delivers a recovery plan: a
    passing verdict asks for one more attempt with guidance (`retry`), a
    failing one hands the unit to the operator (`pause`).
    """
    kind = node_kinds_view(projection)[node_id]
    if kind == "oversight":
        return _callback_payload(
            node_id,
            lease,
            observed_graph_position,
            [_escalation_plan_record(node_id, sequence, verdict)],
        )
    region_id, worker_node_id, revision, current = _member_task(projection, node_id)
    if kind == "worker":
        records = _worker_records(
            node_id, region_id, revision, lease, sequence, current, candidate_id
        )
        if changed_paths:
            records[1]["paths"] = [
                {"path": entry["path"], "status": "added"}
                for entry in changed_path_entries(str(records[1]["record_id"]), changed_paths)
            ]
        if incomplete_message is not None:
            records[0]["value"] = {"summary": incomplete_message, "status": "incomplete"}
    elif kind == "check":
        records = [_check_record(node_id, region_id, current, revision, lease, verdict)]
    elif kind == "verifier":
        requirement_id = _requirement_id(projection, worker_node_id)
        records = [_verification_record(node_id, region_id, current, requirement_id, verdict)]
    else:
        raise AssertionError(f"{node_id} is not a task member")
    return _callback_payload(node_id, lease, observed_graph_position, records)


def _member_task(projection: GraphProjection, node_id: str) -> tuple[str, str, int, str]:
    """Return (region, worker, revision, current candidate) for a task member.

    A unit supplies them. A legacy graph has no unit: the region is the
    node's own and the candidate is the worker's compile-time candidate.
    """
    facts = next(
        (
            facts
            for facts in task_units_view(projection).values()
            if node_id in facts.unit.member_node_ids
        ),
        None,
    )
    if facts is not None:
        unit = facts.unit
        return facts.unit_id, unit.worker_node_id, unit.revision, unit.current_candidate_id
    region_id = str((node_payload_view(projection, node_id) or {})["task_region_id"])
    worker_node_id = next(
        other
        for other, kind in node_kinds_view(projection).items()
        if kind == "worker"
        and (node_payload_view(projection, other) or {}).get("task_region_id") == region_id
    )
    worker = node_payload_view(projection, worker_node_id) or {}
    return region_id, worker_node_id, 1, str(worker["candidate_id"])


ESCALATION_GUIDANCE = "Implement the missing behaviour before polishing."


def _escalation_plan_record(node_id: str, sequence: int, verdict: Verdict) -> dict[str, Any]:
    retry = verdict == "pass"
    return {
        "record_id": f"escalation-plan-{node_id}-{sequence}",
        "record_kind": "output",
        "record_type": "recovery_plan",
        "producer_node_id": node_id,
        "port": "recovery_plan",
        "schema": "RecoveryPlan",
        "value": {
            "action": "retry" if retry else "pause",
            "responsible_actor": "escalation_planner",
            "graph_changes": [],
            "reason": ESCALATION_GUIDANCE if retry else "The task needs a decision about scope.",
        },
    }


def _callback_payload(
    node_id: str,
    lease: dict[str, Any],
    observed_graph_position: int,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "node_id": node_id,
        "execution_id": lease["execution_id"],
        "lease_id": lease["lease_id"],
        "lease_generation": lease["generation"],
        "base_snapshot_id": lease["base_snapshot_id"],
        "observed_graph_position": observed_graph_position,
        "idempotency_key": f"callback-{node_id}-{lease['execution_id']}",
        "new_state": "completed",
        "complete_node": True,
        "payload": {
            "payload_hash": f"hash-{node_id}-{lease['execution_id']}",
            "output_records": records,
        },
    }


def _worker_records(
    node_id: str,
    unit_id: str,
    revision: int,
    lease: dict[str, Any],
    sequence: int,
    current: str,
    candidate_id: str | None,
) -> list[dict[str, Any]]:
    candidate = candidate_id or current
    # Candidate record ids equal candidate ids, as the runtime submits them.
    # A deliberately stale candidate gets its own record id so the test
    # exercises the unit rule, not duplicate-record replay detection.
    record_id = candidate if candidate_id is None else f"{candidate}-stale"
    return [
        {
            "record_id": record_id,
            "record_kind": "output",
            "producer_node_id": node_id,
            "port": "candidate",
            "schema": "ImplementationCandidate",
            "candidate_id": candidate,
            "task_region_id": unit_id,
            "attempt_number": revision,
            "value": {"summary": f"revision {revision}"},
        },
        {
            "record_id": f"file-state-{sequence}-{candidate}",
            "record_kind": "file_state",
            "producer_node_id": node_id,
            "port": "file_state",
            "schema": "FileStateRecord",
            "candidate_id": candidate,
            "task_region_id": unit_id,
            "snapshot_id": f"snapshot-{sequence}-{candidate}",
            "base_snapshot_id": str(lease["base_snapshot_id"]),
            "verdict": "captured",
        },
    ]


def _requirement_id(projection: GraphProjection, worker_node_id: str) -> str:
    prefix = f"requirement-{worker_node_id.removeprefix('worker-')}-"
    return next(
        record.value.id
        for record in output_record_payloads_view(projection).values()
        if record.record_type == "requirement_record" and record.producer_node_id.startswith(prefix)
    )


def _verification_record(
    node_id: str, task_region_id: str, candidate_id: str, requirement_id: str, verdict: Verdict
) -> dict[str, Any]:
    outcome = "passed" if verdict == "pass" else "failed"
    grade: dict[str, Any] = {"requirement_id": requirement_id}
    if verdict == "pass":
        grade["grade"] = "A"
    else:
        grade.update(grade="C", reason="the change does not do what the task asks")
    return {
        "record_id": f"verification-{node_id}-{candidate_id}",
        "record_kind": "verification",
        "producer_node_id": node_id,
        "port": "verification_report",
        "schema": "VerificationReport",
        "candidate_id": candidate_id,
        "task_region_id": task_region_id,
        "outcome": outcome,
        "value": {"outcome": outcome, "grades": [grade]},
    }


def _check_record(
    node_id: str,
    task_region_id: str,
    candidate_id: str,
    revision: int,
    lease: dict[str, Any],
    verdict: Verdict,
) -> dict[str, Any]:
    status = "passed" if verdict == "pass" else "failed"
    return {
        "record_id": f"check-result-{node_id}-{candidate_id}",
        "record_kind": "output",
        "record_type": "check_result",
        "producer_node_id": node_id,
        "port": "check_result",
        "schema": "CheckResult",
        "candidate_id": candidate_id,
        "task_region_id": task_region_id,
        "attempt_number": revision,
        "value": {
            "status": status,
            "classification": status,
            "command_id": f"command-{node_id}",
            "command_binding": None,
            "command_text": "true",
            "command": {"id": f"command-{node_id}", "argv": ["true"]},
            "worktree_path": "/tmp/unit-run",
            "base_snapshot_id": str(lease["base_snapshot_id"]),
            "execution_id": str(lease["execution_id"]),
            "exit_code": 0 if verdict == "pass" else 1,
            "duration_ms": 0,
            "stdout_tail": "",
            "stderr_tail": "" if verdict == "pass" else "lint failed",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "timeout_seconds": 60.0,
            "environment_policy": {"cwd": "/tmp/unit-run", "env": "inherited", "shell": False},
        },
    }


def durable_event(event: EventEnvelope, position: int) -> EventEnvelope:
    """Stamp the positions the durable event store assigns on append."""
    payload = dict(event.payload)
    if event.event_type in {"output_record_accepted", "file_state_accepted"}:
        payload.setdefault("graph_position", position)
    if event.event_type == "input_bound" and int(payload.get("bound_at_position") or 0) <= 0:
        payload["bound_at_position"] = position
        payload["record_bound_positions"] = {
            **{record_id: position for record_id in payload["record_ids"]},
            **dict(payload.get("record_bound_positions") or {}),
        }
    return event.model_copy(update={"position": position, "payload": payload})


def _rejections(events: list[EventEnvelope]) -> list[EventEnvelope]:
    return [
        event
        for event in events
        if event.event_type in {"command_rejected", "callback_rejected_conflict"}
    ]


def rejections(result: CommandResult) -> list[EventEnvelope]:
    return _rejections(result.events)


ACTIVE_STATES = frozenset({"planned", "blocked", "ready", "leased", "running", "suspended"})
EXECUTABLE_KINDS = frozenset({"worker", "verifier", "check", "planner", "gap_planner"})


@dataclass
class UnitInvariantOracle:
    """Checks I1-I7 after every command. Install with `run.after_command.append`."""

    completed_members: set[str] = field(default_factory=set)
    candidates_by_unit: dict[str, list[str]] = field(default_factory=dict)
    expected_worker_base: dict[str, str] = field(default_factory=dict)
    previous: dict[str, Any] = field(default_factory=dict)
    checked_topology: bool = False

    def __call__(self, run: UnitRun, result: CommandResult) -> None:
        units = run.units()
        member_unit = {
            node_id: unit_id
            for unit_id, facts in units.items()
            for node_id in facts.unit.member_node_ids
        }
        evaluator_records = self._evaluator_record_ids(run, units)
        opened: dict[str, int] = {}
        for event in result.events:
            payload = event.payload
            node_id = payload.get("node_id")
            if event.event_type == "node_state_changed" and node_id in member_unit:
                # I1: a unit member never leaves completed.
                assert (
                    node_id not in self.completed_members or payload["new_state"] == "completed"
                ), f"I1: {node_id} left completed for {payload['new_state']}"
                if payload["new_state"] == "completed":
                    self.completed_members.add(str(node_id))
            if event.event_type == "task_revision_opened":
                unit_id = str(payload["unit_id"])
                opened[unit_id] = opened.get(unit_id, 0) + 1
                base = payload.get("base_snapshot_id")
                if isinstance(base, str):
                    self.expected_worker_base[units[unit_id].unit.worker_node_id] = base
            if event.event_type == "lease_granted" and node_id in self.expected_worker_base:
                # I5: revision N+1 starts from candidate N's snapshot.
                expected = self.expected_worker_base.pop(str(node_id))
                assert payload["base_snapshot_id"] == expected, (
                    f"I5: {node_id} leased on {payload['base_snapshot_id']}, expected {expected}"
                )
            if event.event_type == "output_record_accepted" and payload.get("port") == "candidate":
                unit_id = member_unit.get(str(payload.get("producer_node_id")))
                if unit_id is not None:
                    # I4: candidate ids are unique per unit and name a revision.
                    seen = self.candidates_by_unit.setdefault(unit_id, [])
                    candidate_id = str(payload["candidate_id"])
                    assert candidate_id not in seen, f"I4: {unit_id} reused {candidate_id}"
                    prefix = units[unit_id].unit.candidate_id_prefix
                    assert candidate_id.startswith(prefix), f"I4: {candidate_id} lacks {prefix}"
                    seen.append(candidate_id)
            if (
                event.event_type == "output_record_accepted"
                and payload.get("producer_node_id") in member_unit
                and payload.get("port") in {"verification_report", "check_result"}
            ):
                # I4: every evaluator record judges the unit's current candidate.
                unit_id = member_unit[str(payload["producer_node_id"])]
                current = self.previous.get(unit_id, units[unit_id]).unit.current_candidate_id
                assert payload.get("candidate_id") == current, (
                    f"I4: {payload['producer_node_id']} judged {payload.get('candidate_id')}, "
                    f"current is {current}"
                )
            if event.event_type == "node_created":
                region = payload.get("task_region_id")
                # I7: nothing executable is added inside an already declared unit region.
                assert not (region in self.previous and payload.get("kind") in EXECUTABLE_KINDS), (
                    f"I7: {payload.get('node_id')} created inside unit region {region}"
                )
                # I3: no recovery planner is created for a unit's evaluations.
                assert payload.get("recovery_of_record_id") not in evaluator_records, (
                    f"I3: recovery planner {payload.get('node_id')} created for a unit record"
                )

        for unit_id, facts in units.items():
            unit = facts.unit
            states = facts.member_states
            all_submitted = all(state == "submitted" for state in states.values())
            # I2: members are completed if and only if the region is accepted.
            if any(state == "completed" for state in states.values()):
                assert unit.status == "closed", f"I2: {unit_id} has completed members while open"
            if unit.status == "closed":
                assert all(state == "completed" for state in states.values()), (
                    f"I2: closed {unit_id} has members {states}"
                )
                assert facts.task_state == "accepted", f"I2: closed {unit_id} not accepted"
            if facts.task_state == "accepted" and unit.status == "open":
                assert not all_submitted, f"I2: {unit_id} accepted but left undecided"
            # I3: an incomplete delivery never strands the unit either.
            if (
                facts.latest_candidate_incomplete
                and unit.status == "open"
                and facts.latest_candidate_id == unit.current_candidate_id
            ):
                assert states.get(unit.worker_node_id) != "submitted", (
                    f"I3: {unit_id} kept an incomplete candidate undecided"
                )
            # I3: a failing result never strands the unit.
            if facts.failing_record_ids and unit.status == "open":
                assert not all_submitted, (
                    f"I3: {unit_id} failed {facts.failing_record_ids} but was neither "
                    "reopened nor exhausted"
                )
            # I6: revisions move one at a time and only through task_revision_opened.
            assert unit.revision <= unit.revision_budget, f"I6: {unit_id} over budget"
            before = self.previous.get(unit_id)
            if before is not None:
                assert unit.revision - before.unit.revision == opened.get(unit_id, 0) <= 1, (
                    f"I6: {unit_id} moved {before.unit.revision}->{unit.revision}"
                )

        # I3 as the driver sees it: no open unit is left delivered and undecided.
        snapshot = project_graph_projection_snapshot(run.events, projection=run.projection)
        assert not snapshot.undecided_units, f"I3: undecided units {snapshot.undecided_units}"

        if not self.checked_topology and units:
            self._check_topology(run, units)
            self.checked_topology = True
        self.previous = dict(units)

    def _evaluator_record_ids(self, run: UnitRun, units: dict[str, Any]) -> set[str]:
        evaluators = {
            node_id for facts in units.values() for node_id in facts.unit.evaluator_node_ids
        }
        return {
            record_id
            for record_id, record in output_record_payloads_view(run.projection).items()
            if record.producer_node_id in evaluators
        }

    def _check_topology(self, run: UnitRun, units: dict[str, Any]) -> None:
        from orchestrator.graph import edges_view, node_task_regions_view

        regions = node_task_regions_view(run.projection)
        members = {node_id for facts in units.values() for node_id in facts.unit.member_node_ids}
        for edge in edges_view(run.projection).values():
            if edge.dependency_type != "state_dependency":
                continue
            # I7: step order leaves a unit only from its members.
            if regions.get(edge.from_node_id) in units:
                assert edge.from_node_id in members, (
                    f"I7: step-order edge leaves unit region from non-member {edge.from_node_id}"
                )


def drive(
    run: UnitRun,
    verdict_for: Callable[[UnitRun, str], Verdict],
    *,
    max_rounds: int = 60,
) -> None:
    """Tick and deliver until nothing new is leased."""
    for _ in range(max_rounds):
        leased = run.tick()
        if not leased:
            return
        for node_id in leased:
            kind = node_kinds_view(run.projection)[node_id]
            verdict = "pass" if kind == "worker" else verdict_for(run, node_id)
            result = run.deliver(node_id, verdict=verdict)
            assert not rejections(result), [event.payload for event in rejections(result)]
    raise AssertionError(f"run did not quiesce within {max_rounds} rounds")
