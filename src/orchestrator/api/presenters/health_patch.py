"""API-owned bounded presenters for graph health and patch-attempt diagnostics.

The adapters in this module normalize event and maintained read-model inputs into
the same bounded response construction. Query and persistence behavior remains
with the runtime store and route handlers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Literal, cast

from orchestrator.api.schemas.graph import (
    GraphHealthBlockerResponse,
    GraphHealthCountsResponse,
    GraphHealthExpiredLeaseResponse,
    GraphHealthFailedNodeResponse,
    GraphHealthPatchDecisionResponse,
    GraphHealthPendingGateResponse,
    GraphHealthResponse,
    GraphHealthVerifierResponse,
    GraphHealthVerifierResultResponse,
    GraphPatchAttemptResponse,
    GraphPatchAttemptsResponse,
    GraphPatchIdentifierTruncationResponse,
    GraphPatchNestedIdentifierTruncationResponse,
    MAX_GRAPH_PATCH_TEXT_CHARS,
)
from orchestrator.graph import (
    EventEnvelope,
    PendingGateDecision,
    build_projection,
    project_decision_view,
    project_final_invariant_blockers,
    project_graph_patch_attempts,
    project_leases,
    project_node_states,
    project_run_state,
    project_scheduler_view,
)
from orchestrator.graph_runtime import GraphPatchAttemptPage
from orchestrator.graph_runtime.store import BoundedGraphHealth

GRAPH_HEALTH_MAX_DETAILS = 20
DEFAULT_GRAPH_PATCH_ATTEMPT_LIMIT = 25
MAX_GRAPH_PATCH_ATTEMPT_LIMIT = 100
MAX_GRAPH_PATCH_LIST_ITEMS = 50
MAX_GRAPH_PATCH_JSON_DEPTH = 8
MAX_GRAPH_PATCH_JSON_MAPPING_ENTRIES = 50
MAX_GRAPH_PATCH_JSON_SEQUENCE_ITEMS = 50
MAX_GRAPH_PATCH_PAYLOAD_CHARS = 20_000
MAX_GRAPH_PATCH_JSON_KEY_CHARS = 200


def build_graph_patch_attempts_response(
    run_id: str,
    events: list[EventEnvelope],
    *,
    current_graph_position: int | None = None,
) -> GraphPatchAttemptsResponse:
    if current_graph_position is None:
        current_graph_position = max((event.position for event in events), default=0)
    attempts = project_graph_patch_attempts(
        events,
        run_id=run_id,
        current_graph_position=current_graph_position,
    )
    return GraphPatchAttemptsResponse(
        run_id=run_id,
        current_graph_position=current_graph_position,
        attempts=[GraphPatchAttemptResponse(**entry) for entry in attempts["attempts"]],
        has_more=False,
        limit=DEFAULT_GRAPH_PATCH_ATTEMPT_LIMIT,
    )


def build_bounded_graph_patch_attempts_response(
    run_id: str,
    page: GraphPatchAttemptPage,
    *,
    current_graph_position: int,
    limit: int,
) -> GraphPatchAttemptsResponse:
    attempts = [
        _bounded_patch_attempt(
            entry["patch_id"],
            entry["position"],
            page.facts_by_patch_id.get(entry["patch_id"], ()),
            page.creation_counts_by_patch_id.get(entry["patch_id"], (0, 0)),
            current_graph_position,
        )
        for entry in page.proposals
    ]
    return GraphPatchAttemptsResponse(
        run_id=run_id,
        current_graph_position=current_graph_position,
        attempts=attempts,
        has_more=page.has_more,
        next_position=page.proposals[-1]["position"] if page.has_more and page.proposals else None,
        limit=limit,
        orphan_outcome_count=page.orphan_fact_count,
        capped_fact_count=page.capped_fact_count,
        partial=page.partial,
    )


def _bounded_patch_attempt(
    patch_id: str,
    proposal_position: int,
    facts: tuple[dict[str, Any], ...],
    creation_totals: tuple[int, int],
    current_graph_position: int,
) -> GraphPatchAttemptResponse:
    del proposal_position  # Cursor ownership is represented by the enclosing page.
    proposal = next(
        (fact for fact in facts if fact["event_type"] == "output_record_accepted"), None
    )
    outcomes = [
        fact
        for fact in facts
        if fact["event_type"]
        in {
            "graph_patch_accepted",
            "graph_patch_rejected",
            "graph_patch_superseded",
            "graph_patch_outcome",
        }
    ]
    proposal_payload = _patch_mapping(proposal.get("payload") if proposal else None)
    source = _patch_mapping(proposal_payload.get("value"))
    latest = outcomes[-1] if outcomes else None
    outcome = _patch_mapping(latest.get("payload") if latest else None)
    status = {
        "graph_patch_accepted": "accepted",
        "graph_patch_rejected": "rejected",
        "graph_patch_superseded": "superseded",
    }.get(latest["event_type"] if latest else "", "proposed")
    budget = _PatchPayloadBudget()
    bounded_patch_id, patch_id_meta = _bounded_patch_identifier(patch_id, budget)
    proposer = _patch_string(source, outcome, "proposed_by_node_id")
    bounded_proposer, proposer_meta = (
        _bounded_patch_identifier(proposer, budget) if proposer is not None else (None, None)
    )
    operations, operations_total, operations_truncated = _bounded_patch_list(source.get("ops"))
    requirements, requirements_total, requirements_truncated = _bounded_patch_list(
        source.get("requirements")
    )
    evidence, evidence_total, evidence_truncated = _bounded_patch_list(source.get("evidence"))
    reasons, reasons_total, reasons_truncated = _bounded_patch_reasons(
        source.get("reasons"),
        outcome.get("reasons"),
        outcome.get("reason"),
    )
    reason = outcome.get("reason")
    rejection_reason = _project_patch_json(reason, budget) if isinstance(reason, str) else None
    diagnostics = _project_patch_diagnostics(outcome, budget)
    read_set_diff = _project_patch_json(
        outcome.get("read_set_diff"), budget, path=("read_set_diff",)
    )
    projected_operations = [
        _project_patch_json(item, budget, path=("operations", str(index)))
        for index, item in enumerate(operations)
    ]
    projected_requirements = [
        _project_patch_json(
            item, budget, path=("requirements", str(index)), identifier_context=True
        )
        for index, item in enumerate(requirements)
    ]
    projected_evidence = [
        _project_patch_json(item, budget, path=("evidence", str(index)))
        for index, item in enumerate(evidence)
    ]
    projected_reasons = [
        _project_patch_json(item, budget, path=("reasons", str(index)))
        for index, item in enumerate(reasons)
    ]
    created_node_ids, observed_node_total, created_nodes_truncated, created_node_id_truncations = (
        _bounded_patch_identifiers(facts, "node_created", "node_id", creation_totals[0], budget)
    )
    created_edge_ids, observed_edge_total, created_edges_truncated, created_edge_id_truncations = (
        _bounded_patch_identifiers(facts, "edge_created", "edge_id", creation_totals[1], budget)
    )
    return GraphPatchAttemptResponse(
        patch_id=bounded_patch_id,
        patch_id_truncated=patch_id_meta is not None,
        patch_id_original_chars=patch_id_meta.original_chars if patch_id_meta else None,
        patch_id_sha256=patch_id_meta.sha256 if patch_id_meta else None,
        proposed_by_node_id=bounded_proposer,
        proposed_by_node_id_truncated=proposer_meta is not None,
        proposed_by_node_id_original_chars=proposer_meta.original_chars if proposer_meta else None,
        proposed_by_node_id_sha256=proposer_meta.sha256 if proposer_meta else None,
        base_graph_position=_patch_int(source, outcome, "base_graph_position"),
        current_graph_position=current_graph_position,
        status=cast(Any, status),
        rejection_reason=rejection_reason,
        diagnostics=diagnostics or None,
        read_set_diff=cast(dict[str, Any], read_set_diff)
        if isinstance(read_set_diff, dict)
        else None,
        accepted_event_id=_patch_event_value(outcomes, "graph_patch_accepted", "event_id"),
        accepted_position=_patch_event_value(outcomes, "graph_patch_accepted", "position"),
        rejected_event_id=_patch_event_value(outcomes, "graph_patch_rejected", "event_id"),
        rejected_position=_patch_event_value(outcomes, "graph_patch_rejected", "position"),
        created_node_ids=created_node_ids,
        created_node_ids_total=observed_node_total,
        created_node_ids_truncated=created_nodes_truncated,
        created_node_id_truncations=created_node_id_truncations,
        created_edge_ids=created_edge_ids,
        created_edge_ids_total=observed_edge_total,
        created_edge_ids_truncated=created_edges_truncated,
        created_edge_id_truncations=created_edge_id_truncations,
        operations=[
            cast(dict[str, Any], item) for item in projected_operations if isinstance(item, dict)
        ],
        operations_total=operations_total,
        operations_truncated=operations_truncated,
        requirements=projected_requirements,
        requirements_total=requirements_total,
        requirements_truncated=requirements_truncated,
        reasons=[item for item in projected_reasons if isinstance(item, str)],
        reasons_total=reasons_total,
        reasons_truncated=reasons_truncated,
        evidence=projected_evidence,
        evidence_total=evidence_total,
        evidence_truncated=evidence_truncated,
        text_truncated=budget.text_truncated,
        payload_truncated=budget.truncated,
        payload_truncation_reasons=sorted(budget.reasons),
        nested_identifier_truncations=budget.nested_identifier_truncations,
        nested_identifier_truncations_truncated=budget.nested_identifier_truncations_truncated,
    )


def _bounded_patch_identifiers(
    facts: tuple[dict[str, Any], ...],
    event_type: str,
    key: str,
    total: int,
    budget: "_PatchPayloadBudget",
) -> tuple[list[str], int, bool, list[GraphPatchIdentifierTruncationResponse]]:
    values: list[str] = []
    truncations: list[GraphPatchIdentifierTruncationResponse] = []
    for fact in facts:
        if len(values) >= MAX_GRAPH_PATCH_LIST_ITEMS:
            break
        if fact["event_type"] != event_type:
            continue
        payload = _patch_mapping(fact.get("payload"))
        value = payload.get(key)
        if isinstance(value, str):
            bounded, metadata = _bounded_patch_identifier(value, budget)
            values.append(bounded)
            if metadata is not None:
                truncations.append(
                    GraphPatchIdentifierTruncationResponse(
                        index=len(values) - 1,
                        original_chars=metadata.original_chars,
                        sha256=metadata.sha256,
                    )
                )
    return values, total, total > len(values), truncations


def _bounded_patch_list(value: Any) -> tuple[list[Any], int, bool]:
    if not isinstance(value, list):
        return [], 0, False
    items = cast(list[Any], value)
    return items[:MAX_GRAPH_PATCH_LIST_ITEMS], len(items), len(items) > MAX_GRAPH_PATCH_LIST_ITEMS


def _bounded_patch_reasons(*sources: Any) -> tuple[list[Any], int, bool]:
    """Bound reason aggregation without concatenating unbounded source lists."""
    total = 0
    for source in sources:
        if isinstance(source, list):
            total += len(cast(list[Any], source))
        elif isinstance(source, str):
            total += 1
    retained: list[Any] = []
    for source in sources:
        if len(retained) >= MAX_GRAPH_PATCH_LIST_ITEMS:
            break
        if isinstance(source, str):
            retained.append(source)
            continue
        if not isinstance(source, list):
            continue
        remaining = MAX_GRAPH_PATCH_LIST_ITEMS - len(retained)
        retained.extend(cast(list[Any], source)[:remaining])
    return retained, total, total > len(retained)


def _patch_mapping(value: Any) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


@dataclass
class _PatchPayloadBudget:
    remaining_chars: int = MAX_GRAPH_PATCH_PAYLOAD_CHARS
    truncated: bool = False
    text_truncated: bool = False
    reasons: set[str] = field(default_factory=lambda: set[str]())
    nested_identifier_truncations: list[GraphPatchNestedIdentifierTruncationResponse] = field(
        default_factory=lambda: list[GraphPatchNestedIdentifierTruncationResponse]()
    )
    nested_identifier_truncations_truncated: bool = False

    def mark(self, reason: str, *, text: bool = False) -> None:
        self.truncated = True
        self.text_truncated = self.text_truncated or text
        self.reasons.add(reason)

    def record_nested_identifier(self, path: str, value: str) -> None:
        if len(self.nested_identifier_truncations) >= MAX_GRAPH_PATCH_JSON_SEQUENCE_ITEMS:
            self.nested_identifier_truncations_truncated = True
            self.mark("identifier_metadata_entries")
            return
        self.nested_identifier_truncations.append(
            GraphPatchNestedIdentifierTruncationResponse(
                path=path,
                original_chars=len(value),
                sha256=sha256(value.encode()).hexdigest(),
            )
        )


@dataclass(frozen=True)
class _PatchIdentifierMetadata:
    original_chars: int
    sha256: str


def _bounded_patch_identifier(
    value: str,
    budget: _PatchPayloadBudget,
) -> tuple[str, _PatchIdentifierMetadata | None]:
    allowed = min(MAX_GRAPH_PATCH_TEXT_CHARS, max(0, budget.remaining_chars))
    retained = value[:allowed]
    budget.remaining_chars -= len(retained)
    if len(retained) == len(value):
        return retained, None
    budget.mark("identifier_chars" if allowed else "payload_budget", text=True)
    return retained, _PatchIdentifierMetadata(
        original_chars=len(value),
        sha256=sha256(value.encode()).hexdigest(),
    )


def _project_patch_json(
    value: Any,
    budget: _PatchPayloadBudget,
    depth: int = 0,
    *,
    path: tuple[str, ...] = (),
    identifier_context: bool = False,
) -> Any:
    if depth >= MAX_GRAPH_PATCH_JSON_DEPTH:
        budget.mark("max_depth")
        return {} if isinstance(value, dict) else [] if isinstance(value, list) else None
    if isinstance(value, str):
        allowed = min(MAX_GRAPH_PATCH_TEXT_CHARS, max(0, budget.remaining_chars))
        retained = value[:allowed]
        budget.remaining_chars -= len(retained)
        if len(retained) != len(value):
            budget.mark("string_chars" if allowed else "payload_budget", text=True)
            if identifier_context:
                budget.record_nested_identifier(_bounded_patch_json_path(path), value)
        return retained
    if isinstance(value, dict):
        mapping_result: dict[str, Any] = {}
        for key, item in cast(dict[Any, Any], value).items():
            if len(mapping_result) >= MAX_GRAPH_PATCH_JSON_MAPPING_ENTRIES:
                budget.mark("mapping_entries")
                break
            if budget.remaining_chars <= 0:
                budget.mark("payload_budget")
                break
            if not isinstance(key, str):
                budget.mark("invalid_mapping_key")
                continue
            if len(key) > MAX_GRAPH_PATCH_JSON_KEY_CHARS:
                budget.mark("mapping_key_chars")
                continue
            key_cost = min(len(key), budget.remaining_chars)
            if key_cost != len(key):
                budget.mark("payload_budget")
                break
            budget.remaining_chars -= key_cost
            mapping_result[key] = _project_patch_json(
                item,
                budget,
                depth + 1,
                path=(*path, _bounded_patch_json_path_segment(key)),
                identifier_context=_patch_identifier_key(key),
            )
        return mapping_result
    if isinstance(value, list):
        sequence_result: list[Any] = []
        for index, item in enumerate(cast(list[Any], value)):
            if len(sequence_result) >= MAX_GRAPH_PATCH_JSON_SEQUENCE_ITEMS:
                budget.mark("sequence_items")
                break
            if budget.remaining_chars <= 0:
                budget.mark("payload_budget")
                break
            sequence_result.append(
                _project_patch_json(
                    item,
                    budget,
                    depth + 1,
                    path=(*path, str(index)),
                    identifier_context=identifier_context or _patch_identifier_list_path(path),
                )
            )
        return sequence_result
    if value is None or isinstance(value, (bool, int, float)):
        return value
    budget.mark("invalid_json_value")
    return None


def _patch_identifier_key(key: str) -> bool:
    return (
        key == "id"
        or key.endswith("_id")
        or key.endswith("_ids")
        or key
        in {
            "patch",
            "patches",
            "node",
            "nodes",
            "edge",
            "edges",
            "requirements",
        }
    )


def _patch_identifier_list_path(path: tuple[str, ...]) -> bool:
    return bool(path) and path[-1] in {"requirements", "node_ids", "edge_ids", "patch_ids"}


def _bounded_patch_json_path_segment(key: str) -> str:
    if len(key) <= MAX_GRAPH_PATCH_JSON_KEY_CHARS:
        return key
    return f"key-{sha256(key.encode()).hexdigest()[:16]}"


def _bounded_patch_json_path(path: tuple[str, ...]) -> str:
    rendered = ".".join(path)
    if len(rendered) <= MAX_GRAPH_PATCH_JSON_KEY_CHARS:
        return rendered
    suffix = sha256(rendered.encode()).hexdigest()[:16]
    prefix_length = MAX_GRAPH_PATCH_JSON_KEY_CHARS - len(suffix) - 1
    return f"{rendered[:prefix_length]}~{suffix}"


def _project_patch_diagnostics(
    value: dict[str, Any], budget: _PatchPayloadBudget
) -> dict[str, Any]:
    excluded = {
        "patch_id",
        "proposed_by_node_id",
        "base_graph_position",
        "reason",
        "reasons",
        "read_set_diff",
        "requirements",
        "evidence",
        "ops",
    }
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key in excluded:
            continue
        if len(key) > MAX_GRAPH_PATCH_JSON_KEY_CHARS:
            budget.mark("mapping_key_chars")
            continue
        if len(result) >= MAX_GRAPH_PATCH_JSON_MAPPING_ENTRIES:
            budget.mark("mapping_entries")
            break
        if budget.remaining_chars <= 0:
            budget.mark("payload_budget")
            break
        key_cost = min(len(key), budget.remaining_chars)
        if key_cost != len(key):
            budget.mark("payload_budget")
            break
        budget.remaining_chars -= key_cost
        result[key] = _project_patch_json(
            item,
            budget,
            path=("diagnostics", _bounded_patch_json_path_segment(key)),
            identifier_context=_patch_identifier_key(key),
        )
    return result


def _patch_string(primary: dict[str, Any], fallback: dict[str, Any], key: str) -> str | None:
    value = primary.get(key, fallback.get(key))
    return value if isinstance(value, str) else None


def _patch_int(primary: dict[str, Any], fallback: dict[str, Any], key: str) -> int | None:
    value = primary.get(key, fallback.get(key))
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _patch_event_value(facts: list[dict[str, Any]], event_type: str, key: str) -> Any:
    event = next((fact for fact in reversed(facts) if fact["event_type"] == event_type), None)
    return event.get(key) if event else None


def build_graph_health_response(
    run_id: str,
    events: list[EventEnvelope],
) -> GraphHealthResponse:
    """Reduce authoritative graph facts into the bounded operator health contract."""
    empty_counts = GraphHealthCountsResponse(
        ready=0,
        blocked=0,
        waiting_resources=0,
        waiting_gates=0,
        active_leases=0,
        suspended_leases=0,
        expired_leases=0,
        failed_nodes=0,
        final_blockers=0,
        patches_accepted=0,
        patches_rejected=0,
        verifier_passed=0,
        verifier_failed=0,
        pending_gates=0,
    )

    if not events:
        return GraphHealthResponse(
            run_id=run_id,
            event_count=0,
            run_state=None,
            status="empty",
            health_status="complete",
            facts_status="complete",
            unavailable_checks=[],
            section_status={},
            counts=empty_counts,
            failed_nodes=[],
            expired_leases=[],
            blockers=[],
            recent_patch_decisions=[],
            verifier=GraphHealthVerifierResponse(passed=0, failed=0, recent=[]),
            pending_gates=[],
            review_blockers=[],
            detail_meta={},
        )

    projection = build_projection(events)
    scheduler = project_scheduler_view(events, projection=projection)
    leases = project_leases(events, projection=projection)
    decisions = project_decision_view(events, projection=projection)
    node_states = project_node_states(events, projection=projection)
    failed_reasons = _failed_node_reasons(events, node_states)
    failed_nodes = [
        GraphHealthFailedNodeResponse(node_id=node_id, reason=reason)
        for node_id, reason in sorted(failed_reasons.items())
    ]
    expired_leases = build_expired_lease_rows(leases, failed_reasons)
    blockers = [
        GraphHealthBlockerResponse(
            node_id=str(blocker.get("node_id", "run")),
            kind=str(blocker.get("kind", "final_invariant")),
            reason=str(blocker.get("reason", "blocked")),
        )
        for blocker in project_final_invariant_blockers(events, projection=projection)
    ]
    patches = _health_patch_decisions(events)
    verifier_recent = _health_verifier_results(events)
    pending_gates = _health_pending_gates(decisions["pending_gates"])
    pending_gate_ids = {gate.node_id for gate in pending_gates}
    review_blockers = list(decisions["review"]["blockers"])
    counts = GraphHealthCountsResponse(
        ready=len(scheduler["ready"]),
        blocked=sum(entry["node_id"] not in pending_gate_ids for entry in scheduler["blocked"]),
        waiting_resources=len(scheduler["waiting_resources"]),
        waiting_gates=len(scheduler["waiting_gates"])
        + sum(
            gate.node_id not in {entry["node_id"] for entry in scheduler["waiting_gates"]}
            for gate in pending_gates
        ),
        active_leases=sum(lease.get("state") == "active" for lease in leases.values()),
        suspended_leases=sum(lease.get("state") == "suspended" for lease in leases.values()),
        expired_leases=len(expired_leases),
        failed_nodes=len(failed_nodes),
        final_blockers=len(blockers),
        patches_accepted=sum(patch.decision == "accepted" for patch in patches),
        patches_rejected=sum(patch.decision == "rejected" for patch in patches),
        verifier_passed=sum(result.verdict == "passed" for result in verifier_recent),
        verifier_failed=sum(result.verdict == "failed" for result in verifier_recent),
        pending_gates=len(pending_gates),
    )
    run_state = project_run_state(events, projection=projection)
    detail_lists: dict[str, list[Any]] = {
        "failed_nodes": failed_nodes,
        "expired_leases": expired_leases,
        "blockers": blockers,
        "recent_patch_decisions": patches,
        "verifier_recent": verifier_recent,
        "pending_gates": pending_gates,
        "review_blockers": review_blockers,
    }
    detail_meta = {
        name: {"total": len(rows), "truncated": len(rows) > GRAPH_HEALTH_MAX_DETAILS}
        for name, rows in detail_lists.items()
    }
    return GraphHealthResponse(
        run_id=run_id,
        event_count=max(event.position for event in events),
        run_state=run_state,
        status="blocked" if blockers or failed_nodes or pending_gates else (run_state or "unknown"),
        health_status="complete",
        facts_status="complete",
        unavailable_checks=[],
        section_status={},
        counts=counts,
        failed_nodes=failed_nodes[:GRAPH_HEALTH_MAX_DETAILS],
        expired_leases=expired_leases[:GRAPH_HEALTH_MAX_DETAILS],
        blockers=blockers[:GRAPH_HEALTH_MAX_DETAILS],
        recent_patch_decisions=patches[-GRAPH_HEALTH_MAX_DETAILS:],
        verifier=GraphHealthVerifierResponse(
            passed=counts.verifier_passed,
            failed=counts.verifier_failed,
            recent=verifier_recent[-GRAPH_HEALTH_MAX_DETAILS:],
        ),
        pending_gates=pending_gates[:GRAPH_HEALTH_MAX_DETAILS],
        review_blockers=review_blockers[:GRAPH_HEALTH_MAX_DETAILS],
        detail_meta=detail_meta,
    )


def build_bounded_graph_health_response(
    run_id: str, health: BoundedGraphHealth
) -> GraphHealthResponse:
    """Translate compact-store facts without inventing projection-only health."""
    unavailable = [
        "scheduler",
        "leases",
        "expired_leases",
        "final_invariant_blockers",
        "pending_gates",
        "review_blockers",
    ]
    if not health.summaries_complete:
        unavailable = [
            "compact_event_summaries",
            *unavailable,
            "failed_nodes",
            "patches",
            "verifier",
            "run_state",
        ]
        status: Literal["partial", "complete", "unavailable"] = "unavailable"
        section_status: dict[str, Literal["partial", "complete", "unavailable"]] = {
            name: "unavailable" for name in unavailable
        }
    elif health.event_count == 0:
        status = "complete"
        unavailable = []
        section_status = {}
    else:
        status = "partial"
        section_status = {
            "run_state": "complete",
            "failed_nodes": "complete",
            "patches": "complete",
            "verifier": "complete",
            **{name: "unavailable" for name in unavailable},
        }
    empty = health.event_count == 0 and health.summaries_complete
    counts = GraphHealthCountsResponse(
        ready=0 if empty else None,
        blocked=0 if empty else None,
        waiting_resources=0 if empty else None,
        waiting_gates=0 if empty else None,
        active_leases=0 if empty else None,
        suspended_leases=0 if empty else None,
        expired_leases=0 if empty else None,
        failed_nodes=health.failed_nodes_total,
        final_blockers=0 if empty else None,
        patches_accepted=health.patches_accepted,
        patches_rejected=health.patches_rejected,
        verifier_passed=health.verifier_passed,
        verifier_failed=health.verifier_failed,
        pending_gates=0 if empty else None,
    )
    return GraphHealthResponse(
        run_id=run_id,
        event_count=health.event_count,
        run_state=health.run_state,
        status=(
            "empty"
            if health.event_count == 0 and health.summaries_complete
            else "blocked"
            if health.failed_nodes_total
            else status
        ),
        health_status=status,
        facts_status=status,
        unavailable_checks=unavailable,
        section_status=section_status,
        counts=counts,
        failed_nodes=[GraphHealthFailedNodeResponse(**row) for row in health.failed_nodes],
        expired_leases=[],
        blockers=[],
        recent_patch_decisions=[
            GraphHealthPatchDecisionResponse(**row) for row in health.patch_decisions
        ],
        verifier=GraphHealthVerifierResponse(
            passed=health.verifier_passed,
            failed=health.verifier_failed,
            recent=[GraphHealthVerifierResultResponse(**row) for row in health.verifier_results],
        ),
        pending_gates=[],
        review_blockers=[],
        detail_meta={}
        if empty
        else {
            "failed_nodes": {
                "total": health.failed_nodes_total or 0,
                "truncated": health.failed_nodes_truncated,
            },
            "recent_patch_decisions": {
                "total": health.patch_decisions_total or 0,
                "truncated": health.patch_decisions_truncated,
            },
            "verifier_recent": {
                "total": health.verifier_results_total or 0,
                "truncated": health.verifier_results_truncated,
            },
        },
    )


def _failed_node_reasons(
    events: list[EventEnvelope], node_states: dict[str, str]
) -> dict[str, str]:
    reasons: dict[str, str] = {}
    for event in events:
        if event.event_type != "node_state_changed" or event.payload.get("new_state") != "failed":
            continue
        node_id = event.payload.get("node_id")
        if not isinstance(node_id, str) or node_states.get(node_id) != "failed":
            continue
        reason = event.payload.get("reason", event.payload.get("trigger", "failed"))
        reasons[node_id] = reason if isinstance(reason, str) else "failed"
    return reasons


def _health_pending_gates(rows: list[PendingGateDecision]) -> list[GraphHealthPendingGateResponse]:
    return [
        GraphHealthPendingGateResponse(node_id=node_id, gate_type=gate_type)
        for row in rows
        if isinstance(node_id := row.get("node_id"), str)
        and isinstance(gate_type := row.get("gate_type"), str)
    ]


def build_expired_lease_rows(
    leases: dict[str, dict[str, Any]], failed_reasons: dict[str, str]
) -> list[GraphHealthExpiredLeaseResponse]:
    latest_by_node: dict[str, dict[str, Any]] = {}
    for lease in leases.values():
        node_id = lease.get("node_id")
        if not isinstance(node_id, str):
            continue
        prior = latest_by_node.get(node_id)
        if prior is None or int(lease.get("generation") or 0) > int(prior.get("generation") or 0):
            latest_by_node[node_id] = lease
    rows: list[GraphHealthExpiredLeaseResponse] = []
    for lease_id, lease in sorted(leases.items()):
        node_id = lease.get("node_id")
        if lease.get("state") != "expired" or not isinstance(node_id, str):
            continue
        if latest_by_node.get(node_id) is not lease:
            continue
        rows.append(
            GraphHealthExpiredLeaseResponse(
                lease_id=lease_id,
                node_id=node_id,
                reason=failed_reasons.get(node_id, "lease_expired_without_callback"),
            )
        )
    return rows


def _health_patch_decisions(events: list[EventEnvelope]) -> list[GraphHealthPatchDecisionResponse]:
    by_patch: dict[str, GraphHealthPatchDecisionResponse] = {}
    for event in events:
        if event.event_type not in {"graph_patch_accepted", "graph_patch_rejected"}:
            continue
        patch_id = event.payload.get("patch_id")
        if not isinstance(patch_id, str):
            continue
        accepted = event.event_type == "graph_patch_accepted"
        reason = event.payload.get("reason")
        by_patch[patch_id] = GraphHealthPatchDecisionResponse(
            patch_id=patch_id,
            decision="accepted" if accepted else "rejected",
            reason=reason if isinstance(reason, str) else None,
        )
    return list(by_patch.values())


def _health_verifier_results(
    events: list[EventEnvelope],
) -> list[GraphHealthVerifierResultResponse]:
    by_verifier_candidate: dict[tuple[str, str], GraphHealthVerifierResultResponse] = {}
    for event in events:
        if event.event_type not in {"verification_passed", "verification_failed"}:
            continue
        node_id, candidate_id = (
            event.payload.get("verifier_node_id"),
            event.payload.get("candidate_id"),
        )
        if isinstance(node_id, str) and isinstance(candidate_id, str):
            by_verifier_candidate[(node_id, candidate_id)] = GraphHealthVerifierResultResponse(
                node_id=node_id,
                candidate_id=candidate_id,
                verdict="passed" if event.event_type == "verification_passed" else "failed",
            )
    return list(by_verifier_candidate.values())


def present_graph_patch_attempts(
    run_id: str,
    page: GraphPatchAttemptPage,
    *,
    current_graph_position: int,
    limit: int,
) -> GraphPatchAttemptsResponse:
    """Present one bounded patch-attempt page from normalized store facts."""
    return build_bounded_graph_patch_attempts_response(
        run_id,
        page,
        current_graph_position=current_graph_position,
        limit=limit,
    )


def present_graph_patch_attempts_from_events(
    run_id: str,
    events: list[EventEnvelope],
    *,
    current_graph_position: int | None = None,
) -> GraphPatchAttemptsResponse:
    """Present patch attempts from the offline event adapter."""
    return build_graph_patch_attempts_response(
        run_id,
        events,
        current_graph_position=current_graph_position,
    )


def present_graph_health(
    run_id: str,
    health: BoundedGraphHealth,
) -> GraphHealthResponse:
    """Present bounded health facts without reading storage or replaying history."""
    return build_bounded_graph_health_response(run_id, health)


def present_graph_health_from_events(
    run_id: str,
    events: list[EventEnvelope],
) -> GraphHealthResponse:
    """Present health from the offline event adapter."""
    return build_graph_health_response(run_id, events)
