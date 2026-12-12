"""Task-unit revision policy applied to every graph command's output.

A task unit is a worker and the evaluators (verifier and checks) that judge its
candidate. Members deliver into `submitted`, not `completed`. Once every member
of the current revision has delivered, the unit decides in the same command:

- the region is accepted: the unit closes and every member becomes `completed`;
- an evaluator failed and budget remains: the unit reopens. The worker returns
  to `planned` with the next candidate id and candidate N as its base snapshot,
  and the evaluators return to `planned` with their candidate inputs released;
- an evaluator failed and the budget is spent: the unit is exhausted and its
  members stay `submitted`, so nothing downstream starts;

Builder checkpoints are handled by the runner boundary. The policy still
recognizes staged `incomplete_submission` candidates from older runs.

Applying the policy at the single command choke point means no producer of a
completion event (callbacks, runner finalization, recovery) needs to know about
units, and `completed` keeps one meaning: accepted and final.
"""

from collections.abc import Callable, Mapping
from typing import Any

from orchestrator.graph.command_models import CommandInvocation, ResolveTaskUnitCommand
from orchestrator.graph.event_emission import command_rejected
from orchestrator.graph.models import Actor, EventEnvelope
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    TaskUnitFacts,
    edges_view,
    node_payload_view,
    run_state,
    task_unit_member_ids_view,
    task_units_view,
)
from orchestrator.graph.retry_policy import DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS
from orchestrator.graph.projections import reduce_event


EventFactory = Callable[[str, dict[str, Any]], EventEnvelope]

# Events whose effects can change whether a unit is ready to decide, or how.
_DECISION_TRIGGER_EVENT_TYPES = frozenset(
    {
        "appeal_opened",
        "approval_decision_recorded",
        "authority_decision_recorded",
        "file_state_accepted",
        "file_state_rejected",
        "gatekeeper_verdict_recorded",
        "input_bound",
        "node_state_changed",
        "output_record_accepted",
        "oversight_decision_recorded",
        "task_unit_declared",
        "verification_failed",
        "verification_passed",
    }
)


def apply_task_unit_policy(
    projection: GraphProjection,
    command_type: str,
    output: list[EventEnvelope],
    make_event: EventFactory,
    current_graph_position: int,
) -> list[EventEnvelope]:
    """Return the command output with unit submissions and decisions applied.

    Decisions read the projection after this output, so the output is reduced
    at the positions it will be appended at: verdict order decides which
    candidate is current.
    """
    if not output:
        return output
    member_units = task_unit_member_ids_view(projection)
    if not member_units and not any(event.event_type == "task_unit_declared" for event in output):
        return output

    # A unit closed by this command's own output (an operator acceptance)
    # completes its members; only units still deciding turn completions into
    # submissions.
    closed_here = {
        str(event.payload.get("unit_id"))
        for event in output
        if event.event_type == "task_unit_closed"
    }
    deciding = {node: unit for node, unit in member_units.items() if unit not in closed_here}
    submitted = [_as_submission(event, deciding) for event in output]
    conflict = _foreign_candidate_conflict(projection, member_units, submitted)
    if conflict is not None:
        return [command_rejected(make_event, command_type, conflict)]
    if (
        not any(event.event_type in _DECISION_TRIGGER_EVENT_TYPES for event in submitted)
        and not closed_here
    ):
        return submitted

    after = projection
    for offset, event in enumerate(submitted, start=1):
        after = reduce_event(
            after, event.model_copy(update={"position": current_graph_position + offset})
        )
    decisions: list[EventEnvelope] = []
    for facts in task_units_view(after).values():
        decisions.extend(_unit_decision_events(facts, make_event, after))
    combined = [*submitted, *decisions]
    closed_ids = {
        str(event.payload.get("unit_id"))
        for event in combined
        if event.event_type == "task_unit_closed"
    }
    if closed_ids:
        from orchestrator.graph.commands.patches import input_bound_events_for_edge

        for offset, event in enumerate(decisions, start=len(submitted) + 1):
            after = reduce_event(
                after, event.model_copy(update={"position": current_graph_position + offset})
            )
        members = {
            member
            for unit_id, facts in task_units_view(after).items()
            if unit_id in closed_ids
            for member in facts.unit.member_node_ids
        }
        for edge in edges_view(after).values():
            if edge.to_node_id not in members and (
                edge.from_node_id in members or edge.from_node_id == "*"
            ):
                combined.extend(
                    input_bound_events_for_edge(
                        after, edge.model_dump(mode="json"), make_event, producer_filter=members
                    )
                )
    return combined


