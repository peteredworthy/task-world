"""Frozen verifier evidence and the assessment shared by compilation and revision."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal, cast

from pydantic import Field, StrictFloat, StrictInt, field_validator

from orchestrator.graph.boundary_types import validate_sha256
from orchestrator.graph.decision_contracts import (
    DecisionModel,
    Finding,
    NonEmptyText,
    ObligationAlias,
    VerificationDecision,
    require_non_whitespace,
)
from orchestrator.graph.models import (
    CandidateRecord,
    CheckResultRecord,
    DecisionAnswerRecord,
    GradeRow,
    RequirementRecord,
    SemanticArtifactRecord,
    VerificationReportRecord,
)
from orchestrator.graph.semantic_artifacts import semantic_artifact_content


VERIFICATION_JUDGMENT_SCHEMA_ID = "orchestrator.reliable-plan.verification-judgment"
VERIFICATION_JUDGMENT_SCHEMA_VERSION = 1


class VerificationObligation(DecisionModel):
    """One ordered, runtime-owned obligation in a verifier request."""

    alias: ObligationAlias
    source_record_or_node_identity: str = Field(min_length=1)
    source_field: str = Field(min_length=1)
    index: StrictInt = Field(ge=0)
    text: NonEmptyText
    minimum_grade: Literal["A", "B", "C", "D", "F"]

    @field_validator("source_record_or_node_identity", "source_field", "text")
    @classmethod
    def obligation_text_is_substantive(cls, value: str, info: Any) -> str:
        return require_non_whitespace(value, info.field_name)


class MandatoryCheckReceipt(DecisionModel):
    """Frozen exact mechanical evidence bound to one verifier request."""

    input_port: str = Field(min_length=1)
    record_id: str = Field(min_length=1)
    producer_node_id: str = Field(min_length=1)
    candidate_record_id: str = Field(min_length=1)
    command_id: str = Field(min_length=1)
    command_binding: str | None = None
    command_sha256: str
    command_text: str = Field(min_length=1)
    timeout_seconds: StrictFloat = Field(gt=0)
    base_snapshot_id: str = Field(min_length=1)
    execution_snapshot_id: str = Field(min_length=1)
    execution_snapshot_ref: str = Field(min_length=1)
    environment_policy_sha256: str
    source_policy: str = Field(min_length=1)
    status: Literal["passed", "failed", "timeout"]

    @field_validator(
        "input_port",
        "record_id",
        "producer_node_id",
        "candidate_record_id",
        "command_id",
        "command_text",
        "base_snapshot_id",
        "execution_snapshot_id",
        "execution_snapshot_ref",
        "source_policy",
    )
    @classmethod
    def receipt_identity_is_substantive(cls, value: str, info: Any) -> str:
        return require_non_whitespace(value, info.field_name)

    @field_validator("command_sha256", "environment_policy_sha256")
    @classmethod
    def receipt_hash_is_valid(cls, value: str) -> str:
        validate_sha256(value)
        return value


class VerificationJudgmentArtifact(DecisionModel):
    """Versioned public evidence joining frozen obligations to authored findings."""

    decision_request_id: str = Field(min_length=1)
    semantic_stage: Literal[
        "plan_verification", "effectful_batch", "corrective_work", "final_audit"
    ]
    candidate_record_ids: tuple[str, ...]
    obligations: tuple[VerificationObligation, ...]
    mandatory_check_receipts: tuple[MandatoryCheckReceipt, ...]
    evidence_aliases: dict[str, str]
    findings: tuple[Finding, ...]
    outcome: Literal["passed", "failed"]

    @field_validator(
        "candidate_record_ids",
        "obligations",
        "mandatory_check_receipts",
        "findings",
        mode="before",
    )
    @classmethod
    def freeze_judgment_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value


def decision_value_sha256(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def verification_digest(request_id: str, node_id: str, answer_hash: str) -> str:
    """The compiler's common identity for one answer and all its consequences."""
    return hashlib.sha256(
        "\x00".join((request_id, node_id, answer_hash)).encode("utf-8")
    ).hexdigest()[:24]


