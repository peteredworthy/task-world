"""Pure prompt and packet assembly helpers for graph dispatch."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, ConfigDict, ValidationError

from orchestrator.artifacts import ArtifactStore, StoredArtifactRef
from orchestrator.graph import (
    edge_by_id,
    accepted_declared_batch_ids,
    decision_answer_schema_for_node,
    decision_submission_schema_for_node,
    decision_plan_requirement_catalogue_for_node,
    planner_generation_budget,
    planner_generations_view,
    edges_view,
    evidence_closure_for_node,
    environment_failures_view,
    execution_attempts_view,
    file_state_records_view,
    ResolvedVerificationDecisionContext,
    resolve_verification_decision_context,
    input_bindings_view,
    input_bindings_for_node_view,
    last_deferred_reasons_view,
    node_kinds_view,
    node_states_view,
    node_task_regions_view,
    program_packet,
    declared_grade_failures,
    program_task_packet,
    planner_session_carryovers_view,
    planner_sessions_view,
    planner_freshness_packet_view,
    planner_patch_facts_view,
    output_record_payloads_view,
    record_payloads_view,
    ready_nodes_view,
    routine_snapshot_dynamic_feature_view,
    semantic_schema_declarations_view,
    correction_superseded_task_region_id,
    thaw_json,
    DEFAULT_NODE_CONTRACTS,
    EventEnvelope,
    GraphProjection,
    resolve_decision_context,
    resolve_decision_applicability,
    required_batch_commands_view,
    frozen_feature_specification,
    task_revision_feedback_view,
    task_builder_checkpoint_view,
    task_unit_escalation_brief_view,
    task_unit_worker_candidate_view,
    RequirementRecord,
    RevisionAssessment,
    TaskRevisionFeedback,
)
from orchestrator.graph import check_command_invocation, resolve_check_command_definition
from orchestrator.graph import (
    FileStateRecord,
    GapClassificationRecord,
    InputBindingProjection,
)
from orchestrator.graph import PLANNER_OPS
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from orchestrator.graph_runtime.horizon_templates import horizon_region_templates
from orchestrator.graph_runtime.submission_gate import (
    PROJECT_HOST_VALIDATION_SOURCE,
    SubmissionGateCommandSummary,
    SubmissionValidationWitness,
)
from orchestrator.graph_runtime.task_context import MAX_TASK_CONTEXT_CHARS

if TYPE_CHECKING:
    from orchestrator.graph_runtime.dispatch import GraphDispatchContext


MAX_GRAPH_PROMPT_CHARS = 60_000
MAX_GRAPH_JSON_SECTION_CHARS = 36_000
MAX_GRAPH_PROMPT_FIELD_CHARS = 8_000
# Revision feedback rides inside required prompt sections, so it is bounded on
# its own: whole findings are dropped from the end and counted, never cut mid-way.
MAX_REVISION_PACKET_CHARS = 12_000
MAX_REVISION_TEXT_CHARS = 1_200
MAX_REVISION_CHANGED_PATHS = 40
_PASSING_GRADES = frozenset({"a", "pass", "passed", "ok", "yes"})
_PREVIOUS_REVIEW_HEADING = "Previous review packet:"
_FINAL_AUDIT_HANDOFF_HEADING = "Accepted predecessor handoffs:"

_PLAN_TEST_GUIDANCE = (
    "Identify the user outcomes at risk and how to observe success and failure. "
    "Defer function-level cases until the implementation exists."
)
_BEHAVIOR_TEST_GUIDANCE = (
    "Trace the user outcome through the implemented path. Test observable behavior through "
    "public interfaces. Check invariants where they apply, including equivalent inputs. "
    "For each new or changed function, cover multiple input/output pairs. Inspect branches "
    "to choose values just below, at and above boundaries. Derive expected results "
    "independently from the requirements. For workflows, exercise success and each defined "
    "failure, including resulting state. Combine unit, integration and end-to-end checks "
    "according to risk. Never use MagicMock, patch, monkeypatch, spies or equivalent mocking "
    "tools. Inject real dependencies or explicit test implementations."
)

RECORD_DISPLAY_RULE = (
    "display_mirrors restores named fields from SOURCE into OWNER for OWNER_from_SOURCE; "
    "restore record_from_value first. Correction: flatten identity/value/envelope first."
)
FACT_REFERENCE_RULE = (
    "fact_ref is eN canonical value or oN obligation text, then JSON pointer. "
    "literal_json preserves a literal object without interpreting its contents."
)


def _same_json(left: Any, right: Any) -> bool:
    """JSON identity distinguishes bool, int and float, including nested values."""
    return json.dumps(left, sort_keys=True, separators=(",", ":")) == json.dumps(
        right, sort_keys=True, separators=(",", ":")
    )


def _canonical_record_display(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep each canonical value and every unique envelope fact verbatim.

    Explicit field inheritance makes the original JSON reconstructible. Only
    identical mirrors are removed; hashes, policies and output are not proxies
    for their original facts. The caller's canonical record is never modified.
    """
    result = dict(raw)
    value = raw.get("value")
    typed_value = cast(dict[str, Any], value) if isinstance(value, dict) else {}
    mirrors: dict[str, list[str]] = {}
    for key, item in raw.items():
        if (
            isinstance(item, (dict, list))
            and key in typed_value
            and _same_json(item, typed_value[key])
        ):
            result.pop(key)
            mirrors.setdefault("record_from_value", []).append(key)
    prior_owners: list[str] = []
    for owner in ("payload", "provenance", "evidence"):
        nested = result.get(owner)
        if not isinstance(nested, dict):
            continue
        unique = dict(cast(dict[str, Any], nested))
        for key, item in cast(dict[str, Any], nested).items():
            source = (
                "record"
                if key in result and _same_json(item, result[key])
                else "value"
                if key in typed_value and _same_json(item, typed_value[key])
                else None
            )
            if source is None:
                source = next(
                    (
                        prior
                        for prior in prior_owners
                        if key in result[prior] and _same_json(item, result[prior][key])
                    ),
                    None,
                )
            if source is not None:
                unique.pop(key)
                mirrors.setdefault(f"{owner}_from_{source}", []).append(key)
        result[owner] = unique
        prior_owners.append(owner)
    if mirrors:
        result["display_mirrors"] = mirrors
    return result


