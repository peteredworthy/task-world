"""Declarative payload retention for compact graph-event reads."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, get_args, get_origin

from pydantic import BaseModel

from orchestrator.graph.event_registry import EVENT_PAYLOAD_MODELS

RetentionMode = Literal["projection", "light", "summary", "node_detail"]
_KNOWN_ENVELOPE_FIELDS = frozenset[str]()


def _fields(source: str) -> frozenset[str]:
    return frozenset(source.split())


def payload_model_fields(model: type[BaseModel]) -> frozenset[str]:
    """Return every top-level key a payload model can serialize."""
    fields = {
        field.serialization_alias or name
        for name, field in model.model_fields.items()
        if name != "root"
    }
    root = model.model_fields.get("root")
    if root is not None:
        fields.update(_annotation_model_fields(root.annotation))
    return frozenset(fields)


def _annotation_model_fields(annotation: object) -> set[str]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return set(payload_model_fields(annotation))
    fields: set[str] = set()
    if get_origin(annotation) is not None:
        for argument in get_args(annotation):
            fields.update(_annotation_model_fields(argument))
    return fields


@dataclass(frozen=True)
class EventPayloadSpec:
    model: type[BaseModel]
    projection: frozenset[str] = frozenset()
    light: frozenset[str] = frozenset()
    summary: frozenset[str] = frozenset()
    node_detail: frozenset[str] = frozenset()
    envelope_fields: frozenset[str] = frozenset()
    projection_discard: frozenset[str] = frozenset()
    light_discard: frozenset[str] = frozenset()
    summary_discard: frozenset[str] = frozenset()
    node_detail_discard: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        unknown_envelope_fields = self.envelope_fields - _KNOWN_ENVELOPE_FIELDS
        if unknown_envelope_fields:
            names = ", ".join(sorted(unknown_envelope_fields))
            raise ValueError(f"unknown envelope fields: {names}")
        serialized_fields = payload_model_fields(self.model) | self.envelope_fields
        for mode in ("projection", "light", "summary", "node_detail"):
            retained = getattr(self, mode)
            discarded = getattr(self, f"{mode}_discard")
            unknown = (retained | discarded) - serialized_fields
            if unknown:
                names = ", ".join(sorted(unknown))
                raise ValueError(f"{self.model.__name__} {mode} fields are not serialized: {names}")
            overlapping = retained & discarded
            if overlapping:
                names = ", ".join(sorted(overlapping))
                raise ValueError(
                    f"{self.model.__name__} {mode} fields both kept and discarded: {names}"
                )
            undecided = serialized_fields - retained - discarded
            if undecided:
                names = ", ".join(sorted(undecided))
                raise ValueError(f"{self.model.__name__} {mode} undecided fields: {names}")


def _spec(
    event_type: str,
    *,
    projection: str,
    light: str,
    summary: str,
    node_detail: str,
    projection_discard: str = "",
    light_discard: str = "",
    summary_discard: str = "",
    node_detail_discard: str = "",
) -> EventPayloadSpec:
    return EventPayloadSpec(
        model=EVENT_PAYLOAD_MODELS[event_type],
        projection=_fields(projection),
        light=_fields(light),
        summary=_fields(summary),
        node_detail=_fields(node_detail),
        projection_discard=_fields(projection_discard),
        light_discard=_fields(light_discard),
        summary_discard=_fields(summary_discard),
        node_detail_discard=_fields(node_detail_discard),
    )


def _same(event_type: str, fields: str, *, discard: str = "") -> EventPayloadSpec:
    retained = _fields(fields)
    discarded = _fields(discard)
    return EventPayloadSpec(
        model=EVENT_PAYLOAD_MODELS[event_type],
        projection=retained,
        light=retained,
        summary=retained,
        node_detail=retained,
        projection_discard=discarded,
        light_discard=discarded,
        summary_discard=discarded,
        node_detail_discard=discarded,
    )


# Every modeled field owns an explicit keep/discard decision in every mode.
# Exclusions are literal decisions, never inferred from model-field complements:
# a new field must fail validation until its read contracts are considered.
# Compact modes deliberately omit bodies and instructions they do not consume.
# W5.5 debt:
# complete ``value`` retention preserves parity but does not solve large nested-
# value read amplification; SQL remains mode-based until the artifact cutover.
EVENT_PAYLOAD_SPECS: MappingProxyType[str, EventPayloadSpec] = MappingProxyType(
    {
        "agent_dispatch_requested": _same(
            "agent_dispatch_requested",
            "base_snapshot_id cache_authority_hash execution_id generation lease_granted_event_id lease_id node_id resource_claims",
        ),
        "agent_died": _same("agent_died", "execution_id generation lease_id node_id reason"),
        "clarification_requested": _same(
            "clarification_requested",
            "attempt_num execution_id node_id questions request_id step_id task_id",
        ),
        "clarification_answered": _same(
            "clarification_answered",
            "answers decisions node_id request_id task_id",
            discard="step_id",
        ),
        "appeal_opened": _spec(
            "appeal_opened",
            projection="appeal_type appealed_node_id candidate_id kind lease_id membership node_id state task_region_id",
            projection_discard="run_id",
            light="appeal_type appealed_node_id candidate_id kind lease_id membership node_id state task_region_id",
            light_discard="run_id",
            summary="appeal_type appealed_node_id candidate_id kind lease_id membership node_id run_id state task_region_id",
            node_detail="appeal_type appealed_node_id candidate_id kind lease_id membership node_id state task_region_id",
            node_detail_discard="run_id",
        ),
        "approval_decision_recorded": _spec(
            "approval_decision_recorded",
            projection="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id task_region_id",
            projection_discard="run_id scope",
            light="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id task_region_id",
            light_discard="run_id scope",
            summary="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id run_id task_region_id",
            summary_discard="scope",
            node_detail="candidate_id decider decision decision_type expires_at membership node_id reason record_id task_region_id",
            node_detail_discard="appeal_node_id appeal_type appealed_node_id gate_id run_id scope",
        ),
        "authority_decision_recorded": _spec(
            "authority_decision_recorded",
            projection="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id task_region_id",
            projection_discard="run_id scope",
            light="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id task_region_id",
            light_discard="run_id scope",
            summary="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id run_id task_region_id",
            summary_discard="scope",
            node_detail="candidate_id decider decision decision_type expires_at membership node_id reason record_id task_region_id",
            node_detail_discard="appeal_node_id appeal_type appealed_node_id gate_id run_id scope",
        ),
        "callback_accepted": _spec(
            "callback_accepted",
            projection="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes reason record_ids",
            light="execution_id lease_generation lease_id node_id reason",
            light_discard="idempotency_key payload payload_hash payload_size_bytes record_ids",
            summary="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes reason record_ids",
            node_detail="execution_id idempotency_key lease_generation lease_id node_id reason",
            node_detail_discard="payload payload_hash payload_size_bytes record_ids",
        ),
        "callback_duplicate_returned": _spec(
            "callback_duplicate_returned",
            projection="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes prior_result reason record_ids",
            light="execution_id lease_generation lease_id node_id reason",
            light_discard="idempotency_key payload payload_hash payload_size_bytes prior_result record_ids",
            summary="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes prior_result reason record_ids",
            node_detail="execution_id lease_generation lease_id node_id reason",
            node_detail_discard="idempotency_key payload payload_hash payload_size_bytes prior_result record_ids",
        ),
        "callback_rejected_conflict": _spec(
            "callback_rejected_conflict",
            projection="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes reason record_ids",
            light="execution_id lease_generation lease_id node_id reason",
            light_discard="idempotency_key payload payload_hash payload_size_bytes record_ids",
            summary="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes reason record_ids",
            node_detail="execution_id lease_generation lease_id node_id reason",
            node_detail_discard="idempotency_key payload payload_hash payload_size_bytes record_ids",
        ),
        "callback_rejected_stale": _spec(
            "callback_rejected_stale",
            projection="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes reason record_ids",
            light="execution_id lease_generation lease_id node_id reason",
            light_discard="idempotency_key payload payload_hash payload_size_bytes record_ids",
            summary="execution_id idempotency_key lease_generation lease_id node_id payload payload_hash payload_size_bytes reason record_ids",
            node_detail="execution_id lease_generation lease_id node_id reason",
            node_detail_discard="idempotency_key payload payload_hash payload_size_bytes record_ids",
        ),
        "cleanup_applied": _spec(
            "cleanup_applied",
            projection="authority cleanup_id commit_sha deleted_snapshot_ref execution_id file_state_record_id lease_generation lease_id new_snapshot_id node_id old_snapshot_id reason snapshot_ref snapshot_role superseding_record_id tree_sha",
            projection_discard="paths",
            light="authority cleanup_id deleted_snapshot_ref execution_id file_state_record_id reason superseding_record_id",
            light_discard="commit_sha lease_generation lease_id new_snapshot_id node_id old_snapshot_id paths snapshot_ref snapshot_role tree_sha",
            summary="authority cleanup_id deleted_snapshot_ref execution_id file_state_record_id new_snapshot_id reason superseding_record_id",
            summary_discard="commit_sha lease_generation lease_id node_id old_snapshot_id paths snapshot_ref snapshot_role tree_sha",
            node_detail="authority execution_id reason",
            node_detail_discard="cleanup_id commit_sha deleted_snapshot_ref file_state_record_id lease_generation lease_id new_snapshot_id node_id old_snapshot_id paths snapshot_ref snapshot_role superseding_record_id tree_sha",
        ),
        "cleanup_requested": _spec(
            "cleanup_requested",
            projection="authority cleanup_id commit_sha execution_id file_state_record_id lease_generation lease_id node_id paths producer_node_id reason snapshot_id snapshot_ref snapshot_role tree_sha",
            light="authority cleanup_id execution_id file_state_record_id producer_node_id reason",
            light_discard="commit_sha lease_generation lease_id node_id paths snapshot_id snapshot_ref snapshot_role tree_sha",
            summary="authority cleanup_id execution_id file_state_record_id producer_node_id reason snapshot_id",
            summary_discard="commit_sha lease_generation lease_id node_id paths snapshot_ref snapshot_role tree_sha",
            node_detail="authority execution_id producer_node_id reason",
            node_detail_discard="cleanup_id commit_sha file_state_record_id lease_generation lease_id node_id paths snapshot_id snapshot_ref snapshot_role tree_sha",
        ),
        "command_recorded": _same("command_recorded", "command_payload command_type"),
        "command_rejected": _spec(
            "command_rejected",
            projection="command_type reason",
            projection_discard="actor_role base_graph_position blockers budget count diagnostics patch_id proposed_by_node_id read_set_diff rejection_evidence rejection_reason",
            light="patch_id proposed_by_node_id reason rejection_evidence",
            light_discard="actor_role base_graph_position blockers budget command_type count diagnostics read_set_diff rejection_reason",
            summary="actor_role blockers command_type patch_id proposed_by_node_id reason rejection_evidence rejection_reason",
            summary_discard="base_graph_position budget count diagnostics read_set_diff",
            node_detail="reason",
            node_detail_discard="actor_role base_graph_position blockers budget command_type count diagnostics patch_id proposed_by_node_id read_set_diff rejection_evidence rejection_reason",
        ),
        "decision_answer_rejected": _spec(
            "decision_answer_rejected",
            projection="answer_attempt_id answer_sha256 decision_answer_receipt_ref delivery_id execution_id failure_diagnostic lease_generation lease_id node_id rejection_evidence transport_channel transport_request_id transport_session_id",
            light="answer_attempt_id decision_answer_receipt_ref delivery_id execution_id failure_diagnostic node_id rejection_evidence",
            light_discard="answer_sha256 lease_generation lease_id transport_channel transport_request_id transport_session_id",
            summary="answer_attempt_id answer_sha256 decision_answer_receipt_ref delivery_id execution_id failure_diagnostic lease_generation lease_id node_id rejection_evidence transport_channel transport_request_id transport_session_id",
            node_detail="answer_attempt_id answer_sha256 decision_answer_receipt_ref delivery_id execution_id failure_diagnostic node_id rejection_evidence",
            node_detail_discard="lease_generation lease_id transport_channel transport_request_id transport_session_id",
        ),
        "dead_input_detected": _same("dead_input_detected", "from_node_id node_id reason to_port"),
        "edge_created": _spec(
            "edge_created",
            projection="accepted_record_selector binding_policy dependency_type edge_id freshness_policy from_node_id from_node_kind from_node_role from_port metadata patch_id prompt_hydration_policy required to_node_id to_port",
            projection_discard="description purpose selection",
            light="accepted_record_selector binding_policy dependency_type edge_id freshness_policy from_node_id from_node_kind from_node_role from_port metadata prompt_hydration_policy required to_node_id to_port",
            light_discard="description patch_id purpose selection",
            summary="accepted_record_selector binding_policy dependency_type edge_id freshness_policy from_node_id from_node_kind from_node_role from_port metadata prompt_hydration_policy required to_node_id to_port",
            summary_discard="description patch_id purpose selection",
            node_detail="accepted_record_selector binding_policy edge_id from_node_id from_node_kind from_node_role from_port to_node_id to_port",
            node_detail_discard="dependency_type description freshness_policy metadata patch_id prompt_hydration_policy purpose required selection",
        ),
        "file_state_accepted": _spec(
            "file_state_accepted",
            projection="base_snapshot_id candidate_id cleanup_applied_event_id cleanup_id git patch_bundle_id paths paths_manifest_ref port producer_node_id record_id record_kind record_type schema snapshot_id superseded_by_record_id supersedes_record_id task_region_id tree_snapshot_id verdict",
            projection_discard="acceptance_identity cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at graph_position payload position producer_port provenance run_id schema_version superseded_pending",
            light="base_snapshot_id candidate_id cleanup_id port producer_node_id record_id record_kind record_type schema supersedes_record_id task_region_id verdict",
            light_discard="acceptance_identity cleanup_applied_event_id cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position patch_bundle_id paths paths_manifest_ref payload position producer_port provenance run_id schema_version snapshot_id superseded_by_record_id superseded_pending tree_snapshot_id",
            summary="base_snapshot_id candidate_id cleanup_applied_event_id cleanup_id patch_bundle_id payload port producer_node_id provenance record_id record_kind record_type run_id schema snapshot_id superseded_by_record_id supersedes_record_id task_region_id tree_snapshot_id verdict",
            summary_discard="acceptance_identity cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position paths paths_manifest_ref position producer_port schema_version superseded_pending",
            node_detail="base_snapshot_id candidate_id patch_bundle_id paths paths_manifest_ref port producer_node_id record_id record_kind schema supersedes_record_id task_region_id verdict",
            node_detail_discard="acceptance_identity cleanup_applied_event_id cleanup_excluded_paths cleanup_id cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position payload position producer_port provenance record_type run_id schema_version snapshot_id superseded_by_record_id superseded_pending tree_snapshot_id",
        ),
        "file_state_paths_recorded": _spec(
            "file_state_paths_recorded",
            projection="chunk_count chunk_index entries entry_count manifest_hash",
            light="chunk_count chunk_index entry_count manifest_hash",
            light_discard="entries",
            summary="chunk_count chunk_index entry_count manifest_hash",
            summary_discard="entries",
            node_detail="",
            node_detail_discard="chunk_count chunk_index entries entry_count manifest_hash",
        ),
        "file_state_rejected": _spec(
            "file_state_rejected",
            projection="base_snapshot_id candidate_id cleanup_applied_event_id cleanup_id git patch_bundle_id paths paths_manifest_ref port producer_node_id reason record_id record_kind record_type schema snapshot_id superseded_by_record_id supersedes_record_id task_region_id tree_snapshot_id verdict",
            projection_discard="acceptance_identity cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at graph_position payload position producer_port provenance run_id schema_version superseded_pending",
            light="base_snapshot_id candidate_id cleanup_id port producer_node_id reason record_id record_kind record_type schema supersedes_record_id task_region_id verdict",
            light_discard="acceptance_identity cleanup_applied_event_id cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position patch_bundle_id paths paths_manifest_ref payload position producer_port provenance run_id schema_version snapshot_id superseded_by_record_id superseded_pending tree_snapshot_id",
            summary="base_snapshot_id candidate_id cleanup_applied_event_id cleanup_id patch_bundle_id payload port producer_node_id provenance reason record_id record_kind record_type run_id schema snapshot_id superseded_by_record_id supersedes_record_id task_region_id tree_snapshot_id verdict",
            summary_discard="acceptance_identity cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position paths paths_manifest_ref position producer_port schema_version superseded_pending",
            node_detail="base_snapshot_id candidate_id patch_bundle_id paths paths_manifest_ref port producer_node_id reason record_id record_kind schema supersedes_record_id task_region_id verdict",
            node_detail_discard="acceptance_identity cleanup_applied_event_id cleanup_excluded_paths cleanup_id cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position payload position producer_port provenance record_type run_id schema_version snapshot_id superseded_by_record_id superseded_pending tree_snapshot_id",
        ),
        "gatekeeper_cost_recorded": _spec(
            "gatekeeper_cost_recorded",
            projection="consult_id execution_id file_state_record_id",
            projection_discard="cost_usd gen_ai_usage_cache_creation_input_tokens gen_ai_usage_cache_read_input_tokens gen_ai_usage_input_tokens gen_ai_usage_output_tokens item_count model_id wall_time_ms",
            light="consult_id cost_usd execution_id file_state_record_id gen_ai_usage_cache_creation_input_tokens gen_ai_usage_cache_read_input_tokens gen_ai_usage_input_tokens gen_ai_usage_output_tokens item_count model_id wall_time_ms",
            summary="consult_id cost_usd execution_id file_state_record_id gen_ai_usage_cache_creation_input_tokens gen_ai_usage_cache_read_input_tokens gen_ai_usage_input_tokens gen_ai_usage_output_tokens item_count model_id wall_time_ms",
            node_detail="execution_id",
            node_detail_discard="consult_id cost_usd file_state_record_id gen_ai_usage_cache_creation_input_tokens gen_ai_usage_cache_read_input_tokens gen_ai_usage_input_tokens gen_ai_usage_output_tokens item_count model_id wall_time_ms",
        ),
        "gatekeeper_verdict_recorded": _spec(
            "gatekeeper_verdict_recorded",
            projection="execution_id file_state_record_id producer_node_id resolved_count verdicts",
            light="execution_id file_state_record_id producer_node_id resolved_count verdicts",
            summary="execution_id file_state_record_id producer_node_id resolved_count verdicts",
            node_detail="execution_id producer_node_id",
            node_detail_discard="file_state_record_id resolved_count verdicts",
        ),
        "graph_patch_accepted": _spec(
            "graph_patch_accepted",
            projection="base_graph_position carryover_record_id operation_fingerprint operation_key patch_id proposed_by_node_id session_id successor_planner_node_ids",
            projection_discard="actor_role",
            light="patch_id proposed_by_node_id session_id successor_planner_node_ids",
            light_discard="actor_role base_graph_position carryover_record_id operation_fingerprint operation_key",
            summary="actor_role patch_id proposed_by_node_id session_id successor_planner_node_ids",
            summary_discard="base_graph_position carryover_record_id operation_fingerprint operation_key",
            node_detail="session_id",
            node_detail_discard="actor_role base_graph_position carryover_record_id operation_fingerprint operation_key patch_id proposed_by_node_id successor_planner_node_ids",
        ),
        "graph_patch_rejected": _spec(
            "graph_patch_rejected",
            projection="base_graph_position patch_id proposed_by_node_id reason",
            projection_discard="actor_role budget count diagnostics read_set_diff rejection_evidence rejection_reason",
            light="patch_id proposed_by_node_id reason rejection_evidence",
            light_discard="actor_role base_graph_position budget count diagnostics read_set_diff rejection_reason",
            summary="actor_role patch_id proposed_by_node_id reason rejection_evidence rejection_reason",
            summary_discard="base_graph_position budget count diagnostics read_set_diff",
            node_detail="reason",
            node_detail_discard="actor_role base_graph_position budget count diagnostics patch_id proposed_by_node_id read_set_diff rejection_evidence rejection_reason",
        ),
        "heartbeat_recorded": _same(
            "heartbeat_recorded", "execution_id expires_at generation lease_id node_id observed_at"
        ),
        "input_bound": _spec(
            "input_bound",
            projection="binding_policy bound_at_position edge_id record_bound_positions record_ids supersedes_record_id to_node_id to_port trigger",
            light="binding_policy bound_at_position edge_id record_bound_positions record_ids supersedes_record_id to_node_id to_port trigger",
            summary="binding_policy bound_at_position edge_id record_bound_positions record_ids supersedes_record_id to_node_id to_port trigger",
            node_detail="binding_policy bound_at_position edge_id record_ids supersedes_record_id to_node_id to_port trigger",
            node_detail_discard="record_bound_positions",
        ),
        "lease_expired": _same(
            "lease_expired", "execution_id expires_at generation lease_id node_id reason"
        ),
        "lease_granted": _same(
            "lease_granted",
            "base_snapshot_id cache_authority_hash execution_id expires_at generation kind lease_id node_id resource_claims session_id task_region_id",
        ),
        "lease_released": _same("lease_released", "generation lease_id node_id"),
        "lease_renewed": _same(
            "lease_renewed",
            "execution_id expires_at generation lease_id node_id",
            discard="observed_at",
        ),
        "lease_revoked": _same(
            "lease_revoked", "execution_id generation lease_id node_id reason trigger"
        ),
        "lease_suspended": _same(
            "lease_suspended", "execution_id generation lease_id node_id reason"
        ),
        "node_authority_changed": _same(
            "node_authority_changed",
            "allowed_actions authority base_snapshot_candidate_id base_snapshot_selection node_id preconditions resource_claims",
        ),
        "node_created": _spec(
            "node_created",
            projection="acceptance acceptance_command_timeout_seconds acceptance_commands accepted_baseline_failure_fingerprints accepted_plan_amendment_record_id access_mode access_mode_override_justification allowed_actions appealed_node_id approval_prompt approval_type artifacts attempt_number authority authority_request authority_request_record authority_request_record_id available_tools base_snapshot_candidate_id base_snapshot_region_id base_snapshot_selection blocker blocker_reason bound_requirement_ids builder_agent cache_authority_hash candidate_id carryover_record_id check_index classified_gap_record_id command_binding command_definition command_definition_id complexity context_source correction_trigger decision_request decision_request_record_id decision_successor_node_id declared_batch_id declared_batch_ids dynamic_feature program_operation effect_contract execution_id failed_candidate_id evidence_check_record_ids failed_check_record_ids failed_verification_record_id fan_out final_audit_required gate gate_type generation_index guarded_planner_node_id hidden_oracle_command human_prompt id implementation_notes inputs invariants kind max_attempts mcp_servers membership message node_id objective outputs patch_id planner_chain planner_generation_budget planning_horizon preconditions predecessor_node_ids priority profile prohibited_actions prompt reason recovery_of_node_id recovery_of_record_id recovery_reason region_label rejected_patch_id reliable_plan_assignment_carrier reliable_plan_assignment_role reliable_plan_one_horizon_authorized reliable_plan_qualification_evidence_hash reliable_plan_remaining_horizons reliable_plan_selected_runner_type reliable_plan_skeleton_id reliable_plan_successor_model reliable_plan_successor_profile requirement requirement_id resource_claims role routine rubric run_id runner_model_override scope semantic_schema_id semantic_schema_version semantic_stage session_id snapshot state step_context step_id step_index submission_template task_context task_id task_index task_region_id title verifier_agent work_mode",
            projection_discard="artifact_reference_record candidate_record command command_text requirement_record routine_snapshot_record run_context_record session_intent",
            light="allowed_actions appealed_node_id approval_prompt approval_type attempt_number authority authority_request authority_request_record authority_request_record_id base_snapshot_candidate_id base_snapshot_region_id base_snapshot_selection blocker blocker_reason candidate_id command_binding command_definition command_definition_id decision_request decision_request_record_id execution_id failed_candidate_id gate_type generation_index guarded_planner_node_id hidden_oracle_command human_prompt id inputs kind max_attempts membership message node_id outputs planner_chain planner_generation_budget preconditions priority prompt reason recovery_of_node_id recovery_of_record_id recovery_reason region_label rejected_patch_id requirement requirement_id resource_claims role session_id state step_id task_id task_region_id title",
            light_discard="acceptance acceptance_command_timeout_seconds acceptance_commands accepted_baseline_failure_fingerprints accepted_plan_amendment_record_id access_mode access_mode_override_justification artifact_reference_record artifacts available_tools bound_requirement_ids builder_agent cache_authority_hash candidate_record carryover_record_id check_index classified_gap_record_id command command_text complexity context_source correction_trigger decision_successor_node_id declared_batch_id declared_batch_ids dynamic_feature program_operation effect_contract evidence_check_record_ids failed_check_record_ids failed_verification_record_id fan_out final_audit_required gate implementation_notes invariants mcp_servers objective patch_id planning_horizon predecessor_node_ids profile prohibited_actions reliable_plan_assignment_carrier reliable_plan_assignment_role reliable_plan_one_horizon_authorized reliable_plan_qualification_evidence_hash reliable_plan_remaining_horizons reliable_plan_selected_runner_type reliable_plan_skeleton_id reliable_plan_successor_model reliable_plan_successor_profile requirement_record routine routine_snapshot_record rubric run_context_record run_id runner_model_override scope semantic_schema_id semantic_schema_version semantic_stage session_intent snapshot step_context step_index submission_template task_context task_index verifier_agent work_mode",
            summary="allowed_actions appealed_node_id approval_prompt approval_type attempt_number authority authority_request authority_request_record authority_request_record_id base_snapshot_candidate_id base_snapshot_region_id base_snapshot_selection blocker blocker_reason candidate_id command_binding command_definition command_definition_id decision_request decision_request_record_id execution_id failed_candidate_id gate_type generation_index guarded_planner_node_id hidden_oracle_command human_prompt id inputs kind max_attempts membership message node_id outputs planner_chain planner_generation_budget preconditions predecessor_node_ids priority prompt reason recovery_of_node_id recovery_of_record_id recovery_reason region_label rejected_patch_id requirement requirement_id resource_claims role run_id session_id state step_id task_id task_region_id title",
            summary_discard="acceptance acceptance_command_timeout_seconds acceptance_commands accepted_baseline_failure_fingerprints accepted_plan_amendment_record_id access_mode access_mode_override_justification artifact_reference_record artifacts available_tools bound_requirement_ids builder_agent cache_authority_hash candidate_record carryover_record_id check_index classified_gap_record_id command command_text complexity context_source correction_trigger decision_successor_node_id declared_batch_id declared_batch_ids dynamic_feature program_operation effect_contract evidence_check_record_ids failed_check_record_ids failed_verification_record_id fan_out final_audit_required gate implementation_notes invariants mcp_servers objective patch_id planning_horizon profile prohibited_actions reliable_plan_assignment_carrier reliable_plan_assignment_role reliable_plan_one_horizon_authorized reliable_plan_qualification_evidence_hash reliable_plan_remaining_horizons reliable_plan_selected_runner_type reliable_plan_skeleton_id reliable_plan_successor_model reliable_plan_successor_profile requirement_record routine routine_snapshot_record rubric run_context_record runner_model_override scope semantic_schema_id semantic_schema_version semantic_stage session_intent snapshot step_context step_index submission_template task_context task_index verifier_agent work_mode",
            node_detail="acceptance acceptance_command_timeout_seconds acceptance_commands accepted_baseline_failure_fingerprints allowed_actions approval_prompt approval_type attempt_number authority authority_request authority_request_record authority_request_record_id base_snapshot_candidate_id base_snapshot_region_id base_snapshot_selection blocker blocker_reason bound_requirement_ids candidate_id classified_gap_record_id command_binding command_definition command_definition_id correction_trigger decision_request decision_request_record_id declared_batch_id declared_batch_ids effect_contract execution_id failed_candidate_id evidence_check_record_ids failed_check_record_ids failed_verification_record_id final_audit_required gate_type generation_index guarded_planner_node_id hidden_oracle_command human_prompt id implementation_notes inputs invariants kind max_attempts membership message node_id objective outputs planner_chain planner_generation_budget planning_horizon preconditions priority prohibited_actions prompt reason recovery_of_node_id recovery_of_record_id recovery_reason region_label rejected_patch_id reliable_plan_assignment_carrier reliable_plan_assignment_role reliable_plan_one_horizon_authorized reliable_plan_qualification_evidence_hash reliable_plan_remaining_horizons reliable_plan_selected_runner_type reliable_plan_skeleton_id reliable_plan_successor_model reliable_plan_successor_profile requirement requirement_id resource_claims role rubric runner_model_override scope semantic_schema_id semantic_schema_version semantic_stage session_id state step_id task_id task_region_id title work_mode",
            node_detail_discard="accepted_plan_amendment_record_id access_mode access_mode_override_justification appealed_node_id artifact_reference_record artifacts available_tools builder_agent cache_authority_hash candidate_record carryover_record_id check_index command command_text complexity context_source decision_successor_node_id dynamic_feature program_operation fan_out gate mcp_servers patch_id predecessor_node_ids profile requirement_record routine routine_snapshot_record run_context_record run_id session_intent snapshot step_context step_index submission_template task_context task_index verifier_agent",
        ),
        "node_deferred": _same("node_deferred", "node_id reason"),
        "node_ready": _same("node_ready", "node_id"),
        "node_retired": _same("node_retired", "node_id reason"),
        "node_state_changed": _spec(
            "node_state_changed",
            projection="attempt_number completion_decision_record_id join_result_record_id membership new_state node_id reason retry_not_before trigger",
            projection_discard="blockers completion_status graph_verifier_grades max_attempts operations prompt_summary tokens_by_node tokens_by_node_kind",
            light="attempt_number membership new_state node_id reason retry_not_before trigger",
            light_discard="blockers completion_decision_record_id completion_status graph_verifier_grades join_result_record_id max_attempts operations prompt_summary tokens_by_node tokens_by_node_kind",
            summary="attempt_number blockers completion_decision_record_id graph_verifier_grades join_result_record_id membership new_state node_id operations reason retry_not_before tokens_by_node tokens_by_node_kind trigger",
            summary_discard="completion_status max_attempts prompt_summary",
            node_detail="attempt_number membership new_state node_id prompt_summary reason retry_not_before trigger",
            node_detail_discard="blockers completion_decision_record_id completion_status graph_verifier_grades join_result_record_id max_attempts operations tokens_by_node tokens_by_node_kind",
        ),
        "node_usage_recorded": _same(
            "node_usage_recorded",
            "cost_usd execution_id gen_ai_response_finish_reasons gen_ai_usage_cache_creation_input_tokens gen_ai_usage_cache_read_input_tokens gen_ai_usage_input_tokens gen_ai_usage_output_tokens gen_ai_usage_reasoning_output_tokens latency_ms model node_id node_kind node_role num_actions profile rate_missing usage_count usage_index usage_key",
        ),
        "outbox_requeued": _spec(
            "outbox_requeued",
            projection="event_id graph_position kind operator outbox_id previous_attempts previous_last_error previous_status run_id",
            light="",
            light_discard="event_id graph_position kind operator outbox_id previous_attempts previous_last_error previous_status run_id",
            summary="event_id graph_position kind operator outbox_id previous_attempts previous_last_error previous_status run_id",
            node_detail="",
            node_detail_discard="event_id graph_position kind operator outbox_id previous_attempts previous_last_error previous_status run_id",
        ),
        "output_record_accepted": _spec(
            "output_record_accepted",
            projection="attempt_number base_snapshot_id candidate_id candidate_record_id candidate_record_ids cleanup_applied_event_id cleanup_id evaluated_record_ids evidence file_state_record_id file_state_record_ids outcome patch_bundle_id paths paths_manifest_ref port producer_node_id provenance record_id record_kind record_type schema snapshot_id superseded_by_record_id supersedes_record_id supersedes_task_region_id supersedes_task_region_ids task_region_id tree_snapshot_id value verdict verification_report_record_ids",
            projection_discard="acceptance_identity cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position payload position producer_port run_id schema_version superseded_pending",
            light="attempt_number base_snapshot_id candidate_id candidate_record_id candidate_record_ids cleanup_id evaluated_record_ids file_state_record_id file_state_record_ids outcome port producer_node_id record_id record_kind record_type schema supersedes_record_id supersedes_task_region_id supersedes_task_region_ids task_region_id verdict",
            light_discard="acceptance_identity cleanup_applied_event_id cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at evidence git graph_position patch_bundle_id paths paths_manifest_ref payload position producer_port provenance run_id schema_version snapshot_id superseded_by_record_id superseded_pending tree_snapshot_id value verification_report_record_ids",
            summary="attempt_number base_snapshot_id candidate_id candidate_record_id candidate_record_ids cleanup_applied_event_id cleanup_id evaluated_record_ids evidence file_state_record_id file_state_record_ids outcome patch_bundle_id payload port producer_node_id provenance record_id record_kind record_type run_id schema snapshot_id superseded_by_record_id supersedes_record_id supersedes_task_region_id supersedes_task_region_ids task_region_id tree_snapshot_id value verdict",
            summary_discard="acceptance_identity cleanup_excluded_paths cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at git graph_position paths paths_manifest_ref position producer_port schema_version superseded_pending verification_report_record_ids",
            node_detail="attempt_number base_snapshot_id candidate_id candidate_record_id candidate_record_ids evaluated_record_ids file_state_record_ids outcome patch_bundle_id paths paths_manifest_ref port producer_node_id record_id record_kind schema supersedes_record_id task_region_id verdict",
            node_detail_discard="acceptance_identity cleanup_applied_event_id cleanup_excluded_paths cleanup_id cleanup_reason compromised compromised_paths compromised_snapshot_deleted created_at evidence file_state_record_id git graph_position payload position producer_port provenance record_type run_id schema_version snapshot_id superseded_by_record_id superseded_pending supersedes_task_region_id supersedes_task_region_ids tree_snapshot_id value verification_report_record_ids",
        ),
        "oversight_decision_recorded": _spec(
            "oversight_decision_recorded",
            projection="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id task_region_id",
            projection_discard="run_id scope",
            light="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id task_region_id",
            light_discard="run_id scope",
            summary="appeal_node_id appeal_type appealed_node_id candidate_id decider decision decision_type expires_at gate_id membership node_id reason record_id run_id task_region_id",
            summary_discard="scope",
            node_detail="candidate_id decider decision decision_type expires_at membership node_id reason record_id task_region_id",
            node_detail_discard="appeal_node_id appeal_type appealed_node_id gate_id run_id scope",
        ),
        "plan_region_marked_suspect": _spec(
            "plan_region_marked_suspect",
            projection="node_id node_ids reason region_node_ids",
            projection_discard="region_id",
            light="node_id reason region_id",
            light_discard="node_ids region_node_ids",
            summary="node_id node_ids reason region_id region_node_ids",
            node_detail="node_id reason",
            node_detail_discard="node_ids region_id region_node_ids",
        ),
        "requirement_revision_recorded": _spec(
            "requirement_revision_recorded",
            projection="active authority_required_reason behavior_change change_classification classification explicit_authority_required id new_behavior node_id patch_id previous_version_id proposal_id requirement requirement_id requirement_version_id requires_authority revision_id revision_index revision_type semantic_change validation_strengthening version_id",
            projection_discard="run_id",
            light="active authority_required_reason behavior_change change_classification classification explicit_authority_required id new_behavior node_id patch_id previous_version_id proposal_id requirement requirement_id requirement_version_id requires_authority revision_id revision_index revision_type semantic_change validation_strengthening version_id",
            light_discard="run_id",
            summary="active authority_required_reason behavior_change change_classification classification explicit_authority_required id new_behavior node_id patch_id previous_version_id proposal_id requirement requirement_id requirement_version_id requires_authority revision_id revision_index revision_type run_id semantic_change validation_strengthening version_id",
            node_detail="id node_id requirement requirement_id",
            node_detail_discard="active authority_required_reason behavior_change change_classification classification explicit_authority_required new_behavior patch_id previous_version_id proposal_id requirement_version_id requires_authority revision_id revision_index revision_type run_id semantic_change validation_strengthening version_id",
        ),
        "revision_created": _spec(
            "revision_created",
            projection="node verifier_node worker_node",
            light="verifier_node worker_node",
            light_discard="node",
            summary="node verifier_node worker_node",
            node_detail="",
            node_detail_discard="node verifier_node worker_node",
        ),
        "run_lifecycle_changed": _spec(
            "run_lifecycle_changed",
            projection="command_type from_state node_id pause_kind reason recovery_of_node_id recovery_of_record_id recovery_reason to_state trigger",
            projection_discard="continuation_pause_obligation_id continuation_request_id error_detail lifecycle_obligation_id patch_id",
            light="command_type from_state node_id patch_id reason recovery_of_node_id recovery_of_record_id recovery_reason to_state trigger",
            light_discard="continuation_pause_obligation_id continuation_request_id error_detail lifecycle_obligation_id pause_kind",
            summary="command_type from_state node_id patch_id reason recovery_of_node_id recovery_of_record_id recovery_reason to_state trigger",
            summary_discard="continuation_pause_obligation_id continuation_request_id error_detail lifecycle_obligation_id pause_kind",
            node_detail="command_type from_state node_id reason recovery_of_node_id recovery_of_record_id recovery_reason to_state trigger",
            node_detail_discard="continuation_pause_obligation_id continuation_request_id error_detail lifecycle_obligation_id patch_id pause_kind",
        ),
        "runtime_retry_scheduled": _same(
            "runtime_retry_scheduled",
            "generation health_evidence_record_id lease_id node_id policy reason retry_not_before",
            discard="retry_after_seconds",
        ),
        "validation_environment_blockage_resolution_requested": _same(
            "validation_environment_blockage_resolution_requested",
            "commit_sha execution_id node_id recovery_id resolution_id snapshot_id snapshot_ref snapshot_selection tree_sha",
        ),
        "validation_environment_blockage_resolved": _same(
            "validation_environment_blockage_resolved",
            "commit_sha execution_id node_id recovery_id resolution_id snapshot_id snapshot_ref snapshot_selection tree_sha",
        ),
        "runner_baseline_recorded": _spec(
            "runner_baseline_recorded",
            projection="baseline_commit_sha baseline_snapshot_id baseline_snapshot_ref baseline_tree_sha boundary_hash boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence entries execution_budget_seconds execution_id lease_base_snapshot_id lease_generation lease_id node_id",
            light="baseline_snapshot_id baseline_tree_sha execution_id lease_generation lease_id node_id",
            light_discard="baseline_commit_sha baseline_snapshot_ref boundary_hash boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence entries execution_budget_seconds lease_base_snapshot_id",
            summary="baseline_snapshot_id baseline_tree_sha execution_id lease_generation lease_id node_id",
            summary_discard="baseline_commit_sha baseline_snapshot_ref boundary_hash boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence entries execution_budget_seconds lease_base_snapshot_id",
            node_detail="baseline_snapshot_id baseline_tree_sha execution_id lease_generation lease_id node_id",
            node_detail_discard="baseline_commit_sha baseline_snapshot_ref boundary_hash boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence entries execution_budget_seconds lease_base_snapshot_id",
        ),
        "runner_boundary_manifest_recorded": _spec(
            "runner_boundary_manifest_recorded",
            projection="chunk_count chunk_index entries entry_count manifest_hash",
            light="chunk_count chunk_index entry_count manifest_hash",
            light_discard="entries",
            summary="chunk_count chunk_index entry_count manifest_hash",
            summary_discard="entries",
            node_detail="",
            node_detail_discard="chunk_count chunk_index entries entry_count manifest_hash",
        ),
        "runner_execution_budget_exhausted": _same(
            "runner_execution_budget_exhausted",
            "deadline_at execution_id lease_generation lease_id node_id",
        ),
        "runner_close_requested": _same(
            "runner_close_requested",
            "close_request_id close_timeout_seconds execution_id lease_generation lease_id node_id",
        ),
        "runner_submission_staged": _spec(
            "runner_submission_staged",
            projection="base_snapshot_id boundary_entries boundary_hash boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence close_request_id close_timeout_seconds complete_node disposition execution_id idempotency_key is_mutating lease_generation lease_id new_state node_id observed_graph_position owns_file_state_snapshot payload payload_hash payload_ref payload_size_bytes staged_commit_sha staged_snapshot_id staged_snapshot_ref staged_tree_sha validation_witness",
            projection_discard="decision_answer_receipt_ref",
            light="boundary_hash disposition execution_id lease_generation lease_id node_id payload_hash payload_size_bytes",
            light_discard="base_snapshot_id boundary_entries boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence close_request_id close_timeout_seconds complete_node decision_answer_receipt_ref idempotency_key is_mutating new_state observed_graph_position owns_file_state_snapshot payload payload_ref staged_commit_sha staged_snapshot_id staged_snapshot_ref staged_tree_sha validation_witness",
            summary="boundary_hash disposition execution_id lease_generation lease_id node_id payload_hash payload_size_bytes",
            summary_discard="base_snapshot_id boundary_entries boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence close_request_id close_timeout_seconds complete_node decision_answer_receipt_ref idempotency_key is_mutating new_state observed_graph_position owns_file_state_snapshot payload payload_ref staged_commit_sha staged_snapshot_id staged_snapshot_ref staged_tree_sha validation_witness",
            node_detail="boundary_hash disposition execution_id lease_generation lease_id node_id payload_hash payload_size_bytes",
            node_detail_discard="base_snapshot_id boundary_entries boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence close_request_id close_timeout_seconds complete_node decision_answer_receipt_ref idempotency_key is_mutating new_state observed_graph_position owns_file_state_snapshot payload payload_ref staged_commit_sha staged_snapshot_id staged_snapshot_ref staged_tree_sha validation_witness",
        ),
        "runner_completion_witnessed": _spec(
            "runner_completion_witnessed",
            projection="boundary_entries boundary_hash boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence close_request_id disposition execution_id final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha lease_generation lease_id node_id runner_return_kind staged_boundary_hash staged_commit_sha staged_payload_hash staged_payload_size_bytes staged_snapshot_id staged_snapshot_ref staged_tree_sha",
            light="boundary_hash close_request_id disposition execution_id lease_generation lease_id node_id runner_return_kind staged_boundary_hash staged_payload_hash",
            light_discard="boundary_entries boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha staged_commit_sha staged_payload_size_bytes staged_snapshot_id staged_snapshot_ref staged_tree_sha",
            summary="boundary_hash close_request_id disposition execution_id lease_generation lease_id node_id runner_return_kind staged_boundary_hash staged_payload_hash",
            summary_discard="boundary_entries boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha staged_commit_sha staged_payload_size_bytes staged_snapshot_id staged_snapshot_ref staged_tree_sha",
            node_detail="boundary_hash close_request_id disposition execution_id lease_generation lease_id node_id runner_return_kind staged_boundary_hash staged_payload_hash",
            node_detail_discard="boundary_entries boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha staged_commit_sha staged_payload_size_bytes staged_snapshot_id staged_snapshot_ref staged_tree_sha",
        ),
        "runner_boundary_mismatch": _spec(
            "runner_boundary_mismatch",
            projection="authorized_cache_roots boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence execution_id final_boundary_entries final_boundary_hash final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha lease_generation lease_id legacy_cache_root_paths node_id observed_cache_roots reason staged_boundary_hash",
            light="execution_id final_boundary_hash lease_generation lease_id node_id reason staged_boundary_hash",
            light_discard="authorized_cache_roots boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_boundary_entries final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha legacy_cache_root_paths observed_cache_roots",
            summary="boundary_manifest_ref execution_id final_boundary_entries final_boundary_hash final_tree_sha lease_generation lease_id node_id reason staged_boundary_hash",
            summary_discard="authorized_cache_roots cache_authority_hash cache_roots cache_status_evidence final_commit_sha final_snapshot_id final_snapshot_ref legacy_cache_root_paths observed_cache_roots",
            node_detail="execution_id final_boundary_hash lease_generation lease_id node_id reason staged_boundary_hash",
            node_detail_discard="authorized_cache_roots boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_boundary_entries final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha legacy_cache_root_paths observed_cache_roots",
        ),
        "runner_recovery_requested": _spec(
            "runner_recovery_requested",
            projection="authorized_cache_roots baseline_snapshot_id baseline_tree_sha boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence error_detail execution_id final_boundary_entries final_boundary_hash final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha first_error_detail lease_generation lease_id legacy_cache_root_paths max_attempts node_id observed_cache_roots paths reason recovery_commit_sha recovery_id recovery_scope recovery_snapshot_id recovery_snapshot_ref retry_after_recovery",
            light="error_detail execution_id lease_generation lease_id node_id reason recovery_id",
            light_discard="authorized_cache_roots baseline_snapshot_id baseline_tree_sha boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_boundary_entries final_boundary_hash final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha first_error_detail legacy_cache_root_paths max_attempts observed_cache_roots paths recovery_commit_sha recovery_scope recovery_snapshot_id recovery_snapshot_ref retry_after_recovery",
            summary="error_detail execution_id lease_generation lease_id node_id reason recovery_id",
            summary_discard="authorized_cache_roots baseline_snapshot_id baseline_tree_sha boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_boundary_entries final_boundary_hash final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha first_error_detail legacy_cache_root_paths max_attempts observed_cache_roots paths recovery_commit_sha recovery_scope recovery_snapshot_id recovery_snapshot_ref retry_after_recovery",
            node_detail="error_detail execution_id lease_generation lease_id node_id reason recovery_id",
            node_detail_discard="authorized_cache_roots baseline_snapshot_id baseline_tree_sha boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence final_boundary_entries final_boundary_hash final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha first_error_detail legacy_cache_root_paths max_attempts observed_cache_roots paths recovery_commit_sha recovery_scope recovery_snapshot_id recovery_snapshot_ref retry_after_recovery",
        ),
        "runner_recovery_completed": _spec(
            "runner_recovery_completed",
            projection="baseline_snapshot_id baseline_tree_sha disposition execution_id lease_generation lease_id node_id proof_hash recovery_id recovery_scope removed_paths requested_paths restored_paths",
            light="disposition execution_id lease_generation lease_id node_id proof_hash recovery_id",
            light_discard="baseline_snapshot_id baseline_tree_sha recovery_scope removed_paths requested_paths restored_paths",
            summary="disposition execution_id lease_generation lease_id node_id proof_hash recovery_id",
            summary_discard="baseline_snapshot_id baseline_tree_sha recovery_scope removed_paths requested_paths restored_paths",
            node_detail="disposition execution_id lease_generation lease_id node_id proof_hash recovery_id",
            node_detail_discard="baseline_snapshot_id baseline_tree_sha recovery_scope removed_paths requested_paths restored_paths",
        ),
        "runner_execution_finalized": _same(
            "runner_execution_finalized",
            "boundary_entries boundary_hash boundary_manifest_ref cache_authority_hash cache_roots cache_status_evidence disposition execution_id final_commit_sha final_snapshot_id final_snapshot_ref final_tree_sha lease_generation lease_id node_id",
        ),
        "session_state_changed": _spec(
            "session_state_changed",
            projection="carryover_record_id node_id session_id state",
            projection_discard="lease_generation",
            light="lease_generation node_id session_id state",
            light_discard="carryover_record_id",
            summary="lease_generation node_id session_id state",
            summary_discard="carryover_record_id",
            node_detail="lease_generation node_id session_id state",
            node_detail_discard="carryover_record_id",
        ),
        "support_evidence_recorded": _spec(
            "support_evidence_recorded",
            projection="confidence edge_id evidence_id requirement_id requirement_version_id stale_reason status support_id version_id",
            projection_discard="run_id",
            light="confidence edge_id evidence_id requirement_id requirement_version_id stale_reason status support_id version_id",
            light_discard="run_id",
            summary="confidence edge_id evidence_id requirement_id requirement_version_id run_id stale_reason status support_id version_id",
            node_detail="edge_id requirement_id",
            node_detail_discard="confidence evidence_id requirement_version_id run_id stale_reason status support_id version_id",
        ),
        "task_revision_exhausted": _same(
            "task_revision_exhausted", "revision source_record_ids unit_id"
        ),
        "task_builder_checkpointed": _same(
            "task_builder_checkpointed",
            "boundary_hash changed_path_count changed_paths commit_sha execution_id lease_generation lease_id node_id paused reason report revision snapshot_id snapshot_ref tree_sha unit_id",
        ),
        "task_revision_opened": _same(
            "task_revision_opened",
            "base_candidate_id base_snapshot_id next_candidate_id reason revision source_record_ids unit_id",
        ),
        "task_revision_directive_applied": _same(
            "task_revision_directive_applied",
            "budget_extension decider directive_record_id guidance source unit_id",
        ),
        "task_revision_escalated": _same("task_revision_escalated", "escalation_node_id unit_id"),
        "task_unit_closed": _same(
            "task_unit_closed", "accepted_by accepted_candidate_id decider reason revision unit_id"
        ),
        "task_unit_declared": _same(
            "task_unit_declared",
            "candidate_id_prefix crash_budget evaluator_node_ids revision_budget task_region_id unit_id worker_node_id",
        ),
        "verification_failed": _spec(
            "verification_failed",
            projection="candidate_id evidence node_id outcome record_id task_region_id value verifier_node_id",
            light="candidate_id node_id outcome record_id task_region_id verifier_node_id",
            light_discard="evidence value",
            summary="candidate_id evidence node_id outcome record_id task_region_id value verifier_node_id",
            node_detail="candidate_id node_id outcome record_id task_region_id",
            node_detail_discard="evidence value verifier_node_id",
        ),
        "verification_passed": _spec(
            "verification_passed",
            projection="candidate_id evidence node_id outcome record_id task_region_id value verifier_node_id",
            light="candidate_id node_id outcome record_id task_region_id verifier_node_id",
            light_discard="evidence value",
            summary="candidate_id evidence node_id outcome record_id task_region_id value verifier_node_id",
            node_detail="candidate_id node_id outcome record_id task_region_id",
            node_detail_discard="evidence value verifier_node_id",
        ),
    }
)


def validate_event_payload_specs(
    payload_models: Mapping[str, type[BaseModel]],
    payload_specs: Mapping[str, EventPayloadSpec],
) -> None:
    missing = payload_models.keys() - payload_specs.keys()
    if missing:
        raise ValueError(f"missing payload specs: {', '.join(sorted(missing))}")
    stale = payload_specs.keys() - payload_models.keys()
    if stale:
        raise ValueError(f"stale payload specs: {', '.join(sorted(stale))}")
    mismatched = [
        event_type
        for event_type, model in payload_models.items()
        if payload_specs[event_type].model is not model
    ]
    if mismatched:
        raise ValueError(f"payload spec model mismatch: {', '.join(sorted(mismatched))}")


validate_event_payload_specs(EVENT_PAYLOAD_MODELS, EVENT_PAYLOAD_SPECS)


def generated_payload_fields(mode: RetentionMode) -> tuple[str, ...]:
    fields: set[str] = set()
    for spec in EVENT_PAYLOAD_SPECS.values():
        fields.update(getattr(spec, mode))
    return tuple(sorted(fields))


GRAPH_PROJECTION_PAYLOAD_FIELDS = generated_payload_fields("projection")
LIGHT_GRAPH_PAYLOAD_FIELDS = generated_payload_fields("light")
SUMMARY_REBUILD_PAYLOAD_FIELDS = generated_payload_fields("summary")
NODE_DETAIL_PAYLOAD_FIELDS = generated_payload_fields("node_detail")
