"""Versioned task template, evidence-bound proposals and completion proof.

The planner only selects work. Task and command identities, reviewer obligations
and snapshot selection are assigned by the compiler.
"""

from __future__ import annotations
import shlex
from typing import Any

from orchestrator.config import (
    CodingProgram,
    CodingWork,
    CodingProposal,
    CodingReview,
    SemanticArtifactSchemaConfig,
    StepConfig,
    TaskConfig,
    program_digest,
)
from orchestrator.graph.models import (
    RoutineSnapshotRecord,
    CandidateRecord,
    CheckResultRecord,
    VerificationReportRecord,
    SemanticArtifactRecord,
    FileStateRecord,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    check_results_view,
    edge_by_id,
    output_record_payload_view,
    output_record_payloads_view,
    task_units_view,
    input_bindings_for_node_view,
    node_payload_view,
    node_states_view,
    file_state_records_view,
)
from orchestrator.graph.task_identity import task_region_id
from orchestrator.graph.verification_assessment import declared_grade_failures


def delivery_contracts() -> list[SemanticArtifactSchemaConfig]:
    plan = CodingProposal.model_json_schema()
    plan["properties"]["work"] = plan.pop("$defs")["CodingWork"]
    return [
        SemanticArtifactSchemaConfig(
            schema_id="integration",
            version=1,
            semantic_role="Result of the public cross-feature check on the reviewed candidate.",
            json_schema={
                "type": "object",
                "properties": {
                    "passed": {"type": "boolean"},
                    "reason": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "observation": {"type": "object", "maxProperties": 32},
                },
                "required": ["passed", "reason"],
                "additionalProperties": False,
            },
        ),
        SemanticArtifactSchemaConfig(
            schema_id="proposal",
            version=1,
            semantic_role=(
                "Choose one new change. State a testable local objective and specific paths. "
                "Copy required_needs into needs, omit checks and cite every source alias. "
                "Covers means contributes. An assigned feature stays open until audit. "
                "Use finish to request audit only when this change should complete the whole spec. "
                "Address any failed audit or integration finding."
            ),
            json_schema=plan,
        ),
        SemanticArtifactSchemaConfig(
            schema_id="inspection",
            version=1,
            semantic_role="Inspect the assigned paths on this tree. Report concrete observations with their paths.",
            json_schema={
                "type": "object",
                "properties": {
                    "observations": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 24,
                        "items": {"type": "string", "minLength": 1, "maxLength": 512},
                    }
                },
                "required": ["observations"],
                "additionalProperties": False,
            },
        ),
        SemanticArtifactSchemaConfig(
            schema_id="audit",
            version=1,
            semantic_role=(
                "Inspect the accepted tree against the full specification and every requirement. "
                "Give one independent product verdict. For a failure, identify the missing behavior "
                "and concrete evidence in reason. Return the supplied coverage digest and every "
                "source alias. Letter grades apply only during individual task reviews."
            ),
            json_schema=CodingReview.model_json_schema(),
        ),
    ]