def _verification_fact_display(evidence: dict[str, Any]) -> dict[str, Any]:
    """Reference repeated facts while leaving canonical values and duties literal.

    Existing evidence and obligation aliases locate the full facts. Canonical
    JSON keys preserve types and array ordering. References cannot introduce
    evidence or change the compiler's sealed aliases, records or read set.
    """
    facts: dict[str, str] = {}

    def encoded(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    def collect(value: Any, pointer: str) -> None:
        if isinstance(value, (str, list, dict)) and len(encoded(value)) > 40:
            facts.setdefault(encoded(value), pointer)
        if isinstance(value, dict):
            typed_value = cast(dict[str, Any], value)
            for key in sorted(typed_value):
                item = typed_value[key]
                token = key.replace("~", "~0").replace("/", "~1")
                collect(item, f"{pointer}/{token}")
        elif isinstance(value, list):
            for index, item in enumerate(cast(list[Any], value)):
                collect(item, f"{pointer}/{index}")

    aliases = {
        evidence["evidence_aliases"][alias]: alias
        for alias in sorted(evidence["evidence_aliases"], key=lambda key: int(key[1:]))
    }
    for record in sorted(
        evidence["canonical_evidence"], key=lambda item: int(aliases[item["record_id"]][1:])
    ):
        value = record["record_payload"].get("value")
        if value is not None:
            collect(value, aliases[record["record_id"]])
    for obligation in sorted(evidence["obligations"], key=lambda item: int(item["alias"][1:])):
        collect(obligation["text"], obligation["alias"])

    def reference(value: Any) -> Any:
        pointer = facts.get(encoded(value))
        replacement = {"fact_ref": pointer}
        if pointer is not None and len(encoded(replacement)) < len(encoded(value)):
            return replacement
        if isinstance(value, dict):
            typed_value = cast(dict[str, Any], value)
            if set(typed_value) in ({"fact_ref"}, {"literal_json"}):
                return {"literal_json": typed_value}
            return {key: reference(item) for key, item in typed_value.items()}
        if isinstance(value, list):
            return [reference(item) for item in cast(list[Any], value)]
        return value

    return {
        key: value
        if key in {"canonical_evidence", "obligations", "evidence_aliases", "candidate_record_ids"}
        else reference(value)
        for key, value in evidence.items()
    }


class FailedEvidenceDisplay(BaseModel):
    """Lossless canonical values with one copy of each accepted record envelope."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    record_id: str
    producer_node_id: str
    graph_position: int | None
    record_sha256: str
    value: dict[str, Any]
    envelope: dict[str, Any]


def _failed_evidence_display(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep substantive values verbatim; normalize only identical envelope mirrors."""
    envelope = _canonical_record_display(raw)
    value = envelope.pop("value")
    identity = {
        key: envelope.pop(key)
        for key in ("record_id", "producer_node_id", "graph_position")
        if key in envelope
    }
    position = identity.pop("graph_position", None)
    return FailedEvidenceDisplay(
        **identity,
        graph_position=position,
        record_sha256="sha256:"
        + hashlib.sha256(
            json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        value=value,
        envelope=envelope,
    ).model_dump(mode="json")


async def hydrate_artifact_excerpt(
    store: ArtifactStore,
    ref: StoredArtifactRef,
    *,
    max_chars: int = MAX_GRAPH_PROMPT_FIELD_CHARS,
) -> str:
    """Read a verified artifact through the injected store and bound its text excerpt."""
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    content = await store.read(ref)
    return content.decode(ref.encoding or "utf-8", errors="replace")[:max_chars]


def _bounded_prompt(prompt: str) -> str:
    if len(prompt) <= MAX_GRAPH_PROMPT_CHARS:
        return prompt
    omitted = len(prompt) - MAX_GRAPH_PROMPT_CHARS
    suffix = f"\n[graph prompt truncated; omitted_chars={omitted}]"
    return f"{prompt[: MAX_GRAPH_PROMPT_CHARS - len(suffix)]}{suffix}"


def _bounded_json(value: object, *, max_chars: int = MAX_GRAPH_JSON_SECTION_CHARS) -> str:
    if _is_decision_packet(value):
        return _bounded_decision_json(cast(dict[str, Any], value), max_chars=max_chars)
    encoded = json.dumps(value, sort_keys=True)
    if len(encoded) <= max_chars:
        return encoded
    preview: dict[str, Any] = {"truncated": True, "original_chars": len(encoded), "preview": ""}
    if len(json.dumps(preview, sort_keys=True)) > max_chars:
        raise InvalidExecutionContractError("JSON section limit cannot report its omitted evidence")
    low, high = 0, len(encoded)
    while low < high:
        count = (low + high + 1) // 2
        preview["preview"] = encoded[:count]
        if len(json.dumps(preview, sort_keys=True)) <= max_chars:
            low = count
        else:
            high = count - 1
    preview["preview"] = encoded[:low]
    return json.dumps(preview, sort_keys=True)


def _required_json_section(value: object, *, label: str) -> str:
    encoded = json.dumps(value, sort_keys=True)
    if len(encoded) > MAX_GRAPH_JSON_SECTION_CHARS:
        raise InvalidExecutionContractError(
            f"required {label} needs {len(encoded)} characters; "
            f"section limit is {MAX_GRAPH_JSON_SECTION_CHARS}"
        )
    return encoded


def _is_decision_packet(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    packet = cast(dict[str, Any], value)
    return all(
        key in packet
        for key in ("question", "available_choices", "answer_schema", "bound_evidence")
    )


_DECISION_REQUIRED_EVIDENCE_FIELDS: dict[str, tuple[str, ...]] = {
    "discovery_brief": ("requirements", "check_policy", "planning_stage_policy"),
    "implementation_plan": (
        "requirements",
        "plan_contract",
        "requirement_selection_policy",
        "check_policy",
        "feature_specification",
        "discovery_objective",
        "discovery_obligations",
        "planning_stage_policy",
    ),
    "correction_decision": (
        "canonical_record_display_rule",
        "feature_specification",
        "correction_phase",
        "requirement_selection_policy",
        "plan",
        "revision_policy",
        "failure_evidence",
        "selected_discovery_obligations",
        "requirements",
        "scope",
        "scope_item_choices",
        "scope_selection_policy",
        "selected_batch",
        "accepted_baseline",
        "requirement_aliases",
        "evidence_aliases",
        "planning_policy",
        "check_policy",
    ),
    "verification_decision": (
        "canonical_record_display_rule",
        "semantic_stage",
        "judgment_policy",
        "batch_assessment",
        "candidate_record_ids",
        "obligations",
        "mandatory_check_receipts",
        "predecessor_batches",
        "evidence_aliases",
        "canonical_evidence",
        "execution_boundaries",
        "unavailable_evidence",
        "check_policy",
        "candidate_inspections",
        "protocol_history",
        "feature_specification",
    ),
    "batch_decision": (
        "requirement_selection_policy",
        "selected_batch",
        "plan",
        "revision_policy",
        "requirements",
        "check_policy",
        "feature_specification",
        "planning_policy",
    ),
    "work_result": ("evidence_aliases", "semantic_stage", "task_region_id"),
}

_DECISION_OPTIONAL_EVIDENCE_PRIORITY: dict[str, tuple[str, ...]] = {
    "discovery_brief": ("feature_spec_content", "feature_spec_path", "source_references"),
    "implementation_plan": ("source_references",),
    "correction_decision": ("source_references",),
    "verification_decision": ("bound_records", "source_references"),
    "batch_decision": ("source_references",),
    "work_result": ("source_references",),
}


def _bounded_decision_json(
    packet: dict[str, Any], *, max_chars: int, family: str | None = None
) -> str:
    """Bound optional decision evidence while keeping its answer contract intact."""
    encoded = json.dumps(packet, sort_keys=True)
    if len(encoded) <= max_chars:
        return encoded

    evidence = packet.get("bound_evidence")
    if not isinstance(evidence, dict):
        raise InvalidExecutionContractError("decision packet has no bound-evidence object")
    bound_evidence = cast(dict[str, Any], evidence)
    required_fields = _DECISION_REQUIRED_EVIDENCE_FIELDS.get(family or "", ())
    core_evidence = {key: bound_evidence[key] for key in required_fields if key in bound_evidence}
    core = {
        "question": packet["question"],
        "available_choices": packet["available_choices"],
        "answer_schema": packet["answer_schema"],
        "bound_evidence": core_evidence,
    }
    core_encoded = json.dumps(core, sort_keys=True)
    if len(core_encoded) > max_chars:
        raise InvalidExecutionContractError(
            "required decision question, choices, evidence contract, and answer schema "
            f"need {len(core_encoded)} characters; packet limit is {max_chars}"
        )

    preferred = _DECISION_OPTIONAL_EVIDENCE_PRIORITY.get(family or "", ())
    optional_keys = [key for key in preferred if key in bound_evidence and key not in core_evidence]
    optional_keys.extend(
        key
        for key in sorted(bound_evidence)
        if key not in core_evidence and key not in optional_keys
    )
    optional_omissions: list[dict[str, int | str]] = [
        {
            "section": f"bound_evidence.{key}",
            "original_chars": len(json.dumps(bound_evidence[key], sort_keys=True)),
            "omitted_chars": len(json.dumps(bound_evidence[key], sort_keys=True)),
        }
        for key in optional_keys
    ]
    omissions: list[dict[str, int | str]] = []
    result = core
    for index, key in enumerate(optional_keys):
        # Earlier previews must leave room to disclose every later omission.
        # Otherwise a large first preview consumes the reporting budget and
        # makes a later, safely omittable section abort the complete packet.
        remaining_omissions = optional_omissions[index + 1 :]
        value = bound_evidence[key]
        evidence_copy = cast(dict[str, Any], result["bound_evidence"])
        evidence_copy[key] = value
        candidate = dict(result)
        candidate.pop("omitted_optional_sections", None)
        if omissions or remaining_omissions:
            candidate["omitted_optional_sections"] = [*omissions, *remaining_omissions]
        candidate_json = json.dumps(candidate, sort_keys=True)
        if len(candidate_json) <= max_chars:
            result = candidate
            continue

        # If a full optional section cannot fit, label any preview as
        # incomplete evidence and keep an omission count even when no preview
        # fits alongside the required contract.
        evidence_copy.pop(key)
        original_json = json.dumps(value, sort_keys=True)
        preview_value = {
            "truncated": True,
            "original_chars": len(original_json),
            "preview": "",
        }
        evidence_copy[key] = preview_value
        omission = {
            "section": f"bound_evidence.{key}",
            "original_chars": len(original_json),
            "omitted_chars": len(original_json),
        }
        omissions.append(omission)
        candidate = dict(result)
        candidate["omitted_optional_sections"] = [*omissions, *remaining_omissions]
        if len(json.dumps(candidate, sort_keys=True)) > max_chars:
            evidence_copy.pop(key)
            if len(json.dumps(candidate, sort_keys=True)) > max_chars:
                raise InvalidExecutionContractError(
                    "decision packet cannot report omitted optional evidence within its limit"
                )
            result = candidate
            continue
        low, high = 0, len(original_json)
        while low < high:
            preview_chars = (low + high + 1) // 2
            preview_value["preview"] = original_json[:preview_chars]
            omission["omitted_chars"] = max(1, len(original_json) - preview_chars)
            if len(json.dumps(candidate, sort_keys=True)) <= max_chars:
                low = preview_chars
            else:
                high = preview_chars - 1
        preview_value["preview"] = original_json[:low]
        omission["omitted_chars"] = max(1, len(original_json) - low)
        result = candidate

    rendered = json.dumps(result, sort_keys=True)
    if len(rendered) > max_chars:
        raise InvalidExecutionContractError("bounded decision packet exceeded its character limit")
    return rendered


def _bounded_text(value: object, *, max_chars: int = MAX_GRAPH_PROMPT_FIELD_CHARS) -> str:
    text = str(value)
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    suffix = f"\n[truncated; omitted_chars={omitted}]"
    return f"{text[: max_chars - len(suffix)]}{suffix}"


def _candidate_host_validation(context: GraphDispatchContext) -> dict[str, str | bool] | None:
    """Show the recorded host check for the exact accepted candidate snapshot."""
    for execution_id, attempt in execution_attempts_view(context.graph_projection).items():
        if (
            attempt.completion_disposition != "finalized_accepted"
            or attempt.staged_snapshot_id != context.base_snapshot_id
            or attempt.validation_witness is None
        ):
            continue
        try:
            witness = SubmissionValidationWitness.model_validate(
                thaw_json(attempt.validation_witness)
            )
        except ValidationError:
            return None
        if (
            witness.run_id != context.run_id
            or witness.execution_id != execution_id
            or witness.validated_boundary.snapshot_id != context.base_snapshot_id
            or witness.validated_boundary.commit_sha != attempt.staged_commit_sha
            or witness.validated_boundary.tree_sha != attempt.staged_tree_sha
        ):
            return None
        for result in witness.commands:
            if result.source == PROJECT_HOST_VALIDATION_SOURCE:
                receipt: dict[str, str | bool] = {
                    "command": _bounded_text(result.command),
                    "status": result.status,
                    "snapshot_id": witness.validated_boundary.snapshot_id,
                    "tree_sha": witness.validated_boundary.tree_sha,
                }
                if isinstance(result, SubmissionGateCommandSummary) and result.command_truncated:
                    receipt["command_truncated"] = True
                    if witness.durable_audit_reference is not None:
                        receipt["durable_audit_reference"] = witness.durable_audit_reference
                return receipt
    return None


def _verifier_packet(context: GraphDispatchContext) -> dict[str, Any]:
    node = context.node_payload
    _validate_verifier_contract(node)
    citations = _evaluated_record_citations(context)
    candidate_record_ids = _unique_record_ids(
        [
            *_bound_record_ids_for_ports(
                context,
                ("candidate_under_test", "candidate", "semantic_artifact"),
            ),
            *citations.get("candidate_record_ids", []),
        ]
    )
    requirement_record_ids = _bound_record_ids_for_ports(
        context,
        tuple(
            port
            for port in sorted(
                input_bindings_view(context.graph_projection).get(context.node_id, {})
            )
            if port == "requirement" or port.startswith("requirement_")
        ),
    )
    candidate_evidence: dict[str, Any] = {
        "bound_candidate_or_artifact_record_ids": candidate_record_ids,
    }
    host_validation = _candidate_host_validation(context)
    if host_validation is not None:
        candidate_evidence["host_validation"] = host_validation
    packet = {
        "node_id": context.node_id,
        "task_region_id": node.get("task_region_id", context.node_id),
        "candidate_id": _candidate_id_for_verifier(context),
        "semantic_stage": node.get("semantic_stage"),
        "semantic_schema_id": node.get("semantic_schema_id"),
        "semantic_schema_version": node.get("semantic_schema_version"),
        "objective": _verifier_objective(node, context),
        "acceptance_obligations": _verifier_acceptance_obligations(node),
        "requirements": list(context.requirements),
        "rubric": _effective_verifier_rubric(node),
        "candidate_evidence": candidate_evidence,
        "requirement_evidence": {
            "bound_requirement_ids": _string_list(node.get("bound_requirement_ids")),
            "resolved_requirements": list(context.requirements),
            "bound_requirement_record_ids": requirement_record_ids,
        },
        "bound_records": _planner_evidence(
            context,
            context.graph_projection,
        )["bound_records"],
        "cited_evidence_records": _hydrated_cited_records(
            context.graph_projection,
            _indirect_cited_record_ids(context, citations),
        ),
        "evaluated_record_citations": citations,
        "required_report_schema": {
            "record_kind": "verification",
            "port": "verification_report",
            "schema": "VerificationReport",
            "required_fields": [
                "candidate_id",
                "outcome",
                "value.outcome",
                "value.grades",
                "evidence.evaluated_record_ids",
            ],
            "outcome_values": ["passed", "failed"],
        },
    }
    if context.clarification_decisions:
        packet["human_clarification_decisions"] = list(context.clarification_decisions)
    packet.update(_verifier_revision_packet(context))
    return packet


def _verifier_revision_packet(context: GraphDispatchContext) -> dict[str, Any]:
    feedback = task_revision_feedback_view(context.graph_projection, context.node_id)
    if feedback is None:
        return {}
    # Independent legacy checks have no reviewer input. A reviewer that
    # consumes mechanical results also needs the prior failed receipts, even
    # when every grade passed. Typed judgments already carry those receipts.
    include_checks = bool(feedback.check_results) and any(
        key.startswith("check_result_")
        for key in input_bindings_for_node_view(context.graph_projection, context.node_id)
    )
    if not feedback.verification_reports and not include_checks:
        return {}
    findings, omitted = _revision_packet_findings(
        feedback, for_worker=False, include_checks=include_checks
    )
    packet: dict[str, Any] = {
        "revision": {
            "number": feedback.revision,
            "of": feedback.revision_budget,
            "previous_candidate_id": feedback.base_candidate_id,
        },
        "previous_findings": findings,
    }
    if omitted:
        packet["omitted_previous_findings"] = omitted
    return packet


def _verifier_revision_lines(packet: dict[str, Any], *, decision: bool = False) -> list[str]:
    revision = packet.get("revision")
    if not isinstance(revision, dict):
        return []
    revision_facts = cast(dict[str, Any], revision)
    drop_rule = (
        "Drop a prior finding when no current obligation covers it. Mention a dropped "
        "finding in a reason only when a current obligation relates to it. Submit only "
        "the offered obligations."
        if decision
        else "If it does not, drop it, say so in the reason of the grade it was "
        "raised against, and do not fail the candidate on it."
    )
    return [
        f"Revision {revision_facts['number']} of {revision_facts['of']}: the previous "
        f"candidate {revision_facts['previous_candidate_id']} failed review.",
        "previous_findings in the packet are claims from the last review to re-test, not requirements.",
        "The task objective, its requirements and the rubric are the grading authority. "
        "The previous verdict is not.",
        "For each previous finding, first decide whether it traces to a requirement or a "
        "rubric item.",
        drop_rule,
        "Re-check each previous finding that does trace to one, and say whether it is "
        "resolved, still open, or regressed.",
        "Grade the full rubric again, not only the previous findings. Fail a grade only for "
        "a requirement or rubric item, and cite that item in the grade's reason.",
    ]


def _validate_verifier_contract(node: dict[str, Any]) -> None:
    if node.get("semantic_stage") != "plan_verification":
        return
    missing: list[str] = []
    objective = node.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        missing.append("objective")
    acceptance = _verifier_acceptance_obligations(node)
    if not acceptance or any(not obligation.strip() for obligation in acceptance):
        missing.append("acceptance")
    if missing:
        fields = ", ".join(missing)
        raise InvalidExecutionContractError(
            "plan_verification verifier requires a complete stage contract; "
            f"missing or empty fields: {fields}"
        )


def _verifier_objective(node: dict[str, Any], context: GraphDispatchContext) -> str | None:
    """The objective for the verifier's packet.

    Context placeholders point at the Objective line above the packet, which
    carries their text, so the prompt holds each context file once.
    """
    objective = node.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        return None
    return _bounded_text(_render_task_text(objective, context, as_reference=True))


def _verifier_objective_line(
    node: dict[str, Any], context: GraphDispatchContext, packet: dict[str, Any]
) -> str:
    """The Objective line, with the task's context files rendered in full."""
    objective = node.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        return _bounded_text(packet["objective"])
    return _bounded_text(_render_task_text(objective, context), max_chars=_task_text_limit(context))


_CONTEXT_PLACEHOLDER = re.compile(r"\{\{([^{}]+)\}\}")


def _render_task_text(
    text: str, context: GraphDispatchContext, *, as_reference: bool = False
) -> str:
    """Substitute the task's `context_from` placeholders that dispatch loaded.

    Placeholders with no loaded value stay literal, as the routine wrote them.
    """
    values = context.task_context_values
    if not values:
        return text

    def replacement(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            return match.group(0)
        if as_reference:
            return f"[context {key.removeprefix('context.')!r}: shown under Objective above]"
        return values[key]

    return _CONTEXT_PLACEHOLDER.sub(replacement, text)


def _task_text_limit(context: GraphDispatchContext) -> int:
    """Task text may grow by the rendered context on top of its own field limit."""
    if context.task_context_values:
        return MAX_GRAPH_PROMPT_FIELD_CHARS + MAX_TASK_CONTEXT_CHARS
    return MAX_GRAPH_PROMPT_FIELD_CHARS


def _verifier_acceptance_obligations(node: dict[str, Any]) -> list[str]:
    return _string_list(node.get("acceptance"))


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in cast(list[Any], value) if isinstance(item, str)]


def _effective_verifier_rubric(node: dict[str, Any]) -> list[Any]:
    authored = node.get("rubric")
    if isinstance(authored, list) and authored:
        return list(cast(list[Any], authored))
    if node.get("semantic_stage") != "plan_verification":
        return []
    return [
        "Coverage: the plan covers the stated objective and every bound requirement.",
        "Feasibility: the proposed work is technically executable within the declared scope and constraints.",
        "Obligations: the plan explicitly addresses every acceptance obligation.",
        "Evidence: plan claims are grounded in the exact bound semantic artifact/candidate and requirement evidence.",
        "Downstream implementation plan: the plan identifies implementable work and validation steps; assess the plan itself without requiring implementation or downstream tests to be complete at this stage.",
    ]


def _summarizer_packet(context: GraphDispatchContext) -> dict[str, Any]:
    node = context.node_payload
    return {
        "node_id": context.node_id,
        "task_region_id": node.get("task_region_id", context.node_id),
        "source_records": _planner_evidence(
            context,
            context.graph_projection,
        )["bound_records"].get("source_records", []),
        "required_summary_schema": {
            "record_kind": "output",
            "record_type": "analysis_summary",
            "port": "analysis_summary",
            "schema": "AnalysisSummary",
            "required_fields": [
                "summary",
                "source_record_ids",
                "lossiness",
                "omitted_details",
            ],
            "lossiness_values": ["lossless", "lossy"],
        },
    }


def _decision_check_policy(context: GraphDispatchContext, policy: dict[str, Any]) -> dict[str, Any]:
    """Describe offered executable bindings without implying they have run."""
    result = dict(policy)
    offered = policy.get("available_bindings")
    bindings = (
        _string_list(cast(list[Any], offered))
        if isinstance(offered, list)
        else ["dynamic_feature_hidden_oracle"]
    )
    invocations: dict[str, dict[str, Any]] = {}
    for binding in bindings:
        definition = resolve_check_command_definition(
            {"node_id": "offered-check-binding", "command_binding": binding},
            [],
            projection=context.graph_projection,
        )
        invocation = check_command_invocation(definition) if definition is not None else None
        if invocation is None:
            if isinstance(offered, list):
                raise InvalidExecutionContractError(
                    f"offered check binding {binding!r} has no executable invocation"
                )
            continue
        command, command_text, shell = invocation
        invocations[binding] = {
            "command_text": command_text,
            "invocation": command,
            "shell": shell,
            "source": definition.get("source") if definition is not None else None,
            "execution_evidence": False,
        }
    result["available_bindings"] = list(invocations)
    result["binding_invocations"] = invocations
    result["required_batch_commands"] = dict(
        required_batch_commands_view(context.graph_projection).object_items()
    )
    result["execution_declaration_rule"] = (
        "Declare every task-required executable command in the batch checks using its "
        "exact command_definition and arguments, or an offered binding resolving to that "
        "exact invocation. A prose mention in acceptance, objective, review points, summary "
        "or implementation notes does not schedule a command. A different argument variant "
        "or broader oracle is not an execution receipt for the required command."
    )
    result["final_dynamic_acceptance_is_runtime_owned"] = True
    result["execution_protocol"] = _execution_protocol()
    return result


def _execution_protocol() -> dict[str, Any]:
    return {
        "ordered_stages": [
            "The worker produces an immutable candidate and file-state snapshot; runtime reads bounded eligible classified source Git facts from the staged manifest before publication, including prior outputs still present in that exact candidate. File-state paths separately describe this execution's delta; no full clean-repository inventory is implied.",
            "The runtime executes the declared checks against the accepted candidate snapshot.",
            "A fresh independent verifier inspects the canonical candidate facts and exact check receipts, then authors findings.",
        ],
        "feasibility_rule": "Do not promise independent LLM judgment before the declared checks. Explicit task ordering that conflicts with this protocol is a feasibility blocker; never waive or silently reorder a requirement.",
        "inspection_scope": "Runtime Git observations are direct read-only facts, not an earlier independent LLM judgment or proof of arbitrary properties.",
        "check_workspace": "Declared checks execute in an isolated clean Git checkout of the accepted candidate snapshot. Previously untracked candidate artifacts are tracked in that snapshot; a check must not assume the worker's earlier dirty or untracked Git status persists there.",
    }


def _canonical_verifier_evidence(
    projection: GraphProjection, record_ids: list[str]
) -> list[dict[str, Any]]:
    """Hydrate required evidence bodies with explicit, local display bounds."""
    records = _hydrated_cited_records(projection, record_ids)
    for record in records:
        payload = record.get("record_payload")
        if not isinstance(payload, dict):
            continue
        typed_payload = cast(dict[str, Any], payload)
        value = typed_payload.get("value")
        if typed_payload.get("record_type") == "candidate" and isinstance(value, dict):
            typed_payload["value"] = {
                key: item
                for key, item in cast(dict[str, Any], value).items()
                if key in {"file_state_record_id", "file_state_record_ids"}
            }
        elif typed_payload.get("record_type") == "check_result" and isinstance(value, dict):
            typed_value = cast(dict[str, Any], value)
            for stream in ("stdout", "stderr"):
                tail = typed_value.get(f"{stream}_tail")
                if isinstance(tail, str) and len(tail) > 512:
                    typed_value[f"{stream}_tail"] = tail[-512:]
                    typed_value[f"{stream}_tail_omitted_chars"] = len(tail) - 512
                    typed_value[f"{stream}_truncated"] = True
        record["record_payload"] = _canonical_record_display(typed_payload)
    return records


def _plan_requirement_selection_policy() -> dict[str, Any]:
    return {
        "selection_field": "batches[].requirements (including replacement plans and additional batches)",
        "selection_rule": "Use only aliases in the supplied requirements catalogue. Requirement text and internal logical IDs are not selectors. Do not invent aliases or split one requirement into new aliases.",
        "coverage_rule": "The complete plan must cover every supplied alias at least once. Multiple batches may cover the same alias; all checks and acceptance constraints still apply.",
    }


def _verifier_evidence_display(
    context: GraphDispatchContext, protected: dict[str, Any]
) -> list[dict[str, Any]]:
    """Hydrate current evidence once and reference exact typed predecessor facts.

    The full canonical records remain sealed in the decision read set. Prior
    source bytes are already inspected in the current candidate; duplicating
    their old candidate and file inventories adds no predecessor judgment.
    """
    predecessors = cast(list[dict[str, Any]], protected["predecessor_batches"])
    prior_ids = {
        identity
        for item in predecessors
        for identity in (
            item["report_record_id"],
            *(receipt["record_id"] for receipt in item["mandatory_check_receipts"]),
        )
    }
    aliases = cast(dict[str, str], protected["evidence_aliases"])
    ids = [
        aliases[alias]
        for alias in sorted(aliases, key=lambda alias: int(alias[1:]))
        if aliases[alias] not in prior_ids
    ]
    records = _canonical_verifier_evidence(context.graph_projection, ids)
    for index, predecessor in enumerate(predecessors):
        records.append(
            {
                "record_id": predecessor["report_record_id"],
                "record_payload": {
                    "record_id": predecessor["report_record_id"],
                    "graph_position": predecessor["report_position"],
                    "candidate_id": predecessor["candidate_record_id"],
                    "outcome": predecessor["report_outcome"],
                },
                "predecessor_batch_reference": f"bound_evidence.predecessor_batches[{index}]",
            }
        )
        for receipt_index, receipt in enumerate(predecessor["mandatory_check_receipts"]):
            records.append(
                {
                    "record_id": receipt["record_id"],
                    "record_payload": {
                        "record_id": receipt["record_id"],
                        "candidate_id": receipt["candidate_record_id"],
                        "value": {
                            "command_text": receipt["command_text"],
                            "status": receipt["status"],
                        },
                    },
                    "mandatory_check_receipt_reference": f"bound_evidence.predecessor_batches[{index}].mandatory_check_receipts[{receipt_index}]",
                }
            )
    return records


def _decision_packet(
    context: GraphDispatchContext,
    *,
    verification: ResolvedVerificationDecisionContext | None = None,
) -> dict[str, Any]:
    """Render only model-facing judgment inputs for an activated decision."""
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    if applicability is None:
        raise InvalidExecutionContractError("decision packet requires decision-v1 authority")
    resolved = verification or resolve_decision_context(context.graph_projection, context.node_id)
    protected = resolved.protected_question_context()
    _schema_id, _schema_version, _schema_sha256, schema = decision_answer_schema_for_node(
        context.graph_projection, context.node_id
    )
    schema = decision_submission_schema_for_node(context.graph_projection, context.node_id)
    if applicability.family == "discovery_brief":
        evidence = dict(protected["bound_evidence"])
        evidence["check_policy"] = _decision_check_policy(context, evidence["check_policy"])
        return {
            "question": protected["question"],
            "bound_evidence": evidence,
            "available_choices": protected["scope_choices"],
            "answer_schema": schema,
        }
    if applicability.family == "implementation_plan":
        return {
            "question": protected["question"],
            "bound_evidence": {
                "requirements": protected["requirements"],
                "requirement_selection_policy": _plan_requirement_selection_policy(),
                "plan_contract": protected["plan_contract"],
                "check_policy": _decision_check_policy(context, protected["check_policy"]),
                "feature_specification": frozen_feature_specification(
                    context.graph_projection, resolved.routine_snapshot_record_id
                ),
                "source_references": protected["source_references"],
                "discovery_objective": protected["discovery_objective"],
                "discovery_obligations": protected["discovery_obligations"],
                "planning_stage_policy": protected["planning_stage_policy"],
            },
            "available_choices": protected["check_policy"]["available_bindings"],
            "answer_schema": schema,
        }
    if applicability.family == "correction_decision":
        selected_batch = protected["selected_batch"]
        if selected_batch is not None:
            selected_batch = {
                "plan_record_id": getattr(resolved, "plan_record_id"),
                "key": selected_batch["key"],
                "index": next(
                    index
                    for index, batch in enumerate(protected["plan"]["batches"])
                    if batch == selected_batch
                ),
                "reference": "bound_evidence.plan.batches[index]",
            }
        failure_evidence = {
            key: _failed_evidence_display(value) if value is not None else None
            for key, value in protected["failure_evidence"].items()
        }
        return {
            "question": protected["question"],
            "bound_evidence": {
                "feature_specification": protected["feature_specification"],
                "correction_phase": protected["correction_phase"],
                "canonical_record_display_rule": RECORD_DISPLAY_RULE,
                "plan": protected["plan"],
                "revision_policy": protected["revision_policy"],
                "failure_evidence": failure_evidence,
                "selected_discovery_obligations": protected["selected_discovery_obligations"],
                "requirements": decision_plan_requirement_catalogue_for_node(
                    context.graph_projection, context.node_id
                ),
                "requirement_selection_policy": _plan_requirement_selection_policy(),
                "scope": protected["scope"],
                "scope_item_choices": protected["scope_item_choices"],
                "scope_selection_policy": protected["scope_selection_policy"],
                "selected_batch": selected_batch,
                "accepted_baseline": protected["accepted_baseline"],
                "requirement_aliases": protected["requirement_aliases"],
                "evidence_aliases": protected["evidence_aliases"],
                "planning_policy": {
                    "planning_horizon": protected["planning_horizon"],
                    "remaining_horizons": protected["remaining_horizons"],
                },
                "check_policy": _decision_check_policy(context, protected["check_policy"]),
            },
            "available_choices": protected["available_dispositions"],
            "answer_schema": schema,
        }
    if applicability.family == "verification_decision":
        predecessors = [dict(item) for item in protected["predecessor_batches"]]
        for item in predecessors:
            baseline = next(
                (
                    event
                    for event in context.graph_events
                    if event.event_type == "runner_baseline_recorded"
                    and event.payload.get("execution_id") == item["current_execution_id"]
                ),
                None,
            )
            item["current_baseline_position"] = baseline.position if baseline is not None else None
            item["chronology_scope"] = (
                "Exact causal predecessor check and verifier records precede the current worker's lease grant and baseline; these receipts concern only the predecessor candidate."
            )
        return {
            "question": protected["question"],
            "bound_evidence": _verification_fact_display(
                {
                    "semantic_stage": protected["semantic_stage"],
                    "canonical_record_display_rule": f"{RECORD_DISPLAY_RULE} {FACT_REFERENCE_RULE}",
                    "judgment_policy": protected["judgment_policy"],
                    "batch_assessment": protected["batch_assessment"],
                    "candidate_record_ids": protected["candidate_record_ids"],
                    "candidate_inspections": protected["candidate_inspections"],
                    "protocol_history": protected["protocol_history"],
                    "feature_specification": protected["feature_specification"],
                    "obligations": protected["obligations"],
                    "mandatory_check_receipts": protected["mandatory_check_receipts"],
                    "predecessor_batches": predecessors,
                    "evidence_aliases": protected["evidence_aliases"],
                    "canonical_evidence": _verifier_evidence_display(context, protected),
                    "execution_boundaries": protected["execution_boundaries"],
                    "unavailable_evidence": protected["unavailable_evidence"],
                    "check_policy": _decision_check_policy(context, {}),
                    "bound_records": _planner_evidence(context, context.graph_projection)[
                        "bound_records"
                    ],
                    "source_references": protected["source_references"],
                }
            ),
            "available_choices": ["A", "B", "C", "D", "F"],
            "answer_schema": schema,
        }
    requirements = decision_plan_requirement_catalogue_for_node(
        context.graph_projection, context.node_id
    )
    return {
        "question": protected["question"],
        "bound_evidence": {
            "selected_batch": protected["selected_batch"],
            "feature_specification": protected["feature_specification"],
            "plan": protected["plan"],
            "revision_policy": protected["revision_policy"],
            "requirements": requirements,
            "requirement_selection_policy": _plan_requirement_selection_policy(),
            "check_policy": _decision_check_policy(context, protected["check_policy"]),
            "planning_policy": {
                "planning_horizon": protected["planning_horizon"],
                "remaining_horizons": protected["remaining_horizons"],
            },
        },
        "available_choices": protected["available_dispositions"],
        "answer_schema": schema,
    }


_ESCALATION_RULES = (
    "Judge only against the task specification above. A finding that does not trace to "
    "the task is not a reason to keep going, and not a reason to stop.",
    "Choose retry when the same failure is not repeating and specific guidance would let "
    "two more attempts succeed. Put that guidance in reason: what to do first, what not "
    "to do, and which findings matter.",
    "Choose pause when the attempts repeat the same failure, the findings conflict with "
    "the task, or the task needs a scope decision. Put what the operator must decide in "
    "reason.",
    "Submit exactly one recovery_plan: action retry or pause, responsible_actor "
    "escalation_planner, graph_changes [], and reason.",
)


def _escalation_prompt(context: GraphDispatchContext) -> _RenderedPrompt:
    """Brief an escalation planner on a task unit that spent its attempts."""
    brief = task_unit_escalation_brief_view(context.graph_projection, context.node_id)
    if brief is None:
        raise InvalidExecutionContractError(
            f"escalation planner {context.node_id} has no task unit to judge"
        )
    packet = {
        key: brief[key]
        for key in (
            "revisions",
            "latest_findings",
            "builder_checkpoint_count",
            "builder_checkpoints",
            "prior_reviews",
        )
        if key in brief
    }
    text = "\n".join(
        [
            "A task used all of its attempts without passing review. Decide the next step.",
            f"Task: {_bounded_text(brief['title'] or brief['unit_id'])}",
            "Specification: "
            + _bounded_text(
                _render_task_text(str(brief["task_context"] or "not given"), context),
                max_chars=_task_text_limit(context),
            ),
            f"Attempts used: {brief['attempts_used']} of {brief['attempt_budget']}.",
            *_ESCALATION_RULES,
            "",
            "Escalation packet:",
            _required_json_section(packet, label="escalation history"),
        ]
    )
    if len(text) > MAX_GRAPH_PROMPT_CHARS:
        raise InvalidExecutionContractError(
            "required escalation evidence exceeds the runner prompt limit"
        )
    return _RenderedPrompt(text=text, packet=packet)


class _RenderedPrompt(BaseModel):
    """The node text and source packet travel together until dispatch preparation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    text: str
    packet: dict[str, Any]
    previous_review: dict[str, Any] | None = None
    has_handoffs: bool = False


def _prompt_for_node(context: GraphDispatchContext) -> str:
    return _render_prompt(context).text


def _render_prompt(context: GraphDispatchContext) -> _RenderedPrompt:
    if context.node_kind not in {"worker", "verifier"}:
        return _render_node_prompt(context)
    if context.node_payload.get("program_operation"):
        try:
            return _render_node_prompt(context)
        except ValueError as error:
            raise InvalidExecutionContractError(str(error)) from error
    rendered = _render_node_prompt(context)
    try:
        task = program_task_packet(context.graph_projection, context.node_id)
    except ValueError as error:
        raise InvalidExecutionContractError(str(error)) from error
    if not task:
        return rendered
    if context.candidate_reads:
        task["candidate_reads"] = context.candidate_reads.model_dump(mode="json")
    text = (
        rendered.text
        + "\nAssigned work and mandatory evidence:\n"
        + _required_json_section(task, label="assigned work")
    )
    if len(text) > MAX_GRAPH_PROMPT_CHARS:
        raise InvalidExecutionContractError(
            "required task evidence exceeds the runner prompt limit"
        )
    return rendered.model_copy(
        update={"text": text, "packet": {**rendered.packet, "assigned_work": task}}
    )


def _render_node_prompt(context: GraphDispatchContext) -> _RenderedPrompt:
    node = context.node_payload
    if node.get("program_operation"):
        packet = program_packet(context.graph_projection, context.node_id)
        text = (
            "Read only. Submit one object as outputs.semantic_artifact matching the receiver schema.\n"
            "Program input:\n" + _required_json_section(packet, label="program input")
        )
        return _RenderedPrompt(text=text, packet=packet)
    if context.node_kind == "oversight" and context.node_role == "escalation_planner":
        return _escalation_prompt(context)
    if context.node_kind == "verifier":
        test_review = (
            []
            if node.get("semantic_stage") == "plan_verification"
            else [
                "For implementation review, check what the tests actually observed against "
                "the assigned requirements. " + _BEHAVIOR_TEST_GUIDANCE
            ]
        )
        applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
        if applicability is not None and applicability.family == "verification_decision":
            verification = resolve_verification_decision_context(
                context.graph_projection, context.node_id
            )
            packet = _decision_packet(context, verification=verification)
            revision_packet = _verifier_revision_packet(context)
            revision_lines = (
                [
                    "",
                    *_verifier_revision_lines(revision_packet, decision=True),
                    "Cite only the current decision packet's evidence aliases in your findings.",
                    _PREVIOUS_REVIEW_HEADING,
                    json.dumps(revision_packet, sort_keys=True),
                ]
                if revision_packet
                else []
            )
            handoffs = verification.predecessor_handoffs
            read_lines: list[str] = []
            reads = context.candidate_reads
            if reads is not None:
                if not any(
                    item["file_state_record_id"] == reads.file_state_record_id
                    and item.get("snapshot_id") == reads.snapshot_id
                    and item.get("commit_sha") == reads.commit_sha
                    and item.get("tree_sha") == reads.tree_sha
                    for item in verification.candidate_inspections
                ):
                    raise InvalidExecutionContractError("candidate reads target another snapshot")
                read_lines = [
                    "",
                    "Exact candidate reads:",
                    _required_json_section(reads.model_dump(mode="json"), label="candidate reads"),
                    "Read the listed files in the isolated working directory. Each range "
                    "starts at start_byte and ends before end_byte. The runtime read and "
                    "verified these bytes against the accepted tree. Cite the matching "
                    "file-state evidence alias. Do not modify this checkout.",
                ]
            handoff_lines = (
                [
                    "",
                    _FINAL_AUDIT_HANDOFF_HEADING,
                    _required_json_section(
                        [handoff.model_dump(mode="json") for handoff in handoffs],
                        label="predecessor handoffs",
                    ),
                    "Use the observed snapshot identities and positions to judge the predecessor relationship. Cite the offered evidence aliases in your findings.",
                ]
                if handoffs
                else []
            )
            decision = _bounded_decision_json(
                packet, max_chars=MAX_GRAPH_JSON_SECTION_CHARS, family="verification_decision"
            )
            text = "\n".join(
                [
                    "Verification decision packet:",
                    decision,
                    *read_lines,
                    *revision_lines,
                    *handoff_lines,
                    "",
                    *test_review,
                    "Return exactly one finding for every obligation through submit(outputs={decision: ...}).",
                    "Use only the supplied obligation and evidence aliases; the runtime derives outcome, candidate identity, and report provenance.",
                ]
            )
            if len(text) > MAX_GRAPH_PROMPT_CHARS:
                raise InvalidExecutionContractError("required verifier prompt exceeds its bound")
            return _RenderedPrompt(
                packet=json.loads(decision),
                previous_review=revision_packet,
                has_handoffs=bool(handoffs),
                text=text,
            )
        packet = _verifier_packet(context)
        host_validation_note = (
            [
                "Use the host validation receipt in candidate_evidence for that command and "
                "snapshot. Perform the remaining independent review checks."
            ]
            if "host_validation" in packet["candidate_evidence"]
            else []
        )
        return _render_packet(
            packet,
            "\n".join(
                [
                    f"Verify task region {node.get('task_region_id', context.node_id)}.",
                    f"Candidate: {_candidate_id_for_verifier(context)}",
                    f"Semantic stage: {_bounded_text(packet['semantic_stage'])}",
                    f"Objective: {_verifier_objective_line(node, context, packet)}",
                    "Acceptance obligations: "
                    + _bounded_json(
                        packet["acceptance_obligations"],
                        max_chars=MAX_GRAPH_PROMPT_FIELD_CHARS,
                    ),
                    "Rubric: "
                    + _bounded_json(
                        packet["rubric"],
                        max_chars=MAX_GRAPH_PROMPT_FIELD_CHARS,
                    ),
                    "Perform an independent review using only the exact bound candidate/artifact "
                    "and requirement evidence in the packet.",
                    *host_validation_note,
                    *test_review,
                    "For implementation findings, cite the requirement and the code path, test "
                    "body, or command result you examined. Follow active callers before concluding "
                    "a helper is in use. Search test contents for the asserted behavior. When a "
                    "required validation could not run, identify the missing evidence and its "
                    "prerequisite separately from any demonstrated defect.",
                    "For plan_verification, grade the plan's coverage, feasibility, obligations, "
                    "evidence, and downstream implementation plan. Do not require completed "
                    "implementation or completed downstream tests.",
                    *_verifier_revision_lines(packet),
                    "",
                    "Verifier context packet:",
                    _required_json_section(packet, label="verifier revision")
                    if "previous_findings" in packet
                    else _bounded_json(packet),
                ]
            ),
        )
    if context.node_kind == "summarizer":
        packet = _summarizer_packet(context)
        return _render_packet(
            packet,
            "\n".join(
                [
                    f"Summarize source records for {node.get('task_region_id', context.node_id)}.",
                    "",
                    "Summarizer context packet:",
                    _bounded_json(packet),
                ]
            ),
        )
    if context.node_kind == "planner":
        applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
        if applicability is not None and applicability.family in {
            "discovery_brief",
            "batch_decision",
            "correction_decision",
        }:
            packet = _decision_packet(context)
            return _render_packet(
                packet,
                "\n".join(
                    [
                        "Decision packet:",
                        _bounded_decision_json(
                            packet,
                            max_chars=MAX_GRAPH_JSON_SECTION_CHARS,
                            family=cast(str, applicability.family),
                        ),
                        "",
                        "Return one typed answer through submit(outputs={decision: ...}).",
                        "Use the supplied question, bounded evidence, available choices, and exact generated answer schema.",
                        "The runtime owns graph construction and all bookkeeping consequences.",
                    ]
                ),
            )
        packet = _planner_packet(context)
        if _is_reliable_plan_context(context):
            reliable_lines = [
                "Planner mutation contract:",
                "- This is a reliable-plan semantic decision. Describe only the current operation; the controller constructs the complete authorized horizon.",
                "- Call construct_reliable_plan_region exactly once with operation_key, scope, objective, requirement IDs, dependencies, acceptance, checks, and rubric.",
                "- Use only requirement IDs from bound_requirements and only dependency IDs listed in reliable_plan_options.",
                "- Use only check bindings listed in reliable_plan_options. If no binding is available, provide a concrete command_definition from the current task contract; do not invent a command.",
                "- Use current_graph_position from the packet as base_graph_position and use a stable patch_id for this attempt.",
                "- Wait for accepted construction feedback, then call plain submit. Do not submit raw operations or construct topology, evidence wiring, assignments, checks, or continuations yourself.",
                "",
                "Reliable-plan semantic contract:",
                _bounded_json(packet["reliable_plan_contract"]),
                "Reliable-plan options from current state:",
                _bounded_json(packet["reliable_plan_options"]),
            ]
            return _render_packet(
                packet,
                "\n".join(
                    [
                        "Planner context packet:",
                        _bounded_json(packet),
                        "",
                        *reliable_lines,
                    ]
                ),
            )
        return _render_packet(
            packet,
            "\n".join(
                [
                    "Planner context packet:",
                    _bounded_json(packet),
                    "",
                    "Planner mutation contract:",
                    "- Your job is to propose future graph structure, not edit repository files.",
                    "- For reliable_plan_contract, call construct_reliable_plan_region once with scope, objective, requirement IDs, dependencies, acceptance, checks, and rubric; the controller constructs the entire authorized horizon.",
                    "- Prefer planner-facing graph macros; low-level ops are the internal expansion format.",
                    "- Mutate the graph only through submit_graph_patch or macro-backed patch envelopes.",
                    "- Use current_graph_position from the packet as base_graph_position.",
                    "- Use node_id from the packet as planner identity; dispatch will bind proposer evidence.",
                    "- When using raw fallback ops, choose only from allowed_patch_operations.",
                    "- Use horizon_region_templates only for non-reliable-plan compatibility authoring and gap recovery.",
                    "- Read frontier, evidence, open_planner_proposals, accepted_planner_patches, and patch_rejections before proposing.",
                    "- If dynamic_feature is present, ground generated worker, verifier, gap-analysis, corrective-work, and final invariant regions in those feature inputs.",
                    "- Check nodes must include command_definition or command_binding. For dynamic_feature semantic checks, use command_binding='dynamic_feature_hidden_oracle' only when the packet's available_check_bindings includes it; otherwise provide an explicit batch-scoped command_definition. The reliable-plan final acceptance check is controller-owned and must remain distinct; do not use dynamic_feature_acceptance as a semantic-region binding.",
                    "- For reliable-plan dependencies, use only previously materialized accepted batch IDs. Use [] for the first or only batch; never use the current scope, node IDs, record IDs, or requirement IDs.",
                    "- Every required check, including final invariant checks, must have a failure continuation: bind failed check_result evidence into a gap planner or corrective-work path so a failed check cannot leave the graph quiescent with no schedulable recovery node.",
                    "- For gap planners, follow gap_analysis_contract and prefer corrective_work_region for corrective worker/verifier patches.",
                    "- A write worker cannot evade declared-batch semantics by using corrective_work. Use effectful_batch for implementation correction; use semantic_plan_revision only with exact failed SemanticArtifact and plan-verification record/topology facts from the packet.",
                    "- For gap planners, gap_analysis_obligations are blocking; do not submit a no-op patch while any obligation is present.",
                    "- Gap planners must call submit_graph_patch even when no corrective mutation is safe; use a no-op patch with ops: [] for no-gap decisions.",
                    "- If feedback says the patch is stale, malformed, or rejected, submit a corrected patch.",
                    "- Call plain submit only after submit_graph_patch feedback says the patch was accepted.",
                    "- Do not append graph events directly and do not create source/test/doc edits from this planner node.",
                    "",
                    "Allowed patch operations:",
                    _bounded_json(packet["allowed_patch_operations"]),
                    "Standard horizon region templates:",
                    _bounded_json(packet["horizon_region_templates"]),
                    "Compact patch examples:",
                    _bounded_json(packet["patch_examples"]),
                ]
            ),
        )
    return _worker_like_prompt(context)


def _render_packet(packet: dict[str, Any], text: str) -> _RenderedPrompt:
    if "previous_findings" in packet and len(text) > MAX_GRAPH_PROMPT_CHARS:
        raise InvalidExecutionContractError("required verifier revision exceeds the prompt limit")
    return _RenderedPrompt(text=_bounded_prompt(text), packet=packet)


def _prompt_summary_for_node(context: GraphDispatchContext) -> dict[str, Any]:
    return prepare_runner_prompt(context)[1]


def prepare_runner_prompt(context: GraphDispatchContext) -> tuple[str, dict[str, Any]]:
    """Bind the receipt to the adapter input, including role instructions."""
    rendered = _render_prompt(context)
    packet = rendered.packet
    packet_type = _packet_type_for_context(context)
    runner_prompt = rendered.text
    if context.agent_system_prompt:
        runner_prompt = f"{context.agent_system_prompt}\n\n---\n\n{runner_prompt}"
    if context.node_kind == "check" and not context.node_payload.get("program_operation"):
        packet = _check_summary_packet(context)
    summary: dict[str, Any] = {
        "node_id": context.node_id,
        "node_kind": context.node_kind,
        "node_role": context.node_role,
        "packet_type": packet_type,
        "packet_keys": sorted(packet),
        "prompt_sections": _prompt_sections_for_context(context, packet_type, rendered),
        "available_tools": _available_tools_for_context(context) or [],
        "lease": {
            "lease_id": context.lease_id,
            "generation": context.lease_generation,
            "execution_id": context.execution_id,
            "base_snapshot_id": context.base_snapshot_id,
        },
        "input_ports": _prompt_summary_input_ports(context),
        "bound_records": _prompt_summary_bound_records(context, rendered),
    }
    if context.node_kind not in {"check", "join", "final_gate"}:
        summary["runner_prompt_sha256"] = hashlib.sha256(runner_prompt.encode()).hexdigest()
    if context.candidate_reads is not None:
        summary["candidate_reads"] = context.candidate_reads.model_dump(mode="json")
    if rendered.previous_review is not None:
        evidence = packet["bound_evidence"]
        summary["decision_evidence"] = {
            "candidate_record_ids": evidence["candidate_record_ids"],
            "canonical_record_ids": [item["record_id"] for item in evidence["canonical_evidence"]],
            "mandatory_check_record_ids": [
                item["record_id"] for item in evidence["mandatory_check_receipts"]
            ],
            "omitted_optional_sections": packet.get("omitted_optional_sections", []),
        }
    revision = rendered.previous_review or packet
    if context.node_payload.get("program_operation"):
        summary["contract_digest"] = packet["contract_digest"]
        summary["sources"] = packet["sources"]
        return runner_prompt, summary
    if context.node_kind == "worker":
        revision = packet["work_contract"].get("revision", {})
    if "previous_findings" in revision or "findings" in revision:
        findings = revision.get("previous_findings", revision.get("findings", []))
        summary["revision_feedback"] = {
            "previous_candidate_id": revision.get("revision", revision)["previous_candidate_id"],
            "record_ids": [item["record_id"] for item in findings],
            "judgment_record_ids": [
                item["judgment_record_id"] for item in findings if "judgment_record_id" in item
            ],
            "omitted_findings": revision.get(
                "omitted_previous_findings", revision.get("omitted_findings", 0)
            ),
            "omitted_grades": sum(item.get("omitted_grades", 0) for item in findings),
        }
    task_region_id = context.node_payload.get("task_region_id")
    if isinstance(task_region_id, str):
        summary["task_region_id"] = task_region_id
    command_definition = context.node_payload.get("command_definition")
    if isinstance(command_definition, dict):
        summary["command_definition"] = dict(cast(dict[str, Any], command_definition))
    if "required_report_schema" in packet:
        summary["required_report_schema"] = packet["required_report_schema"]
    if "required_summary_schema" in packet:
        summary["required_summary_schema"] = packet["required_summary_schema"]
    if "gap_analysis_contract" in packet:
        summary["gap_analysis_contract"] = packet["gap_analysis_contract"]
    return runner_prompt, summary


def _check_summary_packet(context: GraphDispatchContext) -> dict[str, Any]:
    return {
        "node_id": context.node_id,
        "task_region_id": context.node_payload.get("task_region_id", context.node_id),
        "command_definition": resolve_check_command_definition(
            context.node_payload,
            [],
            projection=context.graph_projection,
        ),
        "bound_records": _planner_evidence(
            context,
            context.graph_projection,
        )["bound_records"],
    }


def _packet_type_for_context(context: GraphDispatchContext) -> str:
    if context.node_payload.get("program_operation"):
        return "program_input"
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    if applicability is not None and applicability.family in {
        "discovery_brief",
        "batch_decision",
        "correction_decision",
        "verification_decision",
    }:
        return "decision_packet"
    if context.node_kind == "planner" and context.node_role == "gap_planner":
        return "gap_planner"
    return context.node_kind


def _prompt_sections_for_context(
    context: GraphDispatchContext, packet_type: str, rendered: _RenderedPrompt
) -> list[str]:
    if packet_type == "program_input":
        return list(rendered.packet)
    if context.node_role == "escalation_planner":
        return ["escalation_packet", "recovery_plan", *rendered.packet]
    if context.node_kind == "verifier":
        if packet_type != "decision_packet":
            return ["rubric", "verifier_context_packet"]
        sections = [
            "verification_decision_packet",
            "bound_evidence",
            "answer_schema",
            "typed_submit",
        ]
        if rendered.previous_review:
            sections.append("previous_findings")
        if rendered.has_handoffs:
            sections.append("accepted_predecessor_handoffs")
        if context.candidate_reads is not None:
            sections.append("candidate_reads")
        return sections
    if context.node_kind == "summarizer":
        return ["summarizer_context_packet"]
    if context.node_kind == "planner":
        applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
        if applicability is not None and applicability.family in {
            "discovery_brief",
            "batch_decision",
            "correction_decision",
        }:
            return [
                "decision_question",
                "bound_evidence",
                "available_choices",
                "answer_schema",
                "typed_submit",
            ]
        if _is_reliable_plan_context(context):
            return [
                "planner_context_packet",
                "reliable_plan_contract",
                "reliable_plan_options",
                "plain_submit_completion",
            ]
        sections = [
            "planner_context_packet",
            "planner_mutation_contract",
            "allowed_patch_operations",
            "horizon_region_templates",
            "patch_examples",
        ]
        if context.node_role == "gap_planner":
            sections.append("gap_analysis_contract")
        return sections
    if context.node_kind == "check":
        return ["check_command", "bound_evidence"]
    if context.node_kind == "worker":
        return ["worker_instruction", "work_contract", "bound_evidence", "worker_authority"]
    return ["worker_instruction", "worker_authority"]


def _prompt_summary_input_ports(context: GraphDispatchContext) -> dict[str, list[str]]:
    bindings = input_bindings_view(context.graph_projection).get(context.node_id, {})
    input_ports: dict[str, list[str]] = {}
    for port, binding in sorted(bindings.items()):
        input_ports[port] = list(binding.record_ids)
    return input_ports


def _prompt_summary_bound_records(
    context: GraphDispatchContext, rendered: _RenderedPrompt
) -> dict[str, list[dict[str, Any]]]:
    if context.node_role == "escalation_planner" and "prior_reviews" in rendered.packet:
        return {
            "prior_reviews": [
                {"record_id": review["record_id"], "prompt_disposition": "included"}
                for review in rendered.packet["prior_reviews"]
            ]
        }
    if context.node_payload.get("program_operation"):
        return {
            f"input_{name}": [{"record_id": source["record_id"], "prompt_disposition": "included"}]
            for name, source in rendered.packet["sources"].items()
        }
    # A decision packet compresses repeated facts by reference. Comparing it
    # with uncompressed records mislabels these as truncated, even when the
    # entire section was delivered. Read the bounded section itself.
    if rendered.previous_review is not None:
        bound = rendered.packet["bound_evidence"].get("bound_records")
        if bound is None or bound.get("truncated") is True:
            return {
                port: [
                    {
                        "record_id": identity,
                        "prompt_disposition": "omitted" if bound is None else "truncated",
                        "reason": "bound_records section exceeded the decision packet limit",
                    }
                    for identity in identities
                ]
                for port, identities in _prompt_summary_input_ports(context).items()
            }
        return {
            port: [_compact_prompt_bound_record(item, rendered_prompt=None) for item in items]
            for port, items in bound.items()
        }
    records = rendered.packet.get("bound_records")
    if records is None:
        records = _planner_evidence(context, context.graph_projection)["bound_records"]
    return {
        port: [_compact_prompt_bound_record(item, rendered_prompt=rendered.text) for item in items]
        for port, items in records.items()
    }


def _has_fact_reference(value: object) -> bool:
    if isinstance(value, dict):
        fields = cast(dict[str, Any], value)
        if set(fields) == {"literal_json"}:
            return False
        return set(fields) == {"fact_ref"} or any(_has_fact_reference(v) for v in fields.values())
    return isinstance(value, list) and any(_has_fact_reference(v) for v in cast(list[Any], value))


def _compact_prompt_bound_record(
    record: dict[str, Any], *, rendered_prompt: str | None
) -> dict[str, Any]:
    compact = {
        key: record[key]
        for key in ("record_id", "record_kind", "hydration_policy", "status")
        if key in record
    }
    payload = record.get("record_payload")
    if isinstance(payload, dict):
        typed_payload = cast(dict[str, Any], payload)
        for key in ("record_type", "schema", "producer_node_id", "port"):
            value = typed_payload.get(key)
            if isinstance(value, str):
                compact[key] = value
    reference = record.get("record_reference")
    if isinstance(reference, dict):
        compact["record_reference"] = dict(cast(dict[str, Any], reference))
    summary = record.get("record_summary")
    if isinstance(summary, dict):
        compact["record_summary"] = dict(cast(dict[str, Any], summary))
    if record.get("status") == "missing":
        compact["prompt_disposition"] = "missing"
    elif record.get("omitted_from_prompt") is True:
        compact["omitted_from_prompt"] = True
        compact["prompt_disposition"] = "omitted"
    elif rendered_prompt is None and _has_fact_reference(record):
        compact["prompt_disposition"] = "referenced"
    else:
        full_record = json.dumps(record, sort_keys=True)
        if rendered_prompt is None or _json_fragment_is_visible(full_record, rendered_prompt):
            if "record_summary" in record:
                compact["prompt_disposition"] = "summarized"
            elif "record_reference" in record:
                compact["prompt_disposition"] = "referenced"
            elif "record_payload" in record:
                compact["prompt_disposition"] = "hydrated"
            else:
                compact["prompt_disposition"] = "missing"
        elif _record_prefix_is_visible(record, full_record, rendered_prompt):
            compact["prompt_disposition"] = "truncated"
        else:
            compact["omitted_from_prompt"] = True
            compact["prompt_disposition"] = "omitted"
    return compact


def _json_fragment_is_visible(fragment: str, prompt: str) -> bool:
    return fragment in prompt or _escaped_json_fragment(fragment) in prompt


def _record_prefix_is_visible(record: dict[str, Any], encoded_record: str, prompt: str) -> bool:
    record_id = record.get("record_id")
    if not isinstance(record_id, str):
        return False
    record_id_field = f'"record_id": {json.dumps(record_id)}'
    field_end = encoded_record.find(record_id_field)
    if field_end < 0:
        return False
    prefix = encoded_record[: field_end + len(record_id_field)]
    return _json_fragment_is_visible(prefix, prompt)


def _escaped_json_fragment(fragment: str) -> str:
    return json.dumps(fragment)[1:-1]


def _worker_like_prompt(context: GraphDispatchContext) -> _RenderedPrompt:
    packet: dict[str, Any] = {
        "node_id": context.node_id,
        "task_region_id": context.node_payload.get("task_region_id", context.node_id),
    }
    node = context.node_payload
    title = str(node.get("title") or node.get("objective") or context.node_id)
    task_context = node.get("task_context")
    required_lines = [_bounded_text(title)]
    optional_lines: list[str] = []

    if context.node_kind == "worker":
        applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
        if applicability is not None and applicability.family == "implementation_plan":
            required_lines.append(_PLAN_TEST_GUIDANCE)
        elif (
            node.get("access_mode") != "read_only"
            and node.get("effect_contract") != "read_only_semantic"
            and not node.get("semantic_schema_id")
        ):
            required_lines.append("When testing code changes in scope\n" + _BEHAVIOR_TEST_GUIDANCE)
        if applicability is not None and applicability.family == "work_result":
            protected = resolve_decision_context(
                context.graph_projection, context.node_id
            ).protected_question_context()
            required_lines.append(
                "worker_result_contract: finish by submitting outputs.decision with "
                "status=ready and a substantive summary, or status=blocked with a concrete "
                "blocker. Blocker evidence must use only the offered evidence aliases; "
                "use an empty evidence list when none apply. "
                "The runtime owns candidate, file-state, checks, commits, and completion."
            )
            required_lines.append(
                "worker_result_evidence: "
                + _required_json_section(
                    {"evidence_aliases": protected["evidence_aliases"]},
                    label="worker result evidence aliases",
                )
            )
        feedback = task_revision_feedback_view(context.graph_projection, context.node_id)
        if feedback is not None:
            required_lines.append(
                f"revision: attempt {feedback.revision} of {feedback.revision_budget}. The "
                "previous attempt's work is in the worktree; continue from it and address "
                "the findings in work_contract.revision."
            )
        if task_unit_worker_candidate_view(context.graph_projection, context.node_id) is not None:
            required_lines.append(
                "Carry the work through implementation and the checks assigned to you, then call "
                "submit before ending. When a missing input or capability blocks your work, "
                "request clarification if available and state the specific blocker. The pause "
                "retains your worktree."
            )
        if context.host_validation_command is not None:
            required_lines.append(
                "Task World runs this host validation command at submission against the exact "
                "candidate snapshot.\n"
                + json.dumps(_bounded_text(context.host_validation_command))
                + "\nComplete your implementation and builder-owned checks, then call submit "
                "while the server-owned check is pending. Record that check as pending until "
                "the server returns its result. Correct candidate failures before resubmitting. "
                "If Task World reports that validation is blocked, stop for operator review. "
                "Request clarification for blockers outside this handoff."
            )
        checkpoint = task_builder_checkpoint_view(context.graph_projection, context.node_id)
        if checkpoint is not None:
            previous_outcome = (
                "ended without submitting" if checkpoint.reason == "clean_exit" else "paused"
            )
            required_lines.append(
                f"Builder continuation in review revision {checkpoint.revision}: the previous "
                f"builder {previous_outcome}. Its work is in this worktree. Read the "
                "checkpoint report in work_contract.builder_checkpoint and pick up the next "
                "unfinished action in the worktree."
            )
        packet["work_contract"] = _worker_contract_packet(context, feedback)
        required_lines.append(
            "work_contract: "
            + _required_json_section(packet["work_contract"], label="worker contract")
        )
        packet["bound_records"] = _planner_evidence(context, context.graph_projection)[
            "bound_records"
        ]
        optional_lines.append("bound_evidence: " + _bounded_json(packet["bound_records"]))

    authority_packet = _worker_authority_packet(context)
    packet["worker_authority"] = authority_packet
    if authority_packet:
        required_lines.append(
            "worker_authority: "
            + _required_json_section(authority_packet, label="worker authority")
        )

    if context.clarification_decisions:
        required_lines.append(
            "human_clarification_decisions: "
            + _required_json_section(
                list(context.clarification_decisions), label="human clarification decisions"
            )
        )

    dynamic_feature = _dynamic_feature_from_context(context)
    if dynamic_feature is not None:
        required_lines.extend(_dynamic_feature_prompt_lines(node, dynamic_feature))

    required_prompt = "\n".join(required_lines)
    if len(required_prompt) > MAX_GRAPH_PROMPT_CHARS:
        raise InvalidExecutionContractError(
            f"required worker prompt needs {len(required_prompt)} characters; "
            f"prompt limit is {MAX_GRAPH_PROMPT_CHARS}"
        )
    if isinstance(task_context, str) and task_context:
        optional_lines.insert(
            0,
            _bounded_text(
                _render_task_text(task_context, context),
                max_chars=_task_text_limit(context),
            ),
        )

    prompt = required_prompt
    for optional_line in optional_lines:
        remaining = MAX_GRAPH_PROMPT_CHARS - len(prompt) - 1
        if remaining < 160:
            break
        prefix = "bound_evidence: "
        if optional_line.startswith(prefix):
            optional_line = prefix + _bounded_json(
                json.loads(optional_line[len(prefix) :]),
                max_chars=remaining - len(prefix),
            )
        else:
            optional_line = _bounded_text(optional_line, max_chars=remaining)
        prompt += "\n" + optional_line
    return _RenderedPrompt(text=prompt, packet=packet)


def _worker_contract_packet(
    context: GraphDispatchContext, feedback: TaskRevisionFeedback | None
) -> dict[str, Any]:
    """Render the node's typed work contract as a bounded packet.

    Mandatory-by-validator fields (``objective``/``access_mode``/``acceptance``)
    are always present so a compiler-seeded worker that predates the contract
    reads as an explicit ``null`` rather than a silent omission.
    """
    node = context.node_payload
    objective = node.get("objective")
    access_mode = node.get("access_mode")
    acceptance = node.get("acceptance")
    packet: dict[str, Any] = {
        "objective": (
            _bounded_text(objective) if isinstance(objective, str) and objective.strip() else None
        ),
        "access_mode": access_mode if isinstance(access_mode, str) else None,
        "acceptance": (
            [item for item in cast(list[Any], acceptance) if isinstance(item, str)]
            if isinstance(acceptance, list)
            else None
        ),
    }
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    if applicability is not None:
        packet["execution_protocol"] = _execution_protocol()
        resolved_work = resolve_decision_context(context.graph_projection, context.node_id)
        packet["feature_specification"] = frozen_feature_specification(
            context.graph_projection, resolved_work.routine_snapshot_record_id
        )
    if applicability is not None and applicability.family == "implementation_plan":
        resolved = resolve_decision_context(context.graph_projection, context.node_id)
        protected = resolved.protected_question_context()
        for key in (
            "discovery_objective",
            "discovery_obligations",
            "planning_stage_policy",
            "requirements",
            "plan_contract",
        ):
            packet[key] = protected[key]
        packet["check_policy"] = _decision_check_policy(context, protected["check_policy"])
        packet["feature_specification"] = frozen_feature_specification(
            context.graph_projection, resolved.routine_snapshot_record_id
        )
    scope = node.get("scope")
    if isinstance(scope, str) and scope.strip():
        packet["scope"] = _bounded_text(scope)
    implementation_notes = node.get("implementation_notes")
    if isinstance(implementation_notes, str) and implementation_notes.strip():
        packet["implementation_notes"] = _bounded_text(implementation_notes)
    for key in ("bound_requirement_ids", "invariants", "prohibited_actions"):
        value = node.get(key)
        if isinstance(value, list) and value:
            packet[key] = [item for item in cast(list[Any], value) if isinstance(item, str)]
    if context.requirements:
        packet["bound_requirements"] = list(context.requirements)
    raw_outputs = node.get("outputs")
    if isinstance(raw_outputs, list):
        packet["outputs"] = [
            dict(cast(dict[str, Any], output))
            for output in cast(list[Any], raw_outputs)
            if isinstance(output, dict)
        ]
    schema_id = node.get("semantic_schema_id")
    schema_version = node.get("semantic_schema_version")
    if (
        isinstance(schema_id, str)
        and isinstance(schema_version, int)
        and not isinstance(schema_version, bool)
    ):
        packet["semantic_schema_id"] = schema_id
        packet["semantic_schema_version"] = schema_version
        declaration = semantic_schema_declarations_view(context.graph_projection).get(
            (schema_id, schema_version)
        )
        if declaration is not None:
            packet["semantic_role"] = declaration.value.semantic_role
            packet["content_json_schema"] = (
                decision_submission_schema_for_node(context.graph_projection, context.node_id)
                if applicability is not None and applicability.family == "implementation_plan"
                else thaw_json(declaration.value.json_schema)
            )
    if applicability is not None and applicability.family == "implementation_plan":
        packet["requirements"] = decision_plan_requirement_catalogue_for_node(
            context.graph_projection, context.node_id
        )
        packet["requirement_selection_policy"] = _plan_requirement_selection_policy()
    if feedback is not None:
        packet["revision"] = _worker_revision_packet(feedback)
    checkpoint = task_builder_checkpoint_view(context.graph_projection, context.node_id)
    if checkpoint is not None:
        packet["builder_checkpoint"] = {
            "reason": checkpoint.reason,
            "report": (
                checkpoint.report[-MAX_REVISION_TEXT_CHARS:]
                if checkpoint.reason == "clean_exit"
                else _bounded_text(checkpoint.report, max_chars=MAX_REVISION_TEXT_CHARS)
            ),
            "changed_path_count": checkpoint.changed_path_count,
            "changed_paths": list(checkpoint.changed_paths),
        }
    prior_failure = _latest_same_node_failure(context, feedback)
    if prior_failure is not None:
        packet["prior_attempt_failure"] = prior_failure
    return packet


def _worker_revision_packet(feedback: TaskRevisionFeedback) -> dict[str, Any]:
    """Tell a reopened worker what was judged, and that its work is still there."""
    findings, omitted = _revision_packet_findings(feedback, for_worker=True)
    packet: dict[str, Any] = {
        "number": feedback.revision,
        "of": feedback.revision_budget,
        "reason": feedback.reason,
        "previous_candidate_id": feedback.base_candidate_id,
        "instructions": [
            *(
                [
                    "The previous attempt ended without submitting. Its unfinished work "
                    "is in the worktree: finish it, then submit."
                ]
                if feedback.reason == "incomplete_submission"
                else []
            ),
            "The previous attempt's work is already in the worktree. Continue from it; "
            "do not start over and do not revert it.",
            "Address every finding below that traces to the task specification or its "
            "requirements.",
            "The task specification and its requirements are the authority, not these "
            "findings. If a finding asks for something the task never required, do not "
            "build it; the verifier re-checks every finding against the specification.",
        ],
        "findings": findings,
    }
    if feedback.guidance:
        packet["guidance"] = [
            _bounded_text(item, max_chars=MAX_REVISION_TEXT_CHARS) for item in feedback.guidance
        ]
        packet["instructions"].append(
            "Follow the guidance below; it was given with these extra attempts."
        )
    if omitted:
        packet["omitted_findings"] = omitted
    return packet


def _revision_packet_findings(
    feedback: TaskRevisionFeedback, *, for_worker: bool, include_checks: bool = False
) -> tuple[list[dict[str, Any]], int]:
    findings = [_revision_report_finding(item) for item in feedback.verifier_assessments]
    # Report-only failures are just as necessary as typed judgments. Never
    # advertise an omitted failure as delivered to either recipient.
    if len(json.dumps(findings, sort_keys=True)) > MAX_REVISION_PACKET_CHARS:
        raise InvalidExecutionContractError(
            f"revision findings for {feedback.base_candidate_id} exceed "
            f"the {MAX_REVISION_PACKET_CHARS} character limit"
        )
    for candidate in feedback.incomplete_candidates if for_worker else ():
        findings.append(
            {
                "source": "incomplete_submission",
                "record_id": candidate.record_id,
                "final_message": _bounded_text(
                    candidate.value.summary, max_chars=MAX_REVISION_TEXT_CHARS
                ),
                "changed_path_count": len(feedback.incomplete_changed_paths),
                "changed_paths": list(
                    feedback.incomplete_changed_paths[:MAX_REVISION_CHANGED_PATHS]
                ),
            }
        )
    if not for_worker and not include_checks:
        return _bounded_revision_findings(findings)
    assessed_ids = {
        receipt.record_id
        for assessment in feedback.verifier_assessments
        for receipt in assessment.failed_checks
    }
    for check in feedback.check_results:
        if not for_worker and check.record_id in assessed_ids:
            continue
        value = check.value
        findings.append(
            {
                "source": "check",
                "record_id": check.record_id,
                "check_id": value.command_id,
                "command": _bounded_text(value.command_text, max_chars=MAX_REVISION_TEXT_CHARS),
                "status": value.status,
                "classification": value.classification,
                "exit_code": value.exit_code,
                "stdout_tail": _bounded_text(value.stdout_tail, max_chars=MAX_REVISION_TEXT_CHARS),
                "stderr_tail": _bounded_text(value.stderr_tail, max_chars=MAX_REVISION_TEXT_CHARS),
            }
        )
    if include_checks and len(json.dumps(findings, sort_keys=True)) > MAX_REVISION_PACKET_CHARS:
        raise InvalidExecutionContractError(
            f"required check history for {feedback.base_candidate_id} exceeds the revision limit"
        )
    return _bounded_revision_findings(findings)


def _revision_report_finding(assessment: RevisionAssessment) -> dict[str, Any]:
    """Render graph-selected failures, keeping report-only history separate."""
    report = assessment.report
    finding: dict[str, Any] = {"source": "verifier", "record_id": report.record_id}
    judgment_id = report.value.judgment_artifact_record_id
    if judgment_id is None:
        finding["failing_grades"] = [
            {
                "requirement_id": grade.requirement_id,
                "grade": grade.grade,
                "reason": grade.reason or "",
            }
            for grade in assessment.report_only_failures
        ]
        if report.value.reason:
            finding["reason"] = report.value.reason
        return finding

    finding["judgment_record_id"] = judgment_id
    finding["failing_grades"] = [
        {
            "source_record_or_node_identity": obligation.source_record_or_node_identity,
            "source_field": obligation.source_field,
            "index": obligation.index,
            "text": obligation.text,
            "minimum_grade": obligation.minimum_grade,
            "grade": grade.grade,
            "reason": grade.reason,
        }
        for obligation, grade in assessment.failed_grades
    ]
    if assessment.failed_checks:
        finding["failed_checks"] = [
            {
                "record_id": receipt.record_id,
                "check_id": receipt.command_id,
                "command": receipt.command_text,
                "status": receipt.status,
                "candidate_record_id": receipt.candidate_record_id,
                "execution_snapshot_id": receipt.execution_snapshot_id,
            }
            for receipt in assessment.failed_checks
        ]
    return finding


def _bounded_revision_findings(
    findings: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Keep findings in order within the packet budget.

    A finding that does not fit keeps as many of its failing grades as fit and
    counts the rest, so one long verifier report cannot crowd out its own
    findings. Only a finding that cannot fit at all is omitted.
    """
    kept: list[dict[str, Any]] = []
    omitted = 0
    for finding in findings:
        fitted = _fit_revision_finding(finding, kept)
        if fitted is None:
            omitted += 1
        else:
            kept.append(fitted)
    return kept, omitted


def _fit_revision_finding(
    finding: dict[str, Any], kept: list[dict[str, Any]]
) -> dict[str, Any] | None:
    def fits(candidate: dict[str, Any]) -> bool:
        encoded = json.dumps([*kept, candidate], sort_keys=True)
        return len(encoded) <= MAX_REVISION_PACKET_CHARS

    if fits(finding):
        return finding
    grades = finding.get("failing_grades")
    if not isinstance(grades, list) or not grades:
        return None
    all_grades = cast(list[Any], grades)
    for count in range(len(all_grades) - 1, -1, -1):
        trimmed = {
            **finding,
            "failing_grades": all_grades[:count],
            "omitted_grades": len(all_grades) - count,
        }
        if fits(trimmed):
            return trimmed
    return None


def _latest_same_node_failure(
    context: GraphDispatchContext,
    feedback: TaskRevisionFeedback | None = None,
) -> dict[str, Any] | None:
    """Expose bounded canonical redispatch feedback when graph history carries it.

    For a reopened unit worker only this revision's failures count: the
    previous revision ended in a submission, and its evaluations arrive through
    the revision packet instead.
    """
    attempts = [
        attempt
        for attempt in execution_attempts_view(context.graph_projection).values()
        if attempt.node_id == context.node_id
        and attempt.recovery_error_detail is not None
        and (feedback is None or attempt.execution_id in feedback.current_revision_execution_ids)
    ]
    if attempts:
        latest = max(
            attempts,
            key=lambda attempt: (attempt.lease_generation, attempt.execution_id),
        )
        return {
            "event_type": "runner_recovery_requested",
            "detail": _bounded_text(latest.recovery_error_detail or "previous attempt failed"),
        }
    for event in reversed(context.graph_events):
        if event.event_type not in {
            "agent_died",
            "runner_recovery_requested",
            "runtime_retry_scheduled",
            "callback_rejected_conflict",
            "callback_rejected_stale",
        }:
            continue
        if event.payload.get("node_id") != context.node_id:
            continue
        if feedback is not None and event.position <= feedback.opened_position:
            return None
        detail = event.payload.get("detail") or event.payload.get("reason")
        return {
            "event_type": event.event_type,
            "detail": _bounded_text(detail or "previous attempt failed"),
        }
    return None


def _worker_authority_packet(context: GraphDispatchContext) -> dict[str, Any]:
    node = context.node_payload
    authority = node.get("authority")
    authority_payload = cast(dict[str, Any], authority) if isinstance(authority, dict) else {}
    allowed_actions = authority_payload.get("allowed_actions")
    resource_claims = authority_payload.get("resource_claims")
    available_tools = _available_tools_for_context(context)

    packet: dict[str, Any] = {
        "node_id": context.node_id,
        "lease_id": context.lease_id,
        "lease_generation": context.lease_generation,
        "worktree_path": context.worktree_path,
    }
    if isinstance(allowed_actions, list):
        packet["allowed_actions"] = [
            action for action in cast(list[Any], allowed_actions) if isinstance(action, str)
        ]
    if isinstance(resource_claims, list):
        packet["resource_claims"] = [
            claim for claim in cast(list[Any], resource_claims) if isinstance(claim, dict)
        ]
    if available_tools is not None:
        packet["available_tools"] = list(available_tools)
    return packet


def _available_tools_for_context(context: GraphDispatchContext) -> list[str] | None:
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    if applicability is not None and applicability.family in {
        "discovery_brief",
        "implementation_plan",
        "batch_decision",
        "correction_decision",
    }:
        explicit_tools = context.node_payload.get("available_tools")
        if not isinstance(explicit_tools, list):
            return []
        graph_tools = DEFAULT_NODE_CONTRACTS.allowed_tools_for(context.node_kind, context.node_role)
        return [
            tool
            for tool in cast(list[Any], explicit_tools)
            if isinstance(tool, str) and tool not in graph_tools
        ]
    explicit_tools = context.node_payload.get("available_tools")
    if isinstance(explicit_tools, list):
        return [tool for tool in cast(list[Any], explicit_tools) if isinstance(tool, str)]
    contract_tools = sorted(
        DEFAULT_NODE_CONTRACTS.allowed_tools_for(context.node_kind, context.node_role)
    )
    return contract_tools or None


def _dynamic_feature_from_context(context: GraphDispatchContext) -> dict[str, Any] | None:
    node_feature = context.node_payload.get("dynamic_feature")
    if isinstance(node_feature, dict):
        return cast(dict[str, Any], node_feature)

    dynamic_feature = routine_snapshot_dynamic_feature_view(context.graph_projection)
    if dynamic_feature is not None:
        return dynamic_feature
    for event in reversed(context.graph_events):
        if event.event_type != "node_created":
            continue
        snapshot = event.payload.get("snapshot")
        if isinstance(snapshot, dict):
            value = cast(dict[str, Any], snapshot).get("dynamic_feature")
            if isinstance(value, dict):
                return cast(dict[str, Any], value)
        value = event.payload.get("dynamic_feature")
        if isinstance(value, dict):
            return cast(dict[str, Any], value)
    return None


def _dynamic_feature_prompt_lines(
    node: dict[str, Any],
    dynamic_feature: dict[str, Any],
) -> list[str]:
    lines: list[str] = []
    read_only_semantic = node.get("effect_contract") == "read_only_semantic" or (
        node.get("effect_contract") is None
        and node.get("access_mode") == "read_only"
        and node.get("semantic_stage") == "discovery"
    )
    staged_reliable_plan_work = node.get("semantic_stage") in {
        "effectful_batch",
        "corrective_work",
    }
    defers_dynamic_acceptance = read_only_semantic or staged_reliable_plan_work
    for source_key, prompt_key in (
        ("feature_spec_path", "dynamic_feature_spec_path"),
        ("feature_spec_content", "dynamic_feature_spec_content"),
        (
            "acceptance_command",
            (
                "downstream_acceptance_command"
                if defers_dynamic_acceptance
                else "dynamic_acceptance_command"
            ),
        ),
    ):
        value = dynamic_feature.get(source_key)
        if isinstance(value, str) and value:
            lines.append(f"{prompt_key}: {_bounded_text(value)}")

    if node.get("kind") != "worker":
        return lines

    if read_only_semantic:
        lines.append(
            "dynamic_worker_instruction: Analyze the repository and submit only the typed "
            "semantic artifact. Do not modify repository files and do not execute "
            "downstream_acceptance_command; effectful workers and checks own that evidence."
        )
        return lines

    semantic_plan_revision = (
        node.get("semantic_stage") == "corrective_work"
        and isinstance(node.get("semantic_schema_id"), str)
        and isinstance(node.get("semantic_schema_version"), int)
        and isinstance(node.get("recovery_of_record_id"), str)
    )
    if semantic_plan_revision:
        lines.append(
            "dynamic_worker_instruction: Revise the exact bound failed semantic plan and "
            "submit outputs.semantic_artifact using the declared semantic schema. Do not "
            "modify repository files or execute downstream_acceptance_command; this node "
            "repairs the plan artifact for independent re-verification."
        )
        return lines

    if staged_reliable_plan_work:
        lines.append(
            "dynamic_worker_instruction: Work only within the node's declared batch or "
            "correction scope and its bound evidence. Do not execute or broaden scope to "
            "satisfy downstream_acceptance_command; explicit check nodes and the final "
            "audit own that evidence."
        )
        return lines

    role = node.get("role")
    if role == "fixer" or "corrective" in str(node.get("node_id", "")):
        lines.append(
            "dynamic_worker_instruction: Correct the artifact described by "
            "dynamic_feature_spec_content so the final invariant oracle can pass. "
            "Do not work on unrelated repository slices."
        )
    else:
        lines.append(
            "dynamic_worker_instruction: Create or update only the artifact described by "
            "dynamic_feature_spec_content, then use dynamic_acceptance_command when possible. "
            "Do not work on unrelated repository slices."
        )
    return lines


def _planner_packet(context: GraphDispatchContext) -> dict[str, Any]:
    projection = context.graph_projection
    node = context.node_payload
    current_position = context.graph_position
    generation_index = planner_generations_view(projection).get(context.node_id)

    frontier = _planner_frontier(projection, context)
    evidence = _planner_evidence(context, projection)
    proposals = _planner_proposals(context, projection)

    packet = {
        "run_id": context.run_id,
        "node_id": context.node_id,
        "node_kind": context.node_kind,
        "role": node.get("role"),
        "active_intent": {
            "title": node.get("title", context.node_id),
            "context": node.get("task_context", ""),
            "task_region_id": node_task_regions_view(projection).get(context.node_id),
        },
        "current_graph_position": current_position,
        "planner_generation": {
            "index": generation_index,
            "budget": planner_generation_budget(projection),
        },
        "bound_requirements": list(context.requirements),
        "frontier": frontier,
        "evidence": evidence,
        "freshness": planner_freshness_packet_view(projection),
        "open_planner_proposals": proposals["open_proposals"],
        "accepted_planner_patches": proposals["accepted_patches"],
        "patch_rejections": proposals["patch_rejections"],
    }
    if context.clarification_decisions:
        packet["human_clarification_decisions"] = list(context.clarification_decisions)
    dynamic_feature = node.get("dynamic_feature")
    if isinstance(dynamic_feature, dict):
        visible_dynamic_feature = _planner_visible_dynamic_feature(
            cast(dict[str, Any], dynamic_feature)
        )
        if _is_reliable_plan_context(context):
            # Whole-feature acceptance is controller-owned finalization.  It
            # must not be presented as a semantic check choice to the planner.
            visible_dynamic_feature.pop("available_check_bindings", None)
            visible_dynamic_feature.pop("hidden_oracle_binding", None)
        packet["dynamic_feature"] = visible_dynamic_feature
    reliable_plan_contract = _planner_reliable_plan_contract(context)
    if reliable_plan_contract is not None:
        packet["reliable_plan_contract"] = reliable_plan_contract
    if _is_reliable_plan_context(context):
        packet["reliable_plan_options"] = _planner_reliable_plan_options(context)
    else:
        packet["allowed_patch_operations"] = _planner_allowed_ops_packet()
        packet["horizon_region_templates"] = horizon_region_templates()
    if context.node_role == "gap_planner":
        packet["gap_analysis_contract"] = {
            "inspect": [
                "bound_requirements",
                "accepted_evidence",
                "verifier_check_results",
                "outstanding_failures",
                "stale_or_missing_support_evidence",
                "active_intent",
            ],
            "decisions": [
                "no_gap_no_op_patch",
                "corrective_work_patch",
                "validation_strengthening_placeholder",
                "human_or_policy_escalation_placeholder",
            ],
            "required_patch_before_submit": (
                "submit corrective_work_patch or no_gap_no_op_patch before plain submit"
            ),
            "no_gap_no_op_patch": {
                "ops": [],
                "meaning": (
                    "bound evidence shows no corrective work is needed; accepted no-op "
                    "emits a no_gap classified_gap record on submit"
                ),
            },
            "corrective_region": "corrective_work_region",
            "corrective_categories": {
                "implementation": "create_effectful_batch with failed batch evidence",
                "semantic_plan_revision": (
                    "create_revision_attempt with exact failed implementation-plan artifact, "
                    "failed plan-verification report, schema, requirements, and consumer edges"
                ),
            },
            "repository_edits": "forbidden",
        }
        packet["gap_analysis_obligations"] = _gap_analysis_obligations(
            context,
            projection,
        )
    if not _is_reliable_plan_context(context):
        packet["patch_examples"] = _planner_patch_examples(packet, context)
    return packet


def _is_reliable_plan_context(context: GraphDispatchContext) -> bool:
    """Return whether this is a root/successor reliable-plan planner.

    Gap planners can carry the same skeleton provenance, but their corrective
    contract intentionally remains the compatibility planner contract.
    """
    return (
        context.node_kind == "planner"
        and context.node_payload.get("role") != "gap_planner"
        and isinstance(context.node_payload.get("reliable_plan_skeleton_id"), str)
    )


def _planner_reliable_plan_options(context: GraphDispatchContext) -> dict[str, Any]:
    """Expose only currently usable semantic choices to a reliable planner."""
    node = context.node_payload
    raw_dynamic_feature = _dynamic_feature_from_context(context)
    dynamic_feature = (
        _planner_visible_dynamic_feature(raw_dynamic_feature)
        if raw_dynamic_feature is not None
        else None
    )
    available_bindings = (
        list(cast(list[Any], dynamic_feature.get("available_check_bindings", [])))
        if dynamic_feature is not None
        else []
    )
    # ``dynamic_feature_acceptance`` is controller-owned finalization and is
    # intentionally unavailable to semantic construction.  Only the binding
    # accepted by ReliablePlanCheckDecision can be offered here.
    available_bindings = [
        item
        for item in available_bindings
        if isinstance(item, str) and item == "dynamic_feature_hidden_oracle"
    ]
    declared = _reliable_plan_declared_batch_ids(context)
    materialized = sorted(accepted_declared_batch_ids(context.graph_projection))
    current_scope = node.get("declared_batch_id")
    if isinstance(current_scope, str) and current_scope:
        scopes = [current_scope]
    elif declared:
        scopes = [batch_id for batch_id in declared if batch_id not in materialized]
    else:
        scopes = []
    return {
        "scope_mode": (
            "author_new_initial_scope"
            if node.get("semantic_stage") != "successor_planning"
            else "current_declared_batch"
            if isinstance(current_scope, str) and current_scope
            else "select_declared_batch"
        ),
        "scope_options": scopes,
        "dependency_options": materialized,
        "available_check_bindings": available_bindings,
        "explicit_command_definition": "available; supply a concrete command from the task contract",
    }


def _planner_visible_dynamic_feature(dynamic_feature: dict[str, Any]) -> dict[str, Any]:
    visible = {
        key: value for key, value in dynamic_feature.items() if key != "hidden_oracle_command"
    }
    hidden_available = _nonempty_text(dynamic_feature.get("hidden_oracle_command"))
    acceptance_available = _nonempty_text(dynamic_feature.get("acceptance_command"))
    if hidden_available:
        visible["hidden_oracle_binding"] = "dynamic_feature_hidden_oracle"
        visible["available_check_bindings"] = [
            "dynamic_feature_hidden_oracle",
            *(["dynamic_feature_acceptance"] if acceptance_available else []),
        ]
    else:
        visible["hidden_oracle_binding"] = "unavailable"
        visible["available_check_bindings"] = (
            ["dynamic_feature_acceptance"] if acceptance_available else []
        )
    return visible


def _nonempty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _planner_frontier(
    projection: GraphProjection,
    context: GraphDispatchContext,
) -> dict[str, list[dict[str, Any]] | list[str]]:
    ready_nodes = sorted(ready_nodes_view(projection))
    deferred_reasons = last_deferred_reasons_view(projection)

    blocked_nodes: list[dict[str, Any]] = []
    for node_id in sorted(node_states_view(projection)):
        node_state = node_states_view(projection).get(node_id, "")
        if node_state == "ready":
            continue
        reason = deferred_reasons.get(node_id)
        if reason is None and node_id != context.node_id:
            continue
        if node_state in {"running", "leased", "completed", "failed", "cancelled", "retired"}:
            continue
        blocked_nodes.append(
            {
                "node_id": node_id,
                "state": node_state,
                "reason": reason,
            }
        )

    return {
        "ready_nodes": ready_nodes,
        "blocked_or_deferred_nodes": sorted(
            blocked_nodes,
            key=lambda item: (
                str(item.get("reason", "")),
                str(item.get("node_id", "")),
            ),
        ),
    }


def _gap_analysis_obligations(
    context: GraphDispatchContext,
    projection: GraphProjection,
) -> list[dict[str, Any]]:
    obligations: list[dict[str, Any]] = []
    terminal_states = {"completed", "failed", "cancelled", "retired"}

    for edge_id, edge in sorted(edges_view(projection).items()):
        if not edge.required:
            continue
        if edge.from_node_id != context.node_id:
            continue
        if edge.from_port != "classified_gap" and edge.to_port != "classified_gap":
            continue
        to_node_id = edge.to_node_id
        to_port = edge.to_port
        if node_states_view(projection).get(to_node_id) in terminal_states:
            continue
        if to_port in input_bindings_for_node_view(projection, to_node_id):
            continue
        obligations.append(
            {
                "kind": "classified_gap_successor_waiting",
                "edge_id": edge_id,
                "to_node_id": to_node_id,
                "to_port": to_port,
                "reason": (
                    "required classified_gap successor is waiting; submit a no_gap no-op "
                    "patch or create corrective work so the successor can receive a "
                    "durable gap classification"
                ),
            }
        )

    deferred_reasons = last_deferred_reasons_view(projection)
    for node_id, reason in sorted(deferred_reasons.items()):
        if reason != "missing_required_input:verification_evidence":
            continue
        if node_states_view(projection).get(node_id) in terminal_states:
            continue
        if node_kinds_view(projection).get(node_id) != "check":
            continue
        obligations.append(
            {
                "kind": "final_invariant_waiting_for_verification_evidence",
                "node_id": node_id,
                "reason": (
                    "final invariant is still pending verification_evidence; a weak verifier "
                    "pass is not sufficient if corrective/final invariant work remains"
                ),
            }
        )

    return obligations


def _planner_evidence(
    context: GraphDispatchContext,
    projection: GraphProjection,
    _events: list[EventEnvelope] | None = None,
) -> dict[str, Any]:
    bindings = input_bindings_for_node_view(projection, context.node_id)
    output_records = record_payloads_view(projection)

    bound_records: dict[str, list[dict[str, Any]]] = {}
    for port in sorted(bindings):
        binding = bindings[port]
        raw_record_ids = binding.record_ids
        hydration_policy = _hydration_policy_for_binding(binding, projection)
        records: list[dict[str, Any]] = []
        for raw_record_id in cast(list[object], raw_record_ids):
            if not isinstance(raw_record_id, str):
                continue

            if raw_record_id in file_state_records_view(projection):
                records.append(
                    _hydrated_bound_record(
                        record_id=raw_record_id,
                        record_kind="file_state",
                        record_payload=_compact_file_state_record(
                            file_state_records_view(projection)[raw_record_id]
                        ),
                        hydration_policy=hydration_policy,
                    )
                )
                continue

            output_payload = output_records.get(raw_record_id)
            if output_payload is not None:
                prompt_payload = _tail_only_prompt_record_payload(output_payload)
                if context.node_kind == "verifier":
                    prompt_payload = _verifier_visible_record_payload(prompt_payload)
                records.append(
                    _hydrated_bound_record(
                        record_id=raw_record_id,
                        record_kind=str(output_payload.get("record_kind", "output")),
                        record_payload=prompt_payload,
                        hydration_policy=hydration_policy,
                    )
                )
                continue

            records.append(
                {
                    "record_id": raw_record_id,
                    "record_kind": None,
                    "status": "missing",
                }
            )

        bound_records[port] = sorted(records, key=lambda record: str(record["record_id"]))

    return {
        "bound_records": bound_records,
        "outstanding_failures": _planner_outstanding_failures(context, projection),
        "session_carryover_record_id": _planner_session_carryover_record(context, projection),
    }


def _tail_only_prompt_record_payload(record_payload: dict[str, Any]) -> dict[str, Any]:
    """Keep normal prompt assembly independent from artifact hydration."""
    if record_payload.get("record_type") != "check_result":
        return record_payload
    value = record_payload.get("value")
    if not isinstance(value, dict):
        return record_payload
    bounded_value = dict(cast(dict[str, Any], value))
    bounded_value.pop("stdout_ref", None)
    bounded_value.pop("stderr_ref", None)
    bounded_record = dict(record_payload)
    bounded_record["value"] = bounded_value
    return bounded_record


def _verifier_visible_record_payload(record_payload: dict[str, Any]) -> dict[str, Any]:
    """Keep candidate identity and artifacts without the builder's own verdict."""
    if record_payload.get("record_type") != "candidate":
        return record_payload
    visible = dict(record_payload)
    visible.pop("summary", None)
    value = visible.get("value")
    if isinstance(value, dict):
        visible_value = dict(cast(dict[str, Any], value))
        visible_value.pop("summary", None)
        visible["value"] = visible_value
    return visible


def _hydration_policy_for_binding(
    binding: InputBindingProjection,
    projection: GraphProjection,
) -> str:
    edge_id = binding.edge_id
    if not isinstance(edge_id, str):
        return "structured_json"
    edge = edge_by_id(projection, edge_id)
    if edge is None:
        return "structured_json"
    policy = edge.prompt_hydration_policy
    if isinstance(policy, str) and policy in {
        "inline_summary",
        "structured_json",
        "artifact_reference",
        "tool_only",
    }:
        return policy
    return "structured_json"


def _hydrated_bound_record(
    *,
    record_id: str,
    record_kind: str,
    record_payload: dict[str, Any],
    hydration_policy: str,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "record_id": record_id,
        "record_kind": record_kind,
        "hydration_policy": hydration_policy,
        "status": "accepted",
    }
    if hydration_policy == "tool_only":
        record["omitted_from_prompt"] = True
        return record
    if hydration_policy == "artifact_reference":
        record["record_reference"] = _artifact_reference_payload(record_payload)
        return record
    if hydration_policy == "inline_summary":
        record["record_summary"] = _inline_record_summary(record_payload)
        return record
    record["record_payload"] = record_payload
    return record


def _artifact_reference_payload(record_payload: dict[str, Any]) -> dict[str, Any]:
    value = record_payload.get("value")
    typed_value = cast(dict[str, Any], value) if isinstance(value, dict) else {}
    reference: dict[str, Any] = {
        "record_id": record_payload.get("record_id"),
        "record_type": record_payload.get("record_type"),
        "schema": record_payload.get("schema"),
        "producer_node_id": record_payload.get("producer_node_id"),
        "producer_port": record_payload.get("producer_port") or record_payload.get("port"),
    }
    for key in ("artifact_id", "artifact_type", "uri", "summary"):
        value_field = typed_value.get(key)
        if isinstance(value_field, str) and value_field:
            reference[key] = value_field
    return {key: value for key, value in reference.items() if value is not None}


def _inline_record_summary(record_payload: dict[str, Any]) -> dict[str, Any]:
    value = record_payload.get("value")
    typed_value = cast(dict[str, Any], value) if isinstance(value, dict) else {}
    summary = typed_value.get("summary") or typed_value.get("text") or record_payload.get("summary")
    inline: dict[str, Any] = {
        "record_id": record_payload.get("record_id"),
        "record_type": record_payload.get("record_type"),
        "schema": record_payload.get("schema"),
    }
    if isinstance(summary, str) and summary:
        inline["summary"] = _bounded_text(summary, max_chars=MAX_GRAPH_PROMPT_FIELD_CHARS)
    for key in ("status", "classification", "outcome", "candidate_id"):
        value_field = record_payload.get(key) or typed_value.get(key)
        if isinstance(value_field, str) and value_field:
            inline[key] = value_field
    return {key: value for key, value in inline.items() if value is not None}


def _compact_file_state_record(record: dict[str, Any] | FileStateRecord) -> dict[str, Any]:
    record_payload = (
        record.model_dump(mode="json") if isinstance(record, FileStateRecord) else record
    )
    canonical_paths = _path_entries(record_payload.get("paths"))
    tracked = (
        canonical_paths
        and [entry for entry in canonical_paths if entry.get("source") == "tracked"]
        or _path_entries(record_payload.get("tracked"))
    )
    untracked = (
        canonical_paths
        and [entry for entry in canonical_paths if entry.get("source") == "untracked"]
        or _path_entries(record_payload.get("untracked"))
    )
    ignored = (
        canonical_paths
        and [entry for entry in canonical_paths if entry.get("source") == "ignored"]
        or _path_entries(record_payload.get("ignored"))
    )
    rejected_paths = (
        [entry for entry in canonical_paths if entry.get("rejected") is True]
        if canonical_paths
        else record_payload.get("rejected_paths")
    )
    rejected_path_count = (
        len(cast(list[object], rejected_paths)) if isinstance(rejected_paths, list) else 0
    )

    compact: dict[str, Any] = {
        "record_id": record_payload.get("record_id"),
        "position": record_payload.get("position"),
        "graph_position": record_payload.get("graph_position"),
        "snapshot_id": record_payload.get("snapshot_id"),
        "base_snapshot_id": record_payload.get("base_snapshot_id"),
        "producer_node_id": record_payload.get("producer_node_id"),
        "port": record_payload.get("port"),
        "schema": record_payload.get("schema"),
        "verdict": record_payload.get("verdict"),
        "counts": {
            "tracked": len(tracked),
            "untracked": len(untracked),
            "ignored": len(ignored),
            "rejected_paths": rejected_path_count,
        },
        "tracked_paths": _compact_path_entries(tracked),
        "untracked_paths": _compact_path_entries(untracked),
        "tracked_paths_omitted": max(0, len(tracked) - 10),
        "untracked_paths_omitted": max(0, len(untracked) - 10),
        "path_inventory_scope": "accepted non-cache file-state delta, with explicit display omissions",
    }
    if isinstance(rejected_paths, list) and rejected_paths:
        compact["rejected_paths"] = [str(path) for path in cast(list[object], rejected_paths)[:10]]
    git = record_payload.get("git")
    if isinstance(git, dict):
        git_data = cast(dict[str, Any], git)
        compact["git"] = {
            "commit_sha": git_data.get("commit_sha"),
            "tree_sha": git_data.get("tree_sha"),
            "ref": git_data.get("ref"),
            "no_commit_reason": git_data.get("no_commit_reason"),
        }
        summary = git_data.get("diff_summary")
        if isinstance(summary, dict):
            typed_summary = cast(dict[str, Any], summary)
            if "candidate_inspection" in typed_summary:
                compact["inspection_evidence"] = {
                    "source": "required candidate_inspections",
                    "sha256": typed_summary.get("candidate_inspection_sha256"),
                }
    return compact


def _path_entries(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in cast(list[object], value):
        if isinstance(item, dict):
            entries.append(dict(cast(dict[str, Any], item)))
    return entries


def _compact_path_entries(entries: list[dict[str, Any]], limit: int = 10) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    for entry in entries[:limit]:
        compacted.append(
            {
                "path": entry.get("path"),
                "classification": entry.get("classification"),
                "source": entry.get("source"),
                "rejected": entry.get("rejected"),
            }
        )
    return compacted


def _planner_outstanding_failures(
    context: GraphDispatchContext,
    projection: GraphProjection,
) -> list[dict[str, Any]]:
    task_region_id = node_task_regions_view(projection).get(context.node_id)
    failures: list[dict[str, Any]] = []

    for region_id, failure in environment_failures_view(projection).items():
        if task_region_id is not None and task_region_id != region_id:
            continue
        entry = failure.model_dump(mode="json")
        entry["task_region_id"] = region_id
        failures.append(entry)
    failures.sort(key=lambda item: str(item.get("task_region_id")))
    return failures


def _planner_session_carryover_record(
    context: GraphDispatchContext,
    projection: GraphProjection,
) -> str | None:
    session_id = planner_sessions_view(projection).get(context.node_id)
    if not isinstance(session_id, str):
        return None
    carryover = planner_session_carryovers_view(projection).get(session_id)
    if carryover is None:
        return None
    return str(carryover)


def _planner_proposals(
    context: GraphDispatchContext,
    projection: GraphProjection,
) -> dict[str, list[dict[str, Any]]]:
    return planner_patch_facts_view(projection, context.node_id)


def _planner_allowed_ops_packet() -> dict[str, list[str]]:
    return {"allowed_ops": sorted(PLANNER_OPS)}


def _planner_patch_examples(
    packet: dict[str, Any],
    context: GraphDispatchContext,
) -> list[dict[str, Any]]:
    base_position = int(packet.get("current_graph_position", 0))
    examples: list[dict[str, Any]] = []
    invariant_command = (
        {"command_binding": "dynamic_feature_hidden_oracle"}
        if _hidden_oracle_binding_available(packet)
        else {"command_definition": {"cmd": "uv run pytest tests/batch -q"}}
    )

    if {"create_node", "create_edge"}.issubset(PLANNER_OPS):
        region_id = (
            "corrective_work_region" if context.node_role == "gap_planner" else "region-example"
        )
        examples.append(
            {
                "purpose": (
                    "create_corrective_work_region"
                    if context.node_role == "gap_planner"
                    else "create_worker_verifier_region"
                ),
                "patch_id": "example-worker-verifier-region",
                "base_graph_position": base_position,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "worker-example",
                            "kind": "worker",
                            "role": "builder",
                            "state": "planned",
                            "task_region_id": region_id,
                            "attempt_number": 1,
                            "candidate_id": "candidate-example",
                            "objective": "Implement a candidate that satisfies the bound requirements.",
                            "access_mode": "write",
                            "effect_contract": "effectful_write",
                            "acceptance": ["candidate satisfies the bound requirements"],
                        },
                    },
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "verifier-example",
                            "kind": "verifier",
                            "role": "verifier",
                            "state": "planned",
                            "task_region_id": region_id,
                            "rubric": ["candidate satisfies the bound requirements"],
                        },
                    },
                    {
                        "op": "create_edge",
                        "edge_id": "example-worker-to-verifier",
                        "from_node_id": "worker-example",
                        "from_port": "candidate",
                        "to_node_id": "verifier-example",
                        "to_port": "candidate_under_test",
                        "required": True,
                        "accepted_record_selector": {
                            "record_type": "candidate",
                            "schema": "ImplementationCandidate",
                        },
                    },
                ],
            }
        )

    if context.node_role == "gap_planner":
        examples.append(
            {
                "purpose": "semantic_plan_revision",
                "instruction": (
                    "Replace every example identity with exact accepted evidence IDs; "
                    "this shape is valid only for a failed typed implementation-plan artifact."
                ),
                "patch_id": "example-semantic-plan-revision",
                "base_graph_position": base_position,
                "ops": [
                    {
                        "op": "create_revision_attempt",
                        "task_region_id": "plan-revision-region",
                        "failed_candidate_id": "accepted-semantic-plan-record-id",
                        "worker_node": {
                            "node_id": "worker-semantic-plan-revision",
                            "kind": "worker",
                            "role": "fixer",
                            "state": "planned",
                            "task_region_id": "plan-revision-region",
                            "candidate_id": "revised-semantic-plan",
                            "failed_candidate_id": "accepted-semantic-plan-record-id",
                            "recovery_of_record_id": "accepted-semantic-plan-record-id",
                            "semantic_stage": "corrective_work",
                            "semantic_schema_id": "declared-implementation-plan-schema",
                            "semantic_schema_version": 1,
                            "bound_requirement_ids": ["exact-bound-requirement-id"],
                            "objective": "Revise the exact failed semantic plan artifact.",
                            "access_mode": "write",
                            "effect_contract": "effectful_write",
                            "acceptance": ["The failed plan-verification grade is corrected."],
                            "outputs": [
                                {
                                    "port": "candidate",
                                    "direction": "output",
                                    "schema": "ImplementationCandidate",
                                    "required": True,
                                },
                                {
                                    "port": "semantic_artifact",
                                    "direction": "output",
                                    "schema": "SemanticArtifact",
                                    "required": True,
                                },
                            ],
                        },
                        "verifier_node": {
                            "node_id": "verifier-semantic-plan-revision",
                            "kind": "verifier",
                            "role": "verifier",
                            "state": "planned",
                            "task_region_id": "plan-revision-region",
                            "failed_candidate_id": "accepted-semantic-plan-record-id",
                        },
                    },
                    {
                        "op": "create_edge",
                        "edge_id": "failed-plan-report-to-revision",
                        "from_node_id": "exact-plan-verifier-node-id",
                        "from_port": "verification_report",
                        "to_node_id": "worker-semantic-plan-revision",
                        "to_port": "verification_report",
                        "required": True,
                        "accepted_record_selector": {
                            "record_id": "exact-failed-plan-report-id",
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                            "outcome": "failed",
                        },
                    },
                    {
                        "op": "create_edge",
                        "edge_id": "revised-plan-candidate-to-verifier",
                        "from_node_id": "worker-semantic-plan-revision",
                        "from_port": "candidate",
                        "to_node_id": "verifier-semantic-plan-revision",
                        "to_port": "candidate_under_test",
                        "required": True,
                        "accepted_record_selector": {
                            "record_type": "candidate",
                            "schema": "ImplementationCandidate",
                        },
                    },
                    {
                        "op": "create_edge",
                        "edge_id": "revised-plan-artifact-to-verifier",
                        "from_node_id": "worker-semantic-plan-revision",
                        "from_port": "semantic_artifact",
                        "to_node_id": "verifier-semantic-plan-revision",
                        "to_port": "semantic_artifact",
                        "required": True,
                        "accepted_record_selector": {
                            "record_type": "semantic_artifact",
                            "schema": "SemanticArtifact",
                            "semantic_schema_id": "declared-implementation-plan-schema",
                            "semantic_schema_version": 1,
                        },
                    },
                ],
            }
        )
        examples.append(
            {
                "purpose": "no_gap_no_op_patch",
                "patch_id": "example-gap-no-op",
                "base_graph_position": base_position,
                "ops": [],
            }
        )
        return sorted(examples, key=lambda example: str(example.get("patch_id", "")))

    final_reliable_plan_horizon = (
        context.node_payload.get("semantic_stage") == "successor_planning"
        and context.node_payload.get("reliable_plan_remaining_horizons") == 1
    )
    if "create_node" in PLANNER_OPS:
        if final_reliable_plan_horizon:
            examples.append(_reliable_plan_semantic_region_example(packet, context))
        else:
            examples.append(
                {
                    "purpose": "create_successor_planner",
                    "patch_id": "example-successor-planner",
                    "base_graph_position": base_position,
                    "ops": [
                        {
                            "op": "create_node",
                            "node": {
                                "node_id": "planner-successor-example",
                                "kind": "planner",
                                "role": "planner",
                                "state": "planned",
                                "task_region_id": "region-example",
                            },
                        },
                    ],
                }
            )
        examples.append(
            {
                "purpose": "create_gap_planner",
                "patch_id": "example-gap-planner",
                "base_graph_position": base_position,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "planner-gap-example",
                            "kind": "planner",
                            "role": "gap_planner",
                            "state": "planned",
                            "task_region_id": "region-example",
                        },
                    },
                    {
                        "op": "create_edge",
                        "edge_id": "example-verifier-to-gap",
                        "from_node_id": "verifier-example",
                        "from_port": "verification_report",
                        "to_node_id": "planner-gap-example",
                        "to_port": "verification_evidence",
                        "required": True,
                        "accepted_record_selector": {
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                            "outcome": "failed",
                        },
                    },
                ],
            }
        )
        examples.append(
            {
                "purpose": "create_invariant_check",
                "patch_id": "example-invariant-check",
                "base_graph_position": base_position,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "invariant-check-example",
                            "kind": "check",
                            "role": "invariant_gate",
                            "state": "planned",
                            "task_region_id": "region-example",
                            **invariant_command,
                        },
                    },
                    {
                        "op": "create_edge",
                        "edge_id": "example-verifier-to-invariant",
                        "from_node_id": "verifier-example",
                        "from_port": "verification_report",
                        "to_node_id": "invariant-check-example",
                        "to_port": "verification_evidence",
                        "required": True,
                        "accepted_record_selector": {
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                            "outcome": "passed",
                        },
                    },
                ],
            }
        )
        examples.append(
            {
                "purpose": "no_safe_mutation_termination",
                "patch_id": "example-no-safe-mutation",
                "base_graph_position": base_position,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "planner-no-safe-mutation-record",
                            "kind": "planner",
                            "role": "planner",
                            "state": "planned",
                            "task_region_id": "region-example",
                            "decision": "no safe graph mutation available from current evidence",
                        },
                    }
                ],
            }
        )

    if "set_resource_claims" in PLANNER_OPS:
        examples.append(
            {
                "purpose": "set_resource_claims",
                "patch_id": "example-set-resource-claims",
                "base_graph_position": base_position,
                "ops": [
                    {
                        "op": "set_resource_claims",
                        "node_id": "worker-example",
                        "resource_claims": [
                            {"mode": "read", "scope": "repo"},
                            {
                                "mode": "write",
                                "scope": "repo",
                                "paths": ["src/example_pkg", "tests/unit"],
                            },
                        ],
                    }
                ],
            }
        )

    if "set_allowed_actions" in PLANNER_OPS:
        examples.append(
            {
                "purpose": "set_allowed_actions",
                "patch_id": "example-set-allowed-actions",
                "base_graph_position": base_position,
                "ops": [
                    {
                        "op": "set_allowed_actions",
                        "node_id": "worker-example",
                        "allowed_actions": ["submit", "view"],
                    }
                ],
            }
        )

    return sorted(examples, key=lambda example: str(example.get("patch_id", "")))