def _as_submission(event: EventEnvelope, member_units: Mapping[str, str]) -> EventEnvelope:
    if (
        event.event_type != "node_state_changed"
        or event.payload.get("new_state") != "completed"
        or event.payload.get("node_id") not in member_units
    ):
        return event
    return event.model_copy(update={"payload": {**event.payload, "new_state": "submitted"}})


def _foreign_candidate_conflict(
    projection: GraphProjection,
    member_units: Mapping[str, str],
    output: list[EventEnvelope],
) -> str | None:
    """A unit worker may only deliver the candidate its current revision names."""
    units = task_units_view(projection) if member_units else {}
    for event in output:
        if event.event_type != "output_record_accepted" or event.payload.get("port") != "candidate":
            continue
        producer = event.payload.get("producer_node_id")
        unit_id = member_units.get(producer) if isinstance(producer, str) else None
        facts = units.get(unit_id) if unit_id is not None else None
        if facts is None or facts.unit.worker_node_id != producer:
            continue
        candidate_id = event.payload.get("candidate_id")
        if candidate_id != facts.unit.current_candidate_id:
            return (
                f"task unit {unit_id} revision {facts.unit.revision} expects candidate "
                f"{facts.unit.current_candidate_id}, not {candidate_id}"
            )
    return None


def _unit_decision_events(
    facts: TaskUnitFacts, make_event: EventFactory, projection: GraphProjection
) -> list[EventEnvelope]:
    unit = facts.unit
    if unit.status == "escalating":
        return _escalation_outcome_events(facts, make_event)
    if unit.status != "open" or facts.latest_candidate_id != unit.current_candidate_id:
        return []
    if (
        facts.latest_candidate_incomplete
        and facts.member_states.get(unit.worker_node_id) == "submitted"
        and facts.latest_candidate_record_id is not None
    ):
        # The worker ended without submitting. Its work is kept as an incomplete
        # candidate, and evaluators never ran, so the unit decides now (D4).
        return _revise_or_exhaust(
            facts,
            make_event,
            "incomplete_submission",
            (facts.latest_candidate_record_id,),
            projection,
        )
    if any(state != "submitted" for state in facts.member_states.values()):
        return []
    if facts.task_state == "accepted" and not facts.failing_record_ids:
        return _close_events(facts, make_event)
    if not facts.failing_record_ids:
        # Delivered but undecided, for example while a human gate is pending.
        return []
    return _revise_or_exhaust(
        facts, make_event, "failed_evaluation", facts.failing_record_ids, projection
    )


def _revise_or_exhaust(
    facts: TaskUnitFacts,
    make_event: EventFactory,
    reason: str,
    source_record_ids: tuple[str, ...],
    projection: GraphProjection,
) -> list[EventEnvelope]:
    unit = facts.unit
    if unit.revision >= unit.revision_budget:
        exhausted = make_event(
            "task_revision_exhausted",
            {
                "unit_id": facts.unit_id,
                "revision": unit.revision,
                "source_record_ids": list(source_record_ids),
            },
        )
        if unit.escalation_node_id is not None:
            # A unit escalates once (D3, D5); a second exhaustion is the operator's.
            return [exhausted]
        return [exhausted, *_escalation_events(facts, make_event, projection)]
    return _reopen_events(facts, make_event, reason, source_record_ids)


# The escalation planner may grant at most this many extra revisions, once (D5).
ESCALATION_BUDGET_EXTENSION = 2