def compile_delivery(program: CodingProgram, config: dict[str, Any]) -> dict[str, Any]:
    contracts = {c.schema_id: c for c in delivery_contracts()}
    nodes: dict[str, Any] = {}

    def add(key: str, kind: str, agent: str) -> None:
        contract = contracts[kind]
        digest = program_digest({"meaning": contract.semantic_role, "schema": contract.json_schema})
        nodes[key] = {
            "node": key,
            "handler": "agent",
            "reply": "semantic_artifact",
            "ports": {},
            "output": "data",
            "contract": kind,
            "digest": digest,
            "objective": contract.semantic_role,
            "parameters": {},
            "agent": agent,
            "purpose": kind,
        }

    add("inspect", "inspection", program.reviewer)
    template = nodes.pop("inspect")
    template.pop("purpose")
    if not program.work:
        nodes["inventory"] = {
            **template,
            "node": "inventory",
            "objective": "Inspect entry points, shared and independent mutation paths, and existing tests for the requested change.",
            "include_specification": True,
        }
        for i in range(program.max_decisions):
            add(f"plan-{i + 1}", "proposal", program.planner)
            if program.integration_command:
                if program.parallel_audit:
                    add(f"audit-{i + 1}", "audit", program.reviewer)
                    nodes[f"audit-{i + 1}"]["review_count"] = i + 1
                key = f"integration-{i + 1}"
                add(key, "integration", program.reviewer)
                op = nodes[key]
                op.pop("agent")
                op.pop("purpose")
                op.update(
                    handler="command",
                    binding=program.integration_command,
                    command=config["_program_commands"][program.integration_command],
                    accepted_candidate=True,
                )
        nodes["plan-1"]["ports"] = {
            "inventory": {"from": "inventory.data", "contract": "inspection"}
        }
    if not program.parallel_audit:
        add("audit", "audit", program.reviewer)
    return {
        "version": 1,
        "preset": program.preset,
        "audit_replanning": not program.work,
        "nodes": nodes,
        "inspection_template": template,
        "definition": program.model_dump(mode="json"),
        "specification": config.get("feature_spec_content", ""),
        "commands": config["_program_commands"],
        "timeout": config["acceptance_command_timeout_seconds"],
        "result": {"from": "audit.data", "contract": "audit"},
    }


def delivery_operation(definition: dict[str, Any], key: str) -> dict[str, Any] | None:
    """Fresh serial reviews reuse the frozen audit contract, with a new node identity."""
    nodes: dict[str, dict[str, Any]] = definition["nodes"]
    if key in nodes:
        return nodes[key]
    if definition.get("audit_replanning") and "audit" in nodes and key.startswith("audit-"):
        for count in range(2, definition["definition"]["max_decisions"] + 1):
            if key == f"audit-{count}":
                return {**nodes["audit"], "node": key}
    return None


def audit_key(
    projection: GraphProjection, definition: dict[str, Any], work: list[CodingWork]
) -> str:
    """The original serial audit is tied to its predecessor, even after more work."""
    original = node_payload_view(projection, "program-audit")
    if definition["definition"]["parallel_audit"] or (
        original
        and work
        and original.get("base_snapshot_region_id") != task_region_id("delivery", work[-1].key)
    ):
        return f"audit-{len(work)}"
    return "audit"


def inspection_operations(definition: dict[str, Any], work: CodingWork) -> list[dict[str, Any]]:
    return [
        {
            **definition["inspection_template"],
            "node": f"inspect-{work.key}-{i}",
            "objective": question,
            "parameters": {"scope": work.scope, "work": work.objective},
        }
        for i, question in enumerate(work.inspections)
    ]


def delivery_task(definition: dict[str, Any], work: CodingWork) -> tuple[StepConfig, TaskConfig]:
    program = CodingProgram.model_validate(definition["definition"])
    duties = [
        {
            "id": name,
            "desc": program.local_requirement(name, work),
            "priority": "expected" if name in program.expected else "critical",
        }
        for name in work.covers
    ]
    names = work.checks or program.checks
    checks = [
        {"id": name, "cmd": shlex.join(definition["commands"][name]["argv"])} for name in names
    ]
    task = TaskConfig.model_validate(
        {
            "id": work.key,
            "title": work.objective,
            "task_context": work.objective,
            "requirements": duties,
            "implementation_paths": work.scope,
            "verifier": {"rubric": [{"id": d["id"], "text": d["desc"]} for d in duties]},
            "builder_agent": program.builder,
            "verifier_agent": program.reviewer,
            "retry": {"max_attempts": program.revision_budget},
            "auto_verify": {"items": checks},
            "acceptance_command_timeout_seconds": definition["timeout"],
        }
    )
    return StepConfig(id="delivery", title="Feature delivery", tasks=[task]), task


def delivery_definition(projection: GraphProjection) -> dict[str, Any] | None:
    snapshot = output_record_payload_view(projection, "routine-snapshot-record")
    if (
        isinstance(snapshot, RoutineSnapshotRecord)
        and snapshot.value.program
        and snapshot.value.program.get("preset") == "coding-v1"
    ):
        return snapshot.value.program
    return None