def _planner_reliable_plan_contract(
    context: GraphDispatchContext,
) -> dict[str, Any] | None:
    node = context.node_payload
    if not isinstance(node.get("reliable_plan_skeleton_id"), str):
        return None
    remaining = node.get("reliable_plan_remaining_horizons")
    declared_batch_ids = _reliable_plan_declared_batch_ids(context)
    contract: dict[str, Any] = {
        "semantic_stage": node.get("semantic_stage"),
        "planning_horizon": node.get("planning_horizon"),
        "remaining_horizons_including_current": remaining,
        "declared_batch_ids": declared_batch_ids,
        "current_declared_batch_id": node.get("declared_batch_id"),
    }
    if node.get("semantic_stage") != "successor_planning":
        contract["required_sequence"] = [
            "call construct_reliable_plan_region once with the complete semantic planning decision",
            "the controller atomically creates discovery, plan verification, and the first successor",
            "call plain submit only after the construction acknowledgement is accepted",
        ]
        return contract
    if remaining == 1:
        contract["required_sequence"] = [
            "call construct_reliable_plan_region once for the current accepted batch scope",
            "the controller atomically creates the batch, dynamic acceptance, independent audit, and final gate",
            "the controller rejects a partial batch-only or finalization-only patch",
            "call plain submit only after that complete patch is accepted",
        ]
        contract["controller_outcomes"] = [
            "the controller creates exactly one final acceptance check distinct from any semantic check",
            "the controller binds that acceptance check to a passed verification report from every declared batch verifier",
            "the controller creates the final audit and gate with their complete typed evidence bindings",
        ]
    elif isinstance(remaining, int) and not isinstance(remaining, bool) and remaining > 1:
        contract["required_sequence"] = [
            "call construct_reliable_plan_region once for the current accepted batch scope",
            "the controller atomically creates the batch and its passed-report successor planner",
            "the controller rejects a partial batch-only or successor-only patch",
            "call plain submit only after that complete patch is accepted",
        ]
    return contract