def _escalation_events(
    facts: TaskUnitFacts, make_event: EventFactory, projection: GraphProjection
) -> list[EventEnvelope]:
    """Create the unit's escalation planner, built from the contract registry.

    The unit's revision events select the historical evidence for this brief.
    The planner may inspect the exhausted candidate and submit a recovery plan.
    Without that snapshot the unit stays exhausted and the operator decides.
    """
    from orchestrator.graph.commands.patches import node_created_event

    candidate_snapshot_id = facts.current_candidate_snapshot_id
    if candidate_snapshot_id is None:
        return []
    unit = facts.unit
    worker = node_payload_view(projection, unit.worker_node_id) or {}
    node_id = f"escalate-{unit.worker_node_id}"
    title = str(worker.get("title") or unit.worker_node_id)
    payload: dict[str, Any] = {
        "node_id": node_id,
        "kind": "oversight",
        "role": "escalation_planner",
        "access_mode": "read_only",
        "state": "planned",
        "title": f"Decide the next step for: {title}",
        "objective": (
            f"{title} used all {unit.revision_budget} attempts without passing review. "
            "Decide whether one more bounded attempt with specific guidance can succeed, "
            "or whether the operator must decide."
        ),
        "task_context": worker.get("task_context"),
        "recovery_of_node_id": unit.worker_node_id,
        "recovery_reason": "task_revision_exhausted",
        "max_attempts": DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS,
        "base_snapshot_selection": "run_baseline",
        "authority": {
            "allowed_actions": ["submit_records"],
            "resource_claims": [{"mode": "read", "scope": "repo", "paths": ["."]}],
        },
        "inputs": [],
        "outputs": [
            {
                "port": "recovery_plan",
                "direction": "output",
                "schema": "RecoveryPlan",
                "record_layers": ["output"],
            }
        ],
    }
    cache_authority_hash = worker.get("cache_authority_hash")
    if isinstance(cache_authority_hash, str):
        payload["cache_authority_hash"] = cache_authority_hash
    created = node_created_event(projection, make_event, payload)
    node = created.payload
    return [
        created,
        # Node payloads cannot name an explicit snapshot; authority changes can.
        make_event(
            "node_authority_changed",
            {
                "node_id": node_id,
                "authority": node.get("authority"),
                "resource_claims": node.get("resource_claims", []),
                "allowed_actions": node.get("allowed_actions", []),
                "preconditions": node.get("preconditions", []),
                "base_snapshot_selection": "explicit_snapshot",
                "base_snapshot_candidate_id": candidate_snapshot_id,
            },
        ),
        make_event(
            "task_revision_escalated", {"unit_id": facts.unit_id, "escalation_node_id": node_id}
        ),
    ]


def _escalation_outcome_events(
    facts: TaskUnitFacts, make_event: EventFactory
) -> list[EventEnvelope]:
    """Apply the escalation planner's plan, or hand the unit to the operator."""
    unit = facts.unit
    if facts.escalation_state == "failed":
        return [
            make_event(
                "task_revision_exhausted",
                {
                    "unit_id": facts.unit_id,
                    "revision": unit.revision,
                    "source_record_ids": list(unit.exhausted_source_record_ids),
                },
            )
        ]
    if facts.escalation_plan is None:
        return []
    action, reason, record_id = facts.escalation_plan
    if action != "retry":
        # The planner hands the unit to the operator: keep the evaluations
        # that exhausted it and add the planner's reasoning.
        return [
            make_event(
                "task_revision_exhausted",
                {
                    "unit_id": facts.unit_id,
                    "revision": unit.revision,
                    "source_record_ids": [*unit.exhausted_source_record_ids, record_id],
                },
            )
        ]
    directive: dict[str, Any] = {
        "unit_id": facts.unit_id,
        "source": "escalation_planner",
        "budget_extension": ESCALATION_BUDGET_EXTENSION,
        "directive_record_id": record_id,
    }
    if reason:
        directive["guidance"] = reason[:4_000]
    return [
        make_event("task_revision_directive_applied", directive),
        *_reopen_events(
            facts, make_event, "escalation_directive", unit.exhausted_source_record_ids
        ),
    ]


def _close_events(facts: TaskUnitFacts, make_event: EventFactory) -> list[EventEnvelope]:
    unit = facts.unit
    return [
        make_event(
            "task_unit_closed",
            {
                "unit_id": facts.unit_id,
                "accepted_candidate_id": unit.current_candidate_id,
                "revision": unit.revision,
            },
        ),
        *(
            make_event(
                "node_state_changed",
                {"node_id": node_id, "new_state": "completed", "trigger": "task_unit_closed"},
            )
            for node_id in unit.member_node_ids
        ),
    ]