def accepted_work(projection: GraphProjection, definition: dict[str, Any]) -> list[CodingWork]:
    preset = CodingProgram.model_validate(definition["definition"])
    if preset.work:
        return preset.work
    plans = [
        r
        for r in output_record_payloads_view(projection).values()
        if isinstance(r, SemanticArtifactRecord)
        and r.value.schema_id == "proposal"
        and r.value.authority_status == "accepted"
    ]
    prior: list[CodingWork] = []
    for n, r in enumerate(sorted(plans, key=lambda x: x.graph_position or 0)):
        if r.producer_node_id != f"program-plan-{n + 1}":
            raise ValueError("planning decision order is inconsistent")
        proposal = CodingProposal.model_validate(r.value.content)
        preset.validate_work(proposal.work, prior, finish=proposal.finish)
        prior.append(proposal.work)
    return prior


def integration_candidate(projection: GraphProjection, node_id: str) -> FileStateRecord:
    from orchestrator.graph.verification_decision import dependent_candidate_lineage

    binding = input_bindings_for_node_view(projection, node_id).get("dependency_verification_1")
    if not binding or len(binding.record_ids) != 1:
        raise ValueError(f"{node_id}: expected one reviewed candidate")
    report = output_record_payload_view(projection, binding.record_ids[0])
    if (
        not isinstance(report, VerificationReportRecord)
        or report.outcome != "passed"
        or not report.candidate_record_id
    ):
        raise ValueError(f"{node_id}: missing passed review")
    candidate = output_record_payload_view(projection, report.candidate_record_id)
    if not isinstance(candidate, CandidateRecord):
        raise ValueError(f"{node_id}: missing candidate")
    link = dependent_candidate_lineage(projection, candidate)[-1]
    state = file_state_records_view(projection).get(link.file_state_record_id)
    if (
        not state
        or not state.git
        or state.git.tree_sha != link.tree_sha
        or state.snapshot_id != link.snapshot_id
    ):
        raise ValueError(f"{node_id}: missing exact integration snapshot")
    return state


def integration_observation(
    projection: GraphProjection, count: int
) -> SemanticArtifactRecord | None:
    key = f"program-integration-{count}"
    matches = [
        v
        for v in output_record_payloads_view(projection).values()
        if isinstance(v, SemanticArtifactRecord)
        and v.producer_node_id == key
        and v.value.schema_id == "integration"
    ]
    if not matches:
        return None
    if len(matches) != 1 or node_states_view(projection).get(key) != "completed":
        raise ValueError("integration observation is ambiguous or incomplete")
    return matches[0]


def delivery_check_receipts(
    projection: GraphProjection,
    definition: dict[str, Any],
    work: CodingWork,
    verifier: str,
    *,
    require_pass: bool,
) -> dict[str, dict[str, Any]]:
    """Resolve the same ordered candidate receipts for dispatch and final proof."""
    from orchestrator.graph.verification_decision import exact_candidate_file_state

    facts = task_units_view(projection).get(task_region_id("delivery", work.key))
    names = work.checks or definition["definition"]["checks"]
    if (
        not facts
        or len(facts.unit.evaluator_node_ids) != len(names) + 1
        or facts.unit.evaluator_node_ids[0] != verifier
    ):
        raise ValueError(f"{work.key}: missing evaluators")
    bindings = input_bindings_for_node_view(projection, verifier)
    candidate = bindings.get("candidate_under_test")
    if not candidate or candidate.record_ids != [facts.latest_candidate_record_id]:
        raise ValueError(f"{work.key}: missing current candidate")
    candidate_id = candidate.record_ids[0]
    file_id, snapshot, ref = exact_candidate_file_state(projection, candidate_id)
    proofs: dict[str, dict[str, Any]] = {}
    latest = check_results_view(projection)
    for index, name in enumerate(names):
        port = f"check_result_{index}"
        binding = bindings.get(port)
        if not binding or len(binding.record_ids) != 1:
            raise ValueError(f"{work.key}: missing {port}")
        edge = edge_by_id(projection, binding.edge_id) if binding.edge_id else None
        check = facts.unit.evaluator_node_ids[index + 1]
        receipt = output_record_payload_view(projection, binding.record_ids[0])
        current = latest.get(check)
        policy = definition["commands"][name]
        if (
            not edge
            or edge.from_node_id != check
            or edge.from_port != "check_result"
            or edge.to_node_id != verifier
            or edge.to_port != port
            or not edge.required
            or not isinstance(receipt, CheckResultRecord)
            or receipt.producer_node_id != check
            or not current
            or current.record_id != receipt.record_id
            or receipt.candidate_record_id != candidate_id
            or receipt.value.execution_snapshot_id != snapshot
            or receipt.value.execution_snapshot_ref != ref
            or file_id not in receipt.file_state_record_ids
            or receipt.value.command_id != name
            or receipt.value.command.get("argv") != policy["argv"]
            or receipt.value.timeout_seconds
            != min(policy["timeout_seconds"], definition["timeout"])
            or (require_pass and (receipt.value.status != "passed" or receipt.value.exit_code != 0))
        ):
            raise ValueError(
                f"{work.key}: {port} does not prove the bound candidate and invocation"
            )
        proofs[name] = {
            "record_id": receipt.record_id,
            "argv": policy["argv"],
            "exit_code": receipt.value.exit_code,
            "status": receipt.value.status,
            "duration_ms": receipt.value.duration_ms,
            "snapshot": snapshot,
            "stdout": receipt.value.stdout_tail[-512:],
        }
    return proofs