def _reliable_plan_semantic_region_example(
    packet: dict[str, Any],
    context: GraphDispatchContext,
) -> dict[str, Any]:
    declared_batch_ids = _reliable_plan_declared_batch_ids(context)
    materialized = accepted_declared_batch_ids(context.graph_projection)
    current_scope = context.node_payload.get("declared_batch_id")
    scope = (
        current_scope
        if isinstance(current_scope, str)
        else next(
            (batch_id for batch_id in declared_batch_ids if batch_id not in materialized), None
        )
    )
    check = (
        {
            "name": "bounded project check",
            "command_binding": "dynamic_feature_hidden_oracle",
        }
        if _hidden_oracle_binding_available(packet)
        else {
            "name": "bounded project check",
            "command_definition": {"cmd": "uv run pytest tests/batch -q"},
        }
    )
    return {
        "purpose": "construct_reliable_plan_region",
        "patch_id": "stable-logical-operation-key",
        "base_graph_position": int(packet.get("current_graph_position", 0)),
        "operation_key": "stable-logical-operation-key",
        "scope": scope or "exact-accepted-batch-id",
        "objective": "Implement the selected accepted-plan batch.",
        "requirement_ids": ["exact-bound-requirement-id"],
        "dependencies": [],
        "acceptance": ["the batch obligations and required checks pass"],
        "checks": [check],
        "rubric": ["the exact batch and bound requirements are satisfied"],
    }


