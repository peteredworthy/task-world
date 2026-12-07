"""Task-unit topology for a planner patch, before it is accepted.

Only the durable routine snapshot enables this behavior.  Legacy runs and
historical event replay do not acquire units retroactively.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, cast

from orchestrator.graph.models import PatchEnvelope, PatchOp, TaskUnitDeclaredPayload
from orchestrator.graph.patch_validator import iter_patch_node_payloads
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    node_kinds_view,
    node_roles_view,
    node_task_regions_view,
    output_record_payloads_view,
    task_units_view,
)
from orchestrator.graph.retry_policy import DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS
from orchestrator.graph.models import CandidateRecord


class PatchTaskUnitError(ValueError):
    """A patch cannot be represented as fixed candidate-bound units."""


def suppress_unaccepted_unit_binding(
    projection: GraphProjection, producer_node_id: str, target_node_id: str, payload: dict[str, Any]
) -> bool:
    """External consumers see only evidence from a closed unit's accepted revision."""
    for facts in task_units_view(projection).values():
        unit = facts.unit
        if producer_node_id not in unit.member_node_ids or target_node_id in unit.member_node_ids:
            continue
        if unit.status != "closed" or facts.latest_candidate_id != unit.accepted_candidate_id:
            return True
        record_id = facts.latest_candidate_record_id
        records = output_record_payloads_view(projection)
        accepted = records.get(record_id) if record_id is not None else None
        if (
            not isinstance(accepted, CandidateRecord)
            or accepted.producer_node_id != unit.worker_node_id
            or accepted.candidate_id != unit.accepted_candidate_id
            or accepted.task_region_id not in {None, facts.unit_id}
        ):
            return True
        if payload.get("record_type") == "candidate":
            return payload.get("record_id") != accepted.record_id

        candidate_id = payload.get("candidate_id")
        if candidate_id not in {accepted.candidate_id, accepted.record_id}:
            return True
        # Evaluator callbacks carry citations of their actual bound candidate.
        # Those exact records outrank the similarly named logical ID: an old
        # record ID can equal a later revision's logical ID.
        cited = payload.get("candidate_record_id")
        cited_many = payload.get("candidate_record_ids")
        cited_records = cast(list[object], cited_many) if isinstance(cited_many, list) else []
        if isinstance(cited, str):
            return cited != accepted.record_id or (
                bool(cited_records) and accepted.record_id not in cited_records
            )
        if cited_records:
            return cited_records != [accepted.record_id] and not (
                candidate_id == accepted.record_id and accepted.record_id in cited_records
            )
        if payload.get("record_id") in accepted.file_state_record_ids:
            return False
        # For records without explicit citations, a colliding record ID cannot
        # be interpreted as the current unit's logical candidate ID.
        colliding_record = records.get(candidate_id) if isinstance(candidate_id, str) else None
        return isinstance(colliding_record, CandidateRecord) and colliding_record != accepted
    return False


def suppress_unit_failure_binding(
    projection: GraphProjection, producer_node_id: str, target_node_id: str, payload: dict[str, Any]
) -> bool:
    """Keep unit evaluation failures out of corrective planner inputs."""
    if (
        node_kinds_view(projection).get(target_node_id) != "gap_planner"
        and node_roles_view(projection).get(target_node_id) != "gap_planner"
    ):
        return False
    if not any(
        producer_node_id in facts.unit.evaluator_node_ids
        for facts in task_units_view(projection).values()
    ):
        return False
    record_type = payload.get("record_type")
    value = payload.get("value")
    return (record_type == "verification_report" and payload.get("outcome") == "failed") or (
        record_type == "check_result"
        and isinstance(value, dict)
        and cast(dict[str, Any], value).get("status") in {"failed", "timeout"}
    )