def delivery_evidence(
    projection: GraphProjection,
    definition: dict[str, Any],
    *,
    review_count: int | None = None,
    planning: bool = False,
) -> dict[str, Any]:
    """Bind the original ordered units and evaluator records for this exact tree."""
    from orchestrator.graph.verification_decision import dependent_candidate_lineage

    program = CodingProgram.model_validate(definition["definition"])
    records = output_record_payloads_view(projection)
    units = task_units_view(projection)
    work = accepted_work(projection, definition)
    if len(units) != len(work):
        raise ValueError("accepted work does not match declared units")
    if review_count is not None:
        # A historical finding and a parallel audit both refer to a frozen prefix.
        if not 0 < review_count <= len(work):
            raise ValueError("invalid audit subject")
        work = work[:review_count]
    sources: dict[str, dict[str, Any]] = {"goal": {"record_id": "routine-snapshot-record"}}
    accepted: list[dict[str, Any]] = []
    previous = None
    for index, item in enumerate(work):
        facts = units.get(task_region_id("delivery", item.key))
        if not facts or facts.unit.status != "closed" or not facts.latest_candidate_record_id:
            raise ValueError(f"{item.key}: waiting for accepted candidate")
        candidate = records.get(facts.latest_candidate_record_id)
        if not isinstance(candidate, CandidateRecord):
            raise ValueError(f"{item.key}: accepted candidate missing")
        chain = dependent_candidate_lineage(projection, candidate)
        if not chain or (previous and chain[0].base_snapshot_id != previous):
            raise ValueError(f"{item.key}: predecessor snapshot differs")
        previous = chain[-1].snapshot_id
        if not facts.unit.evaluator_node_ids:
            raise ValueError(f"{item.key}: missing verifier")
        verifier = facts.unit.evaluator_node_ids[0]
        proofs = delivery_check_receipts(projection, definition, item, verifier, require_pass=True)
        for i, proof in enumerate(proofs.values()):
            sources[f"check{index + 1}_{i + 1}"] = {"record_id": proof["record_id"]}
        reports = [
            r
            for r in records.values()
            if isinstance(r, VerificationReportRecord)
            and r.producer_node_id == verifier
            and r.outcome == "passed"
            and r.candidate_record_id == candidate.record_id
        ]
        if len(reports) != 1:
            raise ValueError(f"{item.key}: no unique review for {candidate.record_id}")
        threshold_failures = declared_grade_failures(
            node_payload_view(projection, verifier) or {},
            ((grade.requirement_id, grade.grade) for grade in reports[0].value.grades),
        )
        if threshold_failures is None or threshold_failures:
            raise ValueError(f"{item.key}: missing or failed verifier obligations")
        sources[f"review{index + 1}"] = {"record_id": reports[0].record_id}
        accepted.append(
            {
                "work": item.model_dump(mode="json"),
                "chain": [link.model_dump(mode="json") for link in chain],
                "review": reports[0].record_id,
                "checks": proofs,
            }
        )
    unassigned = program.unassigned(work)
    extra: dict[str, Any] = {}
    if (
        (review_count is None or not program.parallel_audit)
        and program.integration_command
        and (observation := integration_observation(projection, len(work)))
    ):
        link = accepted[-1]["chain"][-1]
        proof = observation.value.provenance
        if (
            proof.get("snapshot_id") != link["snapshot_id"]
            or proof.get("tree_sha") != link["tree_sha"]
            or proof.get("output_sha256") != program_digest(observation.value.content)
            or proof.get("command_sha256")
            != program_digest(definition["commands"][program.integration_command])
            or proof.get("exit_code") != 0
            or not proof.get("stdout_ref")
        ):
            raise ValueError("missing or stale integration evidence")
        sources["integration"] = {"record_id": observation.record_id}
        extra["integration"] = observation.value.content
    if planning:
        extra.update(
            required_needs=program.predecessor(work),
            decisions_left_including_this_one=program.max_decisions - len(work),
            finish_required=len(work) + 1 == program.max_decisions,
        )
        if finding := failed_audit(projection, definition, work):
            sources["failed_audit"] = {"record_id": finding["record_id"]}
            extra["failed_audit"] = finding
    return {
        "requirements": program.requirement_text,
        "feature_requirements": sorted(program.feature_requirements),
        "permitted_scope": program.scope,
        "remaining": sorted(unassigned | program.feature_requirements),
        "unassigned": sorted(unassigned),
        "specification": definition["specification"],
        "accepted": accepted,
        "sources": sources,
        **extra,
        "coverage": program_digest([definition, accepted, sources, extra]),
    }