def _hidden_oracle_binding_available(packet: dict[str, Any]) -> bool:
    dynamic_feature = packet.get("dynamic_feature")
    if not isinstance(dynamic_feature, dict):
        return False
    typed_feature = cast(dict[str, Any], dynamic_feature)
    available = typed_feature.get("available_check_bindings")
    return isinstance(available, list) and "dynamic_feature_hidden_oracle" in cast(
        list[Any], available
    )


def _reliable_plan_declared_batch_ids(context: GraphDispatchContext) -> list[str]:
    accepted_ids = sorted(accepted_declared_batch_ids(context.graph_projection))
    if accepted_ids:
        return accepted_ids
    return _unique_record_ids(
        [
            item
            for item in cast(list[Any], context.node_payload.get("declared_batch_ids", []))
            if isinstance(item, str)
        ]
    )


def _node_role(node_kind: str, node_payload: dict[str, Any]) -> str:
    role = node_payload.get("role")
    if isinstance(role, str) and role:
        return role
    if node_kind == "planner":
        return "planner"
    return ""


def _can_submit_graph_patch(context: GraphDispatchContext) -> bool:
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    if applicability is not None and applicability.family in {
        "discovery_brief",
        "implementation_plan",
        "batch_decision",
        "correction_decision",
    }:
        return False
    return "submit_graph_patch" in DEFAULT_NODE_CONTRACTS.allowed_tools_for(
        context.node_kind, context.node_role
    )