def _reopen_events(
    facts: TaskUnitFacts,
    make_event: EventFactory,
    reason: str,
    source_record_ids: tuple[str, ...],
) -> list[EventEnvelope]:
    unit = facts.unit
    next_revision = unit.revision + 1
    opened: dict[str, Any] = {
        "unit_id": facts.unit_id,
        "revision": next_revision,
        "reason": reason,
        "source_record_ids": list(source_record_ids),
        "base_candidate_id": unit.current_candidate_id,
        "next_candidate_id": f"{unit.candidate_id_prefix}{next_revision}",
    }
    if facts.current_candidate_snapshot_id is not None:
        opened["base_snapshot_id"] = facts.current_candidate_snapshot_id
    events = [make_event("task_revision_opened", opened)]
    if facts.current_candidate_snapshot_id is not None:
        # The worker continues from its previous candidate, never the run baseline.
        events.append(
            make_event(
                "node_authority_changed",
                {
                    "node_id": unit.worker_node_id,
                    **facts.worker_authority_payload,
                    "base_snapshot_selection": "explicit_snapshot",
                    "base_snapshot_candidate_id": facts.current_candidate_snapshot_id,
                },
            )
        )
    # Each revision starts with a fresh crash budget: `attempt_number` counts
    # executions within the revision; the unit counts revisions.
    events.append(
        make_event(
            "node_state_changed",
            {
                "node_id": unit.worker_node_id,
                "new_state": "planned",
                "trigger": "task_revision_opened",
                "attempt_number": 1,
            },
        )
    )
    events.extend(
        make_event(
            "node_state_changed",
            {
                "node_id": node_id,
                "new_state": "planned",
                "trigger": "task_revision_opened",
                "attempt_number": 1,
            },
        )
        for node_id in unit.evaluator_node_ids
        if facts.member_states.get(node_id) != "planned"
    )
    return events


def handle_resolve_task_unit(
    invocation: CommandInvocation,
    payload: ResolveTaskUnitCommand,
) -> list[EventEnvelope]:
    """Apply an operator's resolution to an exhausted task unit."""
    make_event = invocation.make_event
    facts = task_units_view(invocation.projection).get(payload.unit_id)
    if facts is None:
        return [
            command_rejected(
                make_event, "resolve_task_unit", f"unknown task unit: {payload.unit_id}"
            )
        ]
    if facts.unit.status != "exhausted":
        return [
            command_rejected(
                make_event,
                "resolve_task_unit",
                f"task unit {payload.unit_id} is {facts.unit.status}, not exhausted",
            )
        ]
    # Legacy callers can only identify the first operator decision. An
    # extension keeps the unit ID but opens a new revision and candidate.
    if payload.expected_revision is None:
        if any(d.source == "operator" for d in facts.unit.directives):
            return [
                command_rejected(
                    make_event,
                    "resolve_task_unit",
                    "expected_revision required after an extension; read pending-actions again",
                )
            ]
    elif payload.expected_revision != facts.unit.revision:
        return [
            command_rejected(
                make_event,
                "resolve_task_unit",
                f"stale revision {payload.expected_revision}; read pending-actions again",
            )
        ]
    current_run_state = run_state(invocation.projection)
    if current_run_state in {"completed", "failed", "cancelled"}:
        return [
            command_rejected(make_event, "resolve_task_unit", f"terminal run: {current_run_state}")
        ]
    decider: dict[str, Any] = (
        payload.decider.model_dump(mode="json", include={"kind", "id"}, exclude_none=True)
        if isinstance(payload.decider, Actor)
        else {"label": payload.decider}
    )
    unit = facts.unit
    if payload.action == "accept":
        closed: dict[str, Any] = {
            "unit_id": facts.unit_id,
            "accepted_candidate_id": unit.current_candidate_id,
            "revision": unit.revision,
            "accepted_by": "operator",
            "decider": decider,
        }
        if payload.reason:
            closed["reason"] = payload.reason
        return [
            make_event("task_unit_closed", closed),
            *(
                make_event(
                    "node_state_changed",
                    {
                        "node_id": node_id,
                        "new_state": "completed",
                        "trigger": "task_unit_accepted_by_operator",
                    },
                )
                for node_id in unit.member_node_ids
                if facts.member_states.get(node_id) != "completed"
            ),
        ]
    directive: dict[str, Any] = {
        "unit_id": facts.unit_id,
        "source": "operator",
        "budget_extension": payload.budget_extension,
        "decider": decider,
    }
    if payload.guidance:
        directive["guidance"] = payload.guidance
    return [
        make_event("task_revision_directive_applied", directive),
        *_reopen_events(facts, make_event, "operator", unit.exhausted_source_record_ids),
    ]