class VerificationAssessment(DecisionModel):
    failed_grades: tuple[tuple[VerificationObligation, Finding], ...] = ()
    failed_checks: tuple[MandatoryCheckReceipt, ...] = ()

    @property
    def outcome(self) -> Literal["passed", "failed"]:
        return "failed" if self.failed_grades or self.failed_checks else "passed"


class RevisionAssessment(VerificationAssessment):
    """One accepted report with findings derived only from its own evidence."""

    report: VerificationReportRecord
    report_only_failures: tuple[GradeRow, ...] = ()

    @property
    def outcome(self) -> Literal["passed", "failed"]:
        return self.report.outcome


class RevisionEvidenceError(ValueError):
    """The accepted revision cannot be explained by its recorded evidence."""


def minimum_grade(priority: str) -> Literal["A", "B", "F"]:
    if priority == "critical":
        return "A"
    if priority == "expected":
        return "B"
    return "F"


def declared_grade_failures(
    node: Mapping[str, Any], grades: Iterable[tuple[str, str]]
) -> frozenset[str] | None:
    """Use the exact threshold table frozen on the verifier, if declared."""
    template: Mapping[str, Any] = node.get("submission_template") or {}
    required: Mapping[str, str] | None = template.get("minimum_grades")
    if required is None:
        return None
    if not required or any(value not in {"A", "B"} for value in required.values()):
        raise RevisionEvidenceError("invalid frozen verifier thresholds")
    received = list(grades)
    if len(received) != len(required) or {key for key, _ in received} != set(required):
        raise RevisionEvidenceError("grade every declared duty exactly once")
    if any(grade not in {"A", "B", "C", "D", "F"} for _, grade in received):
        raise RevisionEvidenceError("grade must be A, B, C, D or F")
    return frozenset(key for key, grade in received if _below(grade, required[key]))


def _below(grade: str, minimum: str) -> bool:
    rank = {"F": 0, "D": 1, "C": 2, "B": 3, "A": 4}
    return rank[grade] < rank[minimum]


def verification_obligations(
    node_id: str, node: Mapping[str, Any], requirements: Iterable[RequirementRecord]
) -> tuple[VerificationObligation, ...]:
    """Expand v1 declarations in offer order, preserving even identical text."""
    obligations = [
        VerificationObligation(
            alias=f"o{index + 1}",
            source_record_or_node_identity=requirement.record_id,
            source_field="value.text",
            index=index,
            text=(
                f"The proposed plan must address: {requirement.value.text}"
                if node.get("semantic_stage") == "plan_verification"
                else requirement.value.text
            ),
            minimum_grade=minimum_grade(requirement.value.priority),
        )
        for index, requirement in enumerate(requirements)
    ]
    for field_name in ("acceptance", "rubric"):
        values = node.get(field_name)
        if not isinstance(values, list):
            continue
        for index, value in enumerate(cast(list[Any], values)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"verifier {field_name} contains an empty obligation")
            obligations.append(
                VerificationObligation(
                    alias=f"o{len(obligations) + 1}",
                    source_record_or_node_identity=node_id,
                    source_field=field_name,
                    index=index,
                    text=value,
                    minimum_grade="A",
                )
            )
    return tuple(obligations)


def direct_verification_evidence(
    record_ids: Iterable[str], lookup: Callable[[str], object]
) -> list[str]:
    """Offer directly bound proof records before any supporting evidence."""
    return sorted(
        record_id
        for record_id in record_ids
        if isinstance(
            lookup(record_id),
            (CandidateRecord, SemanticArtifactRecord, CheckResultRecord, VerificationReportRecord),
        )
    )