def _requires_graph_patch_before_submit(context: GraphDispatchContext) -> bool:
    return _can_submit_graph_patch(context)


def _graph_patch_feedback_accepted(feedback: str) -> bool:
    return " accepted" in feedback and " rejected" not in feedback


def _candidate_id_for_verifier(context: GraphDispatchContext) -> str:
    bound_candidate_ids = _bound_record_ids_for_ports(
        context,
        ("candidate_under_test", "candidate", "semantic_artifact"),
    )
    if bound_candidate_ids:
        return bound_candidate_ids[0]
    if context.node_payload.get("semantic_stage") == "final_audit":
        cited_candidate_ids = _evaluated_record_citations(context).get("candidate_record_ids", [])
        if cited_candidate_ids:
            return cited_candidate_ids[0]
    audit_inputs = _bound_record_ids_for_ports(
        context,
        tuple(
            port
            for port in sorted(
                input_bindings_view(context.graph_projection).get(context.node_id, {})
            )
            if port.startswith("verification_report_")
        ),
    )
    if audit_inputs:
        return audit_inputs[0]
    return str(context.node_payload.get("candidate_id") or f"candidate-{context.node_id}")


def _candidate_id_for_check(context: GraphDispatchContext) -> str:
    candidate_ids = _evaluated_record_citations(context).get("candidate_record_ids", [])
    if candidate_ids:
        return candidate_ids[0]
    return str(context.node_payload.get("candidate_id") or f"candidate-{context.node_id}")