def failed_audit(
    projection: GraphProjection, definition: dict[str, Any], work: list[CodingWork]
) -> dict[str, Any] | None:
    """Recover the exact negative verdict for the prefix the correction builds on."""
    if not work or not definition.get("audit_replanning"):
        return None
    node_id = "program-" + audit_key(projection, definition, work)
    if node_states_view(projection).get(node_id) != "completed":
        return None
    if definition["definition"]["parallel_audit"]:
        # A failed integration opens its own correction immediately. A racing
        # audit must never change that already dispatched planner's input.
        check = integration_observation(projection, len(work))
        if not check or not check.value.content or not check.value.content["passed"]:
            return None
    record = _audit_record(projection, node_id)
    proof = delivery_evidence(projection, definition, review_count=len(work))
    review = _assess_audit(proof, record.value.content, record.value.source_record_ids)
    if review.verdict != "failed":
        return None
    return {"record_id": record.record_id, "reason": review.reason, "coverage": review.coverage}


def _audit_record(projection: GraphProjection, node_id: str) -> SemanticArtifactRecord:
    audits = [
        r
        for r in output_record_payloads_view(projection).values()
        if isinstance(r, SemanticArtifactRecord)
        and r.producer_node_id == node_id
        and r.value.schema_id == "audit"
    ]
    if (
        len(audits) != 1
        or not audits[0].value.content
        or audits[0].value.authority_status != "accepted"
        or audits[0].value.validation_status != "validated"
    ):
        raise ValueError("missing exact final audit")
    return audits[0]


def _assess_audit(
    packet: dict[str, Any], answer: dict[str, Any] | None, source_ids: list[str] | None = None
) -> CodingReview:
    """Submission, correction and closure use the same product evidence."""
    review = CodingReview.model_validate(answer)
    if review.coverage != packet["coverage"] or packet["unassigned"] or not packet["accepted"]:
        raise ValueError("audit is stale or missing required work")
    if sorted(review.evidence) != sorted(packet["sources"]):
        raise ValueError("cite each exact source once, using only supplied aliases")
    if source_ids is not None and source_ids != [
        s["record_id"] for s in packet["sources"].values()
    ]:
        raise ValueError("audit source records differ from the reviewed work")
    return review