def assess_verification(
    obligations: tuple[VerificationObligation, ...],
    findings: tuple[Finding, ...],
    receipts: tuple[MandatoryCheckReceipt, ...],
    evidence: Mapping[str, str],
) -> VerificationAssessment:
    """Join by alias and return failures in declaration order, even for equal text."""
    expected = {item.alias for item in obligations}
    by_alias = {item.obligation: item for item in findings}
    if len(expected) != len(obligations) or len(by_alias) != len(findings):
        raise ValueError("duplicate verification obligation or finding")
    unknown = sorted(set(by_alias) - expected)
    missing = [item.alias for item in obligations if item.alias not in by_alias]
    if unknown:
        raise ValueError(f"verification answer contains unknown obligation aliases: {unknown}")
    if missing:
        raise ValueError(f"verification answer omits obligation aliases: {missing}")
    for finding in findings:
        unknown_evidence = sorted(set(finding.evidence) - set(evidence))
        if unknown_evidence:
            raise ValueError(
                f"verification answer contains unknown evidence aliases: {unknown_evidence}"
            )
    return VerificationAssessment(
        failed_grades=tuple(
            (item, by_alias[item.alias])
            for item in obligations
            if _below(by_alias[item.alias].grade, item.minimum_grade)
        ),
        failed_checks=tuple(receipt for receipt in receipts if receipt.status != "passed"),
    )


def requirement_grades(
    obligations: tuple[VerificationObligation, ...],
    findings: tuple[Finding, ...],
    lookup: Callable[[str], object],
) -> list[GradeRow]:
    """Preserve the requirement-only contract of VerificationReport."""
    by_alias = {item.obligation: item for item in findings}
    grades: list[GradeRow] = []
    for item in obligations:
        if item.source_field != "value.text":
            continue
        record_id = item.source_record_or_node_identity
        requirement = lookup(record_id)
        if not isinstance(requirement, RequirementRecord):
            raise ValueError(f"missing requirement {record_id!r}")
        finding = by_alias[item.alias]
        grades.append(
            GradeRow(
                requirement_id=requirement.value.id, grade=finding.grade, reason=finding.reason
            )
        )
    return grades


def mandatory_check_ports(node: Mapping[str, Any]) -> tuple[str, ...]:
    raw_inputs = node.get("inputs")
    if not isinstance(raw_inputs, list):
        return ()
    ports: list[str] = []
    for raw_input in cast(list[Any], raw_inputs):
        if not isinstance(raw_input, dict):
            continue
        item = cast(dict[str, Any], raw_input)
        port = item.get("port")
        if (
            item.get("direction") == "input"
            and item.get("schema") == "CheckResult"
            and item.get("required") is not False
            and isinstance(port, str)
        ):
            ports.append(port)
    return tuple(ports)


def frozen_check_receipt(
    record: CheckResultRecord, input_port: str, candidate_record_id: str
) -> MandatoryCheckReceipt:
    """Copy one validated command result without consulting current bindings."""
    value = record.value
    if not value.execution_snapshot_id or not value.execution_snapshot_ref or not value.source:
        raise ValueError(f"incomplete check receipt {record.record_id!r}")
    return MandatoryCheckReceipt(
        input_port=input_port,
        record_id=record.record_id,
        producer_node_id=record.producer_node_id,
        candidate_record_id=candidate_record_id,
        command_id=value.command_id,
        command_binding=value.command_binding,
        command_sha256=decision_value_sha256(value.command),
        command_text=value.command_text,
        timeout_seconds=value.timeout_seconds,
        base_snapshot_id=value.base_snapshot_id,
        execution_snapshot_id=value.execution_snapshot_id,
        execution_snapshot_ref=value.execution_snapshot_ref,
        environment_policy_sha256=decision_value_sha256(value.environment_policy),
        source_policy=value.source,
        status=value.status,
    )