def _patch_payload_has_ops(patch_payload: dict[str, Any]) -> bool:
    raw_patch = patch_payload.get("patch")
    payload = cast(dict[str, Any], raw_patch) if isinstance(raw_patch, dict) else patch_payload
    ops = payload.get("ops")
    if isinstance(ops, list) and bool(cast(list[object], ops)):
        return True
    macro_invocations = payload.get("macro_invocations")
    return isinstance(macro_invocations, list) and bool(cast(list[object], macro_invocations))


def _patch_payload_creates_successor_planner(patch_payload: dict[str, Any]) -> bool:
    raw_patch = patch_payload.get("patch")
    payload = cast(dict[str, Any], raw_patch) if isinstance(raw_patch, dict) else patch_payload
    macro_invocations = payload.get("macro_invocations")
    if isinstance(macro_invocations, list) and any(
        isinstance(invocation, dict)
        and cast(dict[str, Any], invocation).get("macro") == "create_successor_planner"
        for invocation in cast(list[Any], macro_invocations)
    ):
        return True
    ops = payload.get("ops")
    return isinstance(ops, list) and any(
        isinstance(op, dict)
        and cast(dict[str, Any], op).get("op") == "create_node"
        and isinstance(cast(dict[str, Any], op).get("node"), dict)
        and cast(dict[str, Any], cast(dict[str, Any], op)["node"]).get("kind") == "planner"
        and cast(dict[str, Any], cast(dict[str, Any], op)["node"]).get("role") == "planner"
        for op in cast(list[Any], ops)
    )