def scope_run_obligations(ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Do not let workflow-wide final checks or audit belong to a task region."""
    result = deepcopy(ops)
    candidate_targets = {
        op.get("to_node_id")
        for op in result
        if op.get("op") == "create_edge" and op.get("from_port") == "candidate"
    }
    for op in result:
        for _name, _key, node in iter_patch_node_payloads([op]):
            if (
                node.get("semantic_stage") in {"final_acceptance", "final_audit", "final_gate"}
                or (node.get("kind") == "final_gate")
                or (
                    node.get("kind") == "check"
                    and node.get("role") == "invariant_gate"
                    and node.get("node_id") not in candidate_targets
                )
            ):
                for key in ("task_region_id", "step_id", "task_id"):
                    node.pop(key, None)
                    op.pop(key, None)
    return result


def _candidate_selector(selector: Any, old_id: str, new_id: str) -> None:
    if not isinstance(selector, dict):
        return
    typed_selector = cast(dict[str, Any], selector)
    if typed_selector.get("record_type") in {"candidate", "any_of"}:
        selected = typed_selector.get("record_id")
        if selected is not None and selected not in {old_id, new_id}:
            raise PatchTaskUnitError("candidate evaluator selector names a different candidate")
        # The source is one fixed worker. A specific first candidate would
        # strand all later revisions, so retain the type constraint but let
        # each revision bind its own candidate.
        typed_selector.pop("record_id", None)
    nested = typed_selector.get("selectors")
    if isinstance(nested, list):
        for item in cast(list[Any], nested):
            _candidate_selector(item, old_id, new_id)


def _prefixes_collide(left: str, right: str) -> bool:
    if left == right:
        return True
    if left.startswith(right):
        return left[len(right) :].isdigit()
    if right.startswith(left):
        return right[len(left) :].isdigit()
    return False


def plan_patch_task_units(
    patch: PatchEnvelope, projection: GraphProjection
) -> tuple[PatchEnvelope, list[TaskUnitDeclaredPayload]]:
    """Choose fixed membership from the patch's concrete candidate edges.

    The only executable write candidates admitted in enabled mode have an
    independent, same-patch verifier. Every directly candidate-bound check and
    verifier belongs to the same task region. No graph fact is emitted until
    all topology and identity checks have succeeded.
    """
    ops = [op.model_dump(mode="json", exclude_none=True) for op in patch.ops]
    node_entries = iter_patch_node_payloads(ops)
    nodes = {node.get("node_id"): node for _, _, node in node_entries}
    edges = [op for op in ops if op.get("op") == "create_edge"]
    prefixes = [facts.unit.candidate_id_prefix for facts in task_units_view(projection).values()]
    candidate_ids = {
        record.candidate_id
        for record in output_record_payloads_view(projection).values()
        if isinstance(record, CandidateRecord)
    }
    declarations: list[TaskUnitDeclaredPayload] = []
    regions: set[str] = set()
    for _, _, worker in node_entries:
        if worker.get("kind") != "worker":
            continue
        outputs = worker.get("outputs")
        if isinstance(outputs, list) and not any(
            isinstance(port, dict) and cast(dict[str, Any], port).get("port") == "candidate"
            for port in cast(list[Any], outputs)
        ):
            continue  # Semantic discovery produces an artifact, not a candidate.
        worker_id = worker.get("node_id")
        candidate_edges = [
            edge
            for edge in edges
            if edge.get("from_node_id") == worker_id and edge.get("from_port") == "candidate"
        ]
        evaluator_edges = [
            edge
            for edge in candidate_edges
            if nodes.get(edge.get("to_node_id"), {}).get("kind") in {"verifier", "check"}
            or (
                isinstance(edge.get("to_node_id"), str)
                and node_kinds_view(projection).get(edge["to_node_id"]) in {"verifier", "check"}
            )
        ]
        if (
            worker.get("access_mode") != "write"
            and not evaluator_edges
            and worker.get("role") == "discovery"
            and not isinstance(outputs, list)
        ):
            continue  # Standalone read-only discovery is not a task candidate.
        region_id = worker.get("task_region_id")
        if not isinstance(worker_id, str) or not isinstance(region_id, str) or not region_id:
            raise PatchTaskUnitError("candidate worker requires its own task region")
        if region_id in regions:
            raise PatchTaskUnitError(f"task unit region has multiple workers: {region_id}")
        regions.add(region_id)
        if any(
            existing_region == region_id
            and node_kinds_view(projection).get(existing_id) in {"verifier", "check"}
            for existing_id, existing_region in node_task_regions_view(projection).items()
        ):
            raise PatchTaskUnitError("task unit evaluators must be created with its worker")
        evaluator_ids: list[str] = []
        for edge in candidate_edges:
            target_id = edge.get("to_node_id")
            target = nodes.get(target_id)
            if target is None:
                # Candidate edges to existing work cannot form an atomic unit.
                if isinstance(target_id, str) and node_kinds_view(projection).get(target_id) in {
                    "verifier",
                    "check",
                }:
                    raise PatchTaskUnitError("candidate evaluator must be created with its worker")
                continue
            if target.get("kind") not in {"verifier", "check"}:
                continue
            if target.get("semantic_stage") in {"final_acceptance", "final_audit"}:
                continue
            if target.get("task_region_id") != region_id:
                raise PatchTaskUnitError("candidate evaluator must share its worker task region")
            if (
                edge.get("required", True) is not True
                or edge.get("dependency_type", "input_binding") != "input_binding"
                or edge.get("to_port") != "candidate_under_test"
            ):
                raise PatchTaskUnitError(
                    "candidate evaluator requires a required candidate_under_test input binding"
                )
            if not isinstance(target_id, str):
                raise PatchTaskUnitError("candidate evaluator requires a node id")
            if target_id not in evaluator_ids:
                evaluator_ids.append(target_id)
        if any(
            edge.get("to_node_id") in evaluator_ids
            and edge.get("from_port") == "candidate"
            and edge.get("from_node_id") != worker_id
            for edge in edges
        ):
            raise PatchTaskUnitError("candidate evaluator cannot bind a different worker")
        if worker.get("access_mode") == "write" and not any(
            nodes[evaluator_id].get("kind") == "verifier" for evaluator_id in evaluator_ids
        ):
            raise PatchTaskUnitError("candidate worker requires an independent same-patch verifier")
        if any(
            node.get("task_region_id") == region_id
            and node.get("kind") in {"verifier", "check"}
            and node.get("node_id") not in evaluator_ids
            for _, _, node in node_entries
        ):
            raise PatchTaskUnitError("task-region evaluators must bind the worker candidate")
        member_ids = {worker_id, *evaluator_ids}
        if any(nodes[member_id].get("state") != "planned" for member_id in member_ids):
            raise PatchTaskUnitError("task unit members must be created in planned state")
        if any(
            edge.get("dependency_type") == "state_dependency"
            and edge.get("required", True) is not False
            and edge.get("to_node_id") in member_ids
            and (edge.get("from_node_id") in member_ids or edge.get("from_node_id") == "*")
            for edge in edges
        ):
            raise PatchTaskUnitError("task unit members cannot depend on each other's completion")
        original = worker.get("candidate_id")
        if not isinstance(original, str) or not original:
            original = f"candidate-{worker_id}"
        prefix = original[:-1] if original.endswith("-1") else f"{original}-"
        if any(_prefixes_collide(prefix, existing) for existing in prefixes) or any(
            candidate.startswith(prefix) and candidate[len(prefix) :].isdigit()
            for candidate in candidate_ids
        ):
            raise PatchTaskUnitError(f"task unit candidate prefix is already in use: {prefix}")
        prefixes.append(prefix)
        current = f"{prefix}1"
        worker["candidate_id"] = current
        budget = worker.get("max_attempts", DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS)
        if not isinstance(budget, int) or isinstance(budget, bool) or budget < 1:
            raise PatchTaskUnitError("task unit revision budget must be positive")
        worker["max_attempts"] = DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS
        worker["attempt_number"] = 1
        for evaluator_id in evaluator_ids:
            nodes[evaluator_id]["max_attempts"] = DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS
            nodes[evaluator_id]["attempt_number"] = 1
        for edge in candidate_edges:
            _candidate_selector(edge.get("accepted_record_selector"), original, current)
        declarations.append(
            TaskUnitDeclaredPayload(
                unit_id=region_id,
                task_region_id=region_id,
                worker_node_id=worker_id,
                evaluator_node_ids=evaluator_ids,
                candidate_id_prefix=prefix,
                revision_budget=budget,
                crash_budget=DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS,
            )
        )
    return patch.model_copy(
        update={"ops": [PatchOp.model_validate(op) for op in ops]}
    ), declarations