def revision_assessment(
    report: VerificationReportRecord,
    producer: Mapping[str, Any],
    lookup: Callable[[str], object],
    check_producers: Mapping[str, tuple[str, ...]],
) -> RevisionAssessment:
    """Read the original verdict. A broken typed link is never report-only history."""
    judgment_id = report.value.judgment_artifact_record_id
    evidence = report.evidence
    linked_id = (
        cast(Mapping[str, object], evidence).get("judgment_artifact_record_id")
        if isinstance(evidence, Mapping)
        else None
    )
    if linked_id != judgment_id:
        raise RevisionEvidenceError(
            f"report {report.record_id!r} has conflicting judgments {judgment_id!r} and {linked_id!r}"
        )
    if judgment_id is None:
        outputs = cast(list[dict[str, Any]], producer.get("outputs") or [])
        if any(port.get("schema") == "DecisionAnswer" for port in outputs):
            # This is a diagnostic identity only. Never infer a missing link
            # from a name or silently substitute the short report.
            expected = f"verification-judgment-{report.record_id.removeprefix('verification-')}"
            raise RevisionEvidenceError(
                f"typed report {report.record_id!r} has no link to judgment {expected!r}"
            )
        failures = declared_grade_failures(
            producer, ((g.requirement_id, g.grade) for g in report.value.grades)
        )
        if failures is not None:
            if bool(failures) != (report.outcome == "failed"):
                raise RevisionEvidenceError(
                    f"report {report.record_id} conflicts with declared thresholds"
                )
            return RevisionAssessment(
                report=report,
                report_only_failures=tuple(
                    g for g in report.value.grades if g.requirement_id in failures
                ),
            )
        # Legacy reports never froze per-obligation thresholds.
        return RevisionAssessment(
            report=report,
            report_only_failures=tuple(
                grade
                for grade in report.value.grades
                if grade.grade.strip().lower() not in {"a", "pass", "passed", "ok", "yes"}
            ),
        )
    try:
        return _read_typed_assessment(report, judgment_id, producer, lookup, check_producers)
    except ValueError as exc:
        raise RevisionEvidenceError(
            f"report {report.record_id!r}, judgment {judgment_id!r}: {exc}"
        ) from exc