def _patch_payload_creates_finalization(patch_payload: dict[str, Any]) -> bool:
    raw_patch = patch_payload.get("patch")
    payload = cast(dict[str, Any], raw_patch) if isinstance(raw_patch, dict) else patch_payload
    ops = payload.get("ops")
    if not isinstance(ops, list):
        return False
    nodes = [
        cast(dict[str, Any], op)["node"]
        for op in cast(list[Any], ops)
        if isinstance(op, dict)
        and cast(dict[str, Any], op).get("op") == "create_node"
        and isinstance(cast(dict[str, Any], op).get("node"), dict)
    ]
    return (
        any(
            node.get("kind") == "worker" and node.get("semantic_stage") == "effectful_batch"
            for node in nodes
        )
        and any(
            node.get("kind") == "check"
            and node.get("semantic_stage") == "final_acceptance"
            and node.get("command_binding") == "dynamic_feature_acceptance"
            for node in nodes
        )
        and any(node.get("kind") == "final_gate" for node in nodes)
        and any(
            node.get("kind") == "verifier" and node.get("semantic_stage") == "final_audit"
            for node in nodes
        )
    )


def _evaluated_record_citations(context: GraphDispatchContext) -> dict[str, list[str]]:
    # Match callback validation: legacy audits keep the complete historical
    # candidate closure; only decision-v1 uses final-acceptance authority.
    consumer = (
        "final_audit"
        if context.node_payload.get("semantic_stage") == "final_audit"
        and (
            applicability := resolve_decision_applicability(
                context.graph_projection, context.node_id
            )
        )
        is not None
        and applicability.family == "verification_decision"
        else "check"
        if context.node_kind == "check"
        else "verifier"
    )
    return evidence_closure_for_node(
        context.graph_projection,
        context.node_id,
        consumer=consumer,
    ).citations()


def _hydrated_cited_records(
    projection: GraphProjection,
    record_ids: list[str],
) -> list[dict[str, Any]]:
    output_records = record_payloads_view(projection)
    file_states = file_state_records_view(projection)
    hydrated: list[dict[str, Any]] = []
    for record_id in _unique_record_ids(record_ids):
        file_state = file_states.get(record_id)
        if file_state is not None:
            hydrated.append(
                _hydrated_bound_record(
                    record_id=record_id,
                    record_kind="file_state",
                    record_payload=_compact_file_state_record(file_state),
                    hydration_policy="structured_json",
                )
            )
            continue
        record = output_records.get(record_id)
        if record is None:
            continue
        hydrated.append(
            _hydrated_bound_record(
                record_id=record_id,
                record_kind=str(record.get("record_kind", "output")),
                record_payload=_verifier_visible_record_payload(
                    _tail_only_prompt_record_payload(record)
                ),
                hydration_policy="structured_json",
            )
        )
    return hydrated


def _indirect_cited_record_ids(
    context: GraphDispatchContext,
    citations: dict[str, list[str]],
) -> list[str]:
    direct_record_ids = {
        record_id
        for binding in input_bindings_view(context.graph_projection)
        .get(context.node_id, {})
        .values()
        for record_id in binding.record_ids
    }
    return [
        record_id
        for record_id in citations.get("evaluated_record_ids", [])
        if record_id not in direct_record_ids
    ]


def _bound_record_ids_for_ports(
    context: GraphDispatchContext,
    ports: tuple[str, ...],
) -> list[str]:
    bindings = input_bindings_view(context.graph_projection).get(context.node_id, {})
    output: list[str] = []
    for port in ports:
        binding = bindings.get(port)
        if binding is None:
            continue
        output.extend(binding.record_ids)
    return _unique_record_ids(output)


def _unique_record_ids(record_ids: list[str]) -> list[str]:
    output: list[str] = []
    for record_id in record_ids:
        if record_id not in output:
            output.append(record_id)
    return output


def _add_evaluated_record_citations(
    record: dict[str, Any],
    citations: dict[str, list[str]],
    *,
    evidence: bool = False,
    value: bool = False,
    verification_reports_at_top_level: bool = True,
) -> dict[str, Any]:
    if not citations:
        return record
    output = dict(record)
    for key, record_ids in citations.items():
        if key == "verification_report_record_ids" and not verification_reports_at_top_level:
            continue
        output.setdefault(key, list(record_ids))
    candidate_ids = citations.get("candidate_record_ids")
    if candidate_ids is not None and len(candidate_ids) == 1:
        output.setdefault("candidate_record_id", candidate_ids[0])
    _merge_record_citations(output, "provenance", citations)
    if evidence:
        _merge_record_citations(output, "evidence", citations)
    if value:
        _merge_record_citations(output, "value", citations)
    return output


def _merge_record_citations(
    record: dict[str, Any],
    field: str,
    citations: dict[str, list[str]],
) -> None:
    if not citations:
        return
    existing = record.get(field)
    if existing is None:
        record[field] = {key: list(value) for key, value in citations.items()}
        return
    if not isinstance(existing, dict):
        return
    merged = dict(cast(dict[str, Any], existing))
    for key, value in citations.items():
        merged.setdefault(key, list(value))
    record[field] = merged


def _output_records_for_submit(
    context: GraphDispatchContext,
    grades: list[tuple[str, str, str | None]],
) -> list[dict[str, Any]]:
    node = context.node_payload
    if node.get("program_operation"):
        return []
    candidate_id = str(node.get("candidate_id") or f"candidate-{context.node_id}")
    task_region_id = str(node.get("task_region_id") or context.node_id)
    attempt_number = int(node.get("attempt_number", 0))
    if context.node_kind == "worker":
        # A unit worker delivers the candidate its current revision names; the
        # compiled payload only ever holds revision 1's id.
        unit_candidate = task_unit_worker_candidate_view(context.graph_projection, context.node_id)
        if unit_candidate is not None:
            candidate_id, attempt_number = unit_candidate
    if context.node_kind == "planner":
        role = context.node_role
        if role == "gap_planner" and "_accepted_gap_planner_patch_had_ops" in node:
            patch_had_ops = node.get("_accepted_gap_planner_patch_had_ops") is True
            citations = _evaluated_record_citations(context)
            gap_value = {
                "milestone_kind": "gap_analysis",
                "classification": "corrective_work_required" if patch_had_ops else "no_gap",
                "source": (
                    "accepted_gap_planner_patch"
                    if patch_had_ops
                    else "accepted_gap_planner_no_op_patch"
                ),
                "task_region_id": task_region_id,
                "attempt_number": attempt_number,
            }
            records = [
                _gap_classification_record(
                    f"gap-plan-{context.execution_id}",
                    context.node_id,
                    "gap_plan",
                    gap_value,
                ),
                _gap_classification_record(
                    f"gap-classification-{context.execution_id}",
                    context.node_id,
                    "gap_classification",
                    gap_value,
                ),
                _gap_classification_record(
                    f"classified-gap-{context.execution_id}",
                    context.node_id,
                    "classified_gap",
                    gap_value,
                ),
            ]
            for record in records:
                _merge_record_citations(record, "provenance", citations)
            return records
        if role == "fan_out_reader":
            return [
                {
                    "record_id": candidate_id,
                    "record_kind": "output",
                    "record_type": "fan_out_inputs",
                    "producer_node_id": context.node_id,
                    "port": "reader_output",
                    "schema": "FanOutInputs",
                    "candidate_id": candidate_id,
                    "task_region_id": task_region_id,
                    "attempt_number": attempt_number,
                    "value": {"summary": "fan-out inputs submitted by graph runner"},
                }
            ]
        if role == "fan_out_join":
            return [
                {
                    "record_id": candidate_id,
                    "record_kind": "output",
                    "record_type": "fan_out_inputs",
                    "producer_node_id": context.node_id,
                    "port": "fan_out_inputs",
                    "schema": "FanOutJoinedInputs",
                    "candidate_id": candidate_id,
                    "task_region_id": task_region_id,
                    "attempt_number": attempt_number,
                    "value": {"summary": "fan-out join submitted by graph runner"},
                }
            ]
        return []
    if context.node_kind == "check":
        return []
    if context.node_kind in {"appeal", "oversight", "recovery"}:
        return [
            {
                "record_id": f"recovery-plan-{context.execution_id}",
                "record_kind": "output",
                "record_type": "recovery_plan",
                "producer_node_id": context.node_id,
                "port": "recovery_plan",
                "schema": "RecoveryPlan",
                "value": {
                    "action": "pause",
                    "responsible_actor": "oversight",
                    "graph_changes": [],
                    "reason": "appeal reviewed; explicit recovery action required",
                    "attempt_number": attempt_number,
                    "max_attempts": int(node.get("max_attempts", 3)),
                },
            }
        ]
    if context.node_kind == "verifier":
        candidate_id = _candidate_id_for_verifier(context)
        grades = _grades_by_requirement_id(context.graph_projection, grades)
        failures = declared_grade_failures(node, ((key, grade) for key, grade, _ in grades))
        passed = _grades_pass(grades) if failures is None else not failures
        outcome = "passed" if passed else "failed"
        citations = _evaluated_record_citations(context)
        return [
            _add_evaluated_record_citations(
                {
                    "record_id": f"verification-{context.execution_id}",
                    "record_kind": "verification",
                    "producer_node_id": context.node_id,
                    "port": "verification_report",
                    "schema": "VerificationReport",
                    "candidate_id": candidate_id,
                    "task_region_id": task_region_id,
                    "outcome": outcome,
                    "value": {
                        "outcome": outcome,
                        "grades": [
                            {"requirement_id": req_id, "grade": grade, "reason": reason}
                            for req_id, grade, reason in grades
                        ],
                    },
                },
                citations,
                evidence=True,
                verification_reports_at_top_level=False,
            )
        ]
    candidate_record = {
        "record_id": candidate_id,
        "record_kind": "output",
        "producer_node_id": context.node_id,
        "port": "candidate",
        "schema": "ImplementationCandidate",
        "candidate_id": candidate_id,
        "task_region_id": task_region_id,
        "attempt_number": attempt_number,
        "value": {"summary": "submitted by graph runner"},
    }
    superseded_region_id = correction_superseded_task_region_id(
        context.graph_projection,
        node,
    )
    if superseded_region_id is not None:
        candidate_record["supersedes_task_region_id"] = superseded_region_id
    return [
        candidate_record,
        *_artifact_reference_records_for_submit(context, candidate_id),
    ]


def _artifact_reference_records_for_submit(
    context: GraphDispatchContext,
    candidate_id: str,
) -> list[dict[str, Any]]:
    artifacts = context.node_payload.get("artifacts")
    if not isinstance(artifacts, list):
        return []
    output: list[dict[str, Any]] = []
    for index, raw_artifact in enumerate(cast(list[Any], artifacts)):
        if not isinstance(raw_artifact, dict):
            continue
        artifact = cast(dict[str, Any], raw_artifact)
        raw_path = artifact.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        artifact_id = str(artifact.get("id") or raw_path)
        summary = artifact.get("summary") or artifact.get("description")
        output.append(
            {
                "record_id": f"artifact-reference-{context.execution_id}-{index}",
                "record_kind": "graph_record",
                "record_type": "artifact_reference",
                "producer_node_id": context.node_id,
                "port": "artifact_reference",
                "schema": "ArtifactReference",
                "value": {
                    "artifact_id": artifact_id,
                    "artifact_type": "run_output",
                    "uri": raw_path,
                    "summary": str(summary) if summary is not None else None,
                    "source_record_ids": [candidate_id],
                },
            }
        )
    return output


def _gap_classification_record(
    record_id: str,
    producer_node_id: str,
    port: str,
    value: dict[str, Any],
) -> dict[str, Any]:
    return GapClassificationRecord.model_validate(
        {
            "record_id": record_id,
            "record_kind": "output",
            "record_type": port,
            "producer_node_id": producer_node_id,
            "port": port,
            "schema": "GapClassification",
            "value": value,
        }
    ).model_dump(mode="json")


def _grades_by_requirement_id(
    projection: GraphProjection, grades: list[Any]
) -> list[tuple[str, str, str | None]]:
    """Grade each requirement by its own id, even when the verifier used its record id.

    The verifier's prompt shows requirement records by record id
    (`requirement-s-02-t-01-r1`, and as evidence `requirement_<record id>`).
    A grade given that way was refused at submit as an unrepresented
    requirement and failed the node with no retry (tier B, 2026-12-02). Such
    an id maps to exactly one requirement, so it is translated; when that
    makes a second grade for the same requirement, the later grade stands.
    Ids that match nothing are kept, so the kernel's check still applies.
    """
    by_record_id: dict[str, str] = {}
    for record in output_record_payloads_view(projection).values():
        if isinstance(record, RequirementRecord):
            by_record_id[record.record_id] = record.value.id
            by_record_id[f"requirement_{record.record_id}"] = record.value.id
    graded: dict[str, tuple[str, str, str | None]] = {}
    for req_id, grade, reason in grades:
        requirement_id = by_record_id.get(str(req_id), str(req_id))
        graded.pop(requirement_id, None)
        graded[requirement_id] = (requirement_id, grade, reason)
    return list(graded.values())


def _grades_pass(grades: list[tuple[str, str, str | None]]) -> bool:
    if not grades:
        return False
    return all(grade.strip().lower() in _PASSING_GRADES for _, grade, _ in grades)


prompt_for_node = _prompt_for_node
prompt_summary_for_node = _prompt_summary_for_node


def render_graph_node_prompt(context: GraphDispatchContext) -> str:
    """Render the production prompt packet for an assembled dispatch context."""

    return _prompt_for_node(context)


def summarize_graph_node_prompt(context: GraphDispatchContext) -> dict[str, Any]:
    """Return the production prompt-summary packet for a dispatch context."""

    return _prompt_summary_for_node(context)


planner_evidence = _planner_evidence
planner_packet = _planner_packet
can_submit_graph_patch = _can_submit_graph_patch
requires_graph_patch_before_submit = _requires_graph_patch_before_submit
graph_patch_feedback_accepted = _graph_patch_feedback_accepted
node_role = _node_role
available_tools_for_context = _available_tools_for_context
patch_payload_has_ops = _patch_payload_has_ops
patch_payload_creates_successor_planner = _patch_payload_creates_successor_planner
patch_payload_creates_finalization = _patch_payload_creates_finalization
output_records_for_submit = _output_records_for_submit
candidate_id_for_check = _candidate_id_for_check
evaluated_record_citations = _evaluated_record_citations
add_evaluated_record_citations = _add_evaluated_record_citations