def after_review(
    projection: GraphProjection,
    definition: dict[str, Any],
    prior: list[CodingWork],
    record: SemanticArtifactRecord,
) -> str | None:
    """One owner for the next question, including either parallel arrival order."""
    preset = CodingProgram.model_validate(definition["definition"])
    if not prior or not record.value.content:
        raise ValueError("review requires a candidate and verdict")
    count = len(prior)
    audit = audit_key(projection, definition, prior)
    if record.value.schema_id == "integration":
        if (
            not preset.integration_command
            or record.producer_node_id != f"program-integration-{count}"
        ):
            raise ValueError("unexpected integration producer")
        if record.value.content["passed"]:
            if not preset.parallel_audit:
                return audit
            if not definition.get("audit_replanning"):
                return None
            if node_states_view(projection).get("program-" + audit) != "completed":
                return None
            review = _audit_record(projection, "program-" + audit)
            if CodingReview.model_validate(review.value.content).verdict == "passed":
                return None
    else:
        if record.producer_node_id != "program-" + audit:
            return None  # The reviewed prefix has already been superseded.
        if CodingReview.model_validate(record.value.content).verdict == "passed":
            return None
        if preset.parallel_audit:
            check = integration_observation(projection, count)
            if not check or not check.value.content or not check.value.content["passed"]:
                return None
    if preset.work or count >= preset.max_decisions:
        return None
    return f"plan-{count + 1}"


def validate_delivery_answer(
    projection: GraphProjection, node_id: str, answer: dict[str, Any]
) -> None:
    definition = delivery_definition(projection)
    if not definition:
        return
    operation = delivery_operation(definition, node_id.removeprefix("program-"))
    if not operation:
        raise ValueError("unknown delivery operation")
    packet = delivery_evidence(
        projection,
        definition,
        review_count=operation.get("review_count"),
        planning=operation["purpose"] == "proposal",
    )
    preset = CodingProgram.model_validate(definition["definition"])
    prior = accepted_work(projection, definition)
    if operation["purpose"] == "audit":
        if (
            preset.integration_command
            and not preset.parallel_audit
            and packet.get("integration", {}).get("passed") is not True
        ):
            raise ValueError("missing successful cross-feature check")
        _assess_audit(packet, answer)
        return
    if preset.work or node_id != f"program-plan-{len(prior) + 1}":
        raise ValueError("superseded planning question")
    proposal = CodingProposal.model_validate(answer)
    preset.validate_work(proposal.work, prior, finish=proposal.finish)
    if not prior:
        packet["sources"]["inventory"] = {}
    if sorted(proposal.evidence) != sorted(packet["sources"]):
        raise ValueError("cite each exact source once, using only supplied aliases")


def current_audit(projection: GraphProjection, definition: dict[str, Any]) -> str:
    return audit_key(projection, definition, accepted_work(projection, definition))


def delivery_blocker(projection: GraphProjection) -> str | None:
    definition = delivery_definition(projection)
    if not definition:
        return None
    try:
        work = accepted_work(projection, definition)
        node_id = "program-" + audit_key(projection, definition, work)
        preset = definition["definition"]
        if preset.get("integration_command"):
            packet = delivery_evidence(projection, definition)
            observation = packet.get("integration")
            if not observation:
                return "awaiting cross-feature check"
            if observation.get("passed") is not True:
                return f"cross-feature check failed: {observation.get('reason')}"
    except ValueError as exc:
        return str(exc)
    if node_states_view(projection).get(node_id) != "completed":
        return "awaiting independent whole-feature audit"
    try:
        audit = _audit_record(projection, node_id)
        packet = delivery_evidence(projection, definition, review_count=len(work))
        review = _assess_audit(packet, audit.value.content, audit.value.source_record_ids)
        if review.verdict != "passed":
            reason = f"independent feature review failed: {review.reason}"
            if not definition.get("audit_replanning"):
                return f"{reason}. No further planning authorized. Revise the routine and start a new run."
            if len(work) >= preset["max_decisions"]:
                return f"{reason}. Planning limit reached. Review the finding and start a new run with a revised plan."
            return reason
    except ValueError as exc:
        return str(exc)
    return None