def _read_typed_assessment(
    report: VerificationReportRecord,
    judgment_id: str,
    producer: Mapping[str, Any],
    lookup: Callable[[str], object],
    check_producers: Mapping[str, tuple[str, ...]],
) -> RevisionAssessment:
    artifact = lookup(judgment_id)
    if (
        not isinstance(artifact, SemanticArtifactRecord)
        or artifact.producer_node_id != report.producer_node_id
        or artifact.value.semantic_role != "verification_judgment"
        or artifact.value.schema_id != VERIFICATION_JUDGMENT_SCHEMA_ID
        or artifact.value.schema_version != VERIFICATION_JUDGMENT_SCHEMA_VERSION
        or artifact.value.validation_status != "validated"
        or artifact.value.authority_status != "accepted"
        or artifact.value.provenance.get("source") != "decision_compiler"
    ):
        raise ValueError("missing or invalid accepted verification judgment")
    judgment = VerificationJudgmentArtifact.model_validate(semantic_artifact_content(artifact))
    if (
        producer.get("kind") != "verifier"
        or producer.get("semantic_stage") != judgment.semantic_stage
    ):
        raise ValueError(f"invalid producer or stage for {report.producer_node_id!r}")
    candidate_id = report.candidate_id
    if (
        report.candidate_record_id != candidate_id
        or tuple(report.candidate_record_ids) != (candidate_id,)
        or judgment.candidate_record_ids != (candidate_id,)
        or not isinstance(lookup(candidate_id), CandidateRecord)
    ):
        raise ValueError(f"inconsistent candidate {candidate_id!r}")
    authored = VerificationDecision(findings=list(judgment.findings)).model_dump(mode="json")
    answer_hash = decision_value_sha256(authored)
    request_id = judgment.decision_request_id
    digest = verification_digest(request_id, report.producer_node_id, answer_hash)
    answer_id = f"decision-answer-{digest}"
    answer = lookup(answer_id)
    if (
        report.record_id != f"verification-{digest}"
        or judgment_id != f"verification-judgment-{digest}"
        or artifact.value.provenance.get("decision_request_id") != request_id
        or not isinstance(answer, DecisionAnswerRecord)
        or answer.producer_node_id != report.producer_node_id
        or answer.value.family != "verification_decision"
        or answer.value.decision_request_id != request_id
        or answer.value.answer_sha256 != answer_hash
        or answer.value.answer != authored
        or candidate_id not in answer.value.bound_input_record_ids
    ):
        raise ValueError(f"missing or inconsistent answer {answer_id!r} for request {request_id!r}")
    # Node declarations survive a revision. Input bindings have already been
    # cleared or replaced, so only the accepted answer identifies prior inputs.
    bound = answer.value.bound_input_record_ids
    requirements: list[RequirementRecord] = []
    for item in judgment.obligations:
        if item.source_field != "value.text":
            continue
        origin = item.source_record_or_node_identity
        requirement = lookup(origin)
        if origin not in bound or not isinstance(requirement, RequirementRecord):
            raise ValueError(f"unbound requirement {origin!r}")
        requirements.append(requirement)
    if judgment.obligations != verification_obligations(
        report.producer_node_id, producer, requirements
    ):
        raise ValueError("judgment obligations conflict with the frozen declarations")
    source_ids = list(dict.fromkeys([*bound, *report.evaluated_record_ids]))
    if artifact.value.source_record_ids != source_ids:
        raise ValueError("judgment sources conflict with the accepted answer and report")
    expected_ports = mandatory_check_ports(producer)
    if tuple(item.input_port for item in judgment.mandatory_check_receipts) != expected_ports:
        raise ValueError(f"mandatory receipts do not cover the declared ports {expected_ports}")
    # The input bindings reopen on revision. The frozen edges still name each
    # port's producer and the original answer names its exact accepted output.
    original_checks: dict[str, list[str]] = {}
    for record_id in bound:
        record = lookup(record_id)
        if isinstance(record, CheckResultRecord):
            original_checks.setdefault(record.producer_node_id, []).append(record_id)
    for receipt in judgment.mandatory_check_receipts:
        check = lookup(receipt.record_id)
        if (
            not isinstance(check, CheckResultRecord)
            or check_producers.get(receipt.input_port) != (check.producer_node_id,)
            or original_checks.get(check.producer_node_id) != [receipt.record_id]
            or check.candidate_id != candidate_id
            or check.graph_position is None
            or answer.graph_position is None
            or check.graph_position >= answer.graph_position
            or receipt.record_id not in report.evaluated_record_ids
            or receipt != frozen_check_receipt(check, receipt.input_port, candidate_id)
        ):
            raise ValueError(
                f"missing or inconsistent check {receipt.record_id!r} at {receipt.input_port!r}"
            )
    # Direct proofs were offered first. Further aliases follow the cited
    # evidence order. Predecessor candidate bodies are never offered again.
    direct = direct_verification_evidence(bound, lookup)
    supporting = [
        record_id
        for record_id in report.evaluated_record_ids
        if record_id not in bound
        and (
            record_id in report.file_state_record_ids
            or isinstance(lookup(record_id), (CheckResultRecord, VerificationReportRecord))
        )
    ]
    expected = {
        f"e{i}": record_id for i, record_id in enumerate(dict.fromkeys([*direct, *supporting]), 1)
    }
    if judgment.evidence_aliases != expected:
        raise ValueError("judgment evidence aliases conflict with the accepted evidence")
    result = assess_verification(
        judgment.obligations,
        judgment.findings,
        judgment.mandatory_check_receipts,
        judgment.evidence_aliases,
    )
    if (
        result.outcome != judgment.outcome
        or judgment.outcome != report.outcome
        or requirement_grades(judgment.obligations, judgment.findings, lookup)
        != list(report.value.grades)
    ):
        raise ValueError("frozen assessment conflicts with accepted verdict or grades")
    return RevisionAssessment(
        report=report, failed_grades=result.failed_grades, failed_checks=result.failed_checks
    )
