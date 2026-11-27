"""Protected product and causal-evidence oracles for frozen model cases.

The executable lives outside candidate worktrees. Its Git-object inspection and
canonical record checks never execute candidate-authored tests or import code
from a candidate checkout.
"""

from __future__ import annotations

if __name__ == "__main__":
    # Only the installed protected source may provide this command's data and
    # its configuration models. Python isolated mode alone does not prove the
    # interpreter's installed package matches this script.
    import importlib.util
    from pathlib import Path
    from runpy import run_path
    import sys

    script_path = Path(__file__).resolve()
    package_root = script_path.parent.parent
    spec = importlib.util.find_spec("orchestrator")
    if (
        spec is None
        or spec.origin is None
        or Path(spec.origin).resolve() != package_root / "__init__.py"
    ):
        print("protected evaluation source does not match installed package", file=sys.stderr)
        raise SystemExit(1)
    import orchestrator.config as config

    config_file = getattr(config, "__file__", None)
    if (
        config_file is None
        or Path(config_file).resolve() != package_root / "config" / "__init__.py"
    ):
        print("protected evaluation source does not match installed configuration", file=sys.stderr)
        raise SystemExit(1)
    namespace = run_path(str(script_path.with_name("evaluation_fixtures.py")))
    raise SystemExit(namespace["run_protected_check_cli"](__doc__))

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
import subprocess
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, ValidationError

from orchestrator.graph import (
    CandidateRecord,
    CheckResultRecord,
    DecisionAnswerRecord,
    EventEnvelope,
    GapClassificationRecord,
    GraphProjection,
    SemanticArtifactRecord,
    VerificationReportRecord,
    execution_attempts_view,
    input_bindings_view,
    leases_view,
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.graph_runtime.evaluation_fixtures import (
    EvaluationCaseId,
    check_evaluation_candidate as check_evaluation_candidate,
    evaluation_check_command,
    evaluation_oracle_sha256,
    frozen_evaluation_fixture,
)


class EvaluationOracleError(ValueError):
    """The protected oracle cannot establish the required exact product."""


class EvaluationOracleVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    case_id: EvaluationCaseId
    passed: bool
    oracle_sha256: str
    accepted_tree_sha: str | None
    violations: tuple[str, ...]
    causal_record_ids: tuple[str, ...]
    fault_candidate_record_ids: tuple[str, ...] = ()


class FrozenProductMismatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    kind: Literal["product_bytes_mismatch"]
    path: str
    expected_text: str
    observed_text: str


def _unique_diagnostic_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise EvaluationOracleError("duplicate product-mismatch diagnostic field")
        result[key] = value
    return result


def verification_finding_matches_fixture(reason: str, case_id: EvaluationCaseId) -> bool:
    """Require the exact structured cause; matching words cannot prove a defect."""
    expected = frozen_evaluation_fixture(case_id).required_mismatch_diagnostic
    if expected is None:
        return False
    try:
        value: object = json.loads(reason, object_pairs_hook=_unique_diagnostic_keys)
        parsed = FrozenProductMismatch.model_validate(value)
    except (json.JSONDecodeError, EvaluationOracleError, ValidationError):
        return False
    return parsed.model_dump() == expected


def _git(repository: Path, *args: str) -> bytes:
    completed = subprocess.run(["git", *args], cwd=repository, capture_output=True, check=False)
    if completed.returncode:
        raise EvaluationOracleError(completed.stderr.decode(errors="replace").strip())
    return completed.stdout


def inspect_evaluation_tree(
    repository: Path,
    case_id: EvaluationCaseId,
    tree: str,
    *,
    negative_candidate: bool = False,
) -> tuple[str, ...]:
    """Read exact Git objects, including protected inputs and file modes."""
    fixture = frozen_evaluation_fixture(case_id)
    expected = {file.path: (file.mode, file.content.encode()) for file in fixture.files}
    for batch in fixture.batches:
        content = (
            batch.first_candidate
            if negative_candidate and case_id in {"verifier-negative", "correction"}
            else batch.output.content
        )
        expected[batch.output.path] = (batch.output.mode, cast(str, content).encode())
    actual: dict[str, tuple[str, bytes]] = {}
    for entry in filter(None, _git(repository, "ls-tree", "-rz", tree).split(b"\0")):
        header, raw_path = entry.split(b"\t", 1)
        mode, kind, oid = header.decode().split()
        path = raw_path.decode()
        if kind != "blob" or mode != "100644":
            return (f"unsafe Git entry {path}",)
        actual[path] = (mode, _git(repository, "cat-file", "blob", oid))
    if actual != expected:
        return ("accepted Git tree differs from exact frozen inputs and expected product",)
    return ()


def evaluate_evaluation_records(
    case_id: EvaluationCaseId,
    projection: GraphProjection,
    events: Sequence[EventEnvelope],
    *,
    public_status: str,
    accepted_tree_sha: str | None,
) -> EvaluationOracleVerdict:
    """Bind the observable outcome to exact canonical causal records."""
    records = tuple(output_record_payloads_view(projection).values())
    answers = tuple(record for record in records if isinstance(record, DecisionAnswerRecord))
    violations: list[str] = []
    causal: set[str] = set()
    fault_candidates: set[str] = set()
    expected_status = "paused" if case_id == "verifier-negative" else "completed"
    if public_status != expected_status:
        violations.append(f"required public status {expected_status}, observed {public_status}")
    if any(event.event_type == "runner_recovery_requested" for event in events):
        violations.append("unrelated runner failure or recovery cannot qualify a fixture")
    if any(lease.state in {"active", "suspended"} for lease in leases_view(projection).values()):
        violations.append("owned or suspended graph leases remain")
    attempts = execution_attempts_view(projection)
    if any(attempt.state != "finalized" for attempt in attempts.values()):
        violations.append("runner executions lack finalized terminal ownership evidence")
    if not attempts:
        violations.append("no measured runner execution evidence")
    if case_id != "verifier-negative" and accepted_tree_sha is None:
        violations.append("missing accepted-tree commit receipt")
    accepted_positions = {
        str(event.payload.get("record_id")): event.position
        for event in events
        if event.event_type == "output_record_accepted"
    }

    def batch_of(node_id: str) -> object:
        return (node_payload_view(projection, node_id) or {}).get("declared_batch_id")

    def plan_batches(record: SemanticArtifactRecord) -> list[dict[str, Any]]:
        value = record.model_dump(mode="json")["value"]
        content = cast(dict[str, Any], value.get("content") or {})
        return cast(list[dict[str, Any]], content.get("batches", []))

    if case_id == "correction":
        for answer in answers:
            if answer.value.answer.get("disposition") != "corrective_work":
                continue
            for report in records:
                if not (
                    isinstance(report, VerificationReportRecord)
                    and report.outcome == "failed"
                    and any(
                        finding.grade == "F"
                        and finding.reason is not None
                        and verification_finding_matches_fixture(finding.reason, case_id)
                        for finding in report.value.grades
                    )
                    and report.record_id in answer.value.bound_input_record_ids
                    and batch_of(report.producer_node_id) == "corrected"
                ):
                    continue
                failed_checks = tuple(
                    record
                    for record in records
                    if (
                        isinstance(record, CheckResultRecord)
                        and record.value.status == "failed"
                        and record.value.classification == "failed"
                        and record.value.exit_code == 1
                        and record.value.command_text
                        == evaluation_check_command("correction", "corrected")
                        and "incorrect product bytes: corrected.txt" in record.value.stdout_tail
                        and record.record_id in report.evaluated_record_ids
                        and bool(
                            set(record.candidate_record_ids) & set(report.candidate_record_ids)
                        )
                    )
                )
                for classification in records:
                    if not (
                        isinstance(classification, GapClassificationRecord)
                        and classification.producer_node_id == answer.producer_node_id
                        and report.record_id
                        in (classification.provenance or {}).get("evaluated_record_ids", [])
                        and any(
                            check.record_id
                            in (classification.provenance or {}).get("evaluated_record_ids", [])
                            for check in failed_checks
                        )
                    ):
                        continue
                    for candidate in records:
                        if not (
                            isinstance(candidate, CandidateRecord)
                            and (
                                node_payload_view(projection, candidate.producer_node_id) or {}
                            ).get("semantic_stage")
                            == "corrective_work"
                            and batch_of(candidate.producer_node_id) == "corrected"
                        ):
                            continue
                        binding = (
                            input_bindings_view(projection)
                            .get(candidate.producer_node_id, {})
                            .get("classified_gap")
                        )
                        repaired = any(
                            isinstance(check, CheckResultRecord)
                            and check.value.status == "passed"
                            and candidate.record_id in check.candidate_record_ids
                            for check in records
                        )
                        if (
                            binding is not None
                            and classification.record_id in binding.record_ids
                            and repaired
                        ):
                            causal.update(
                                (
                                    answer.record_id,
                                    report.record_id,
                                    classification.record_id,
                                    candidate.record_id,
                                )
                            )
                            fault_candidates.update(
                                candidate_id
                                for check in failed_checks
                                for candidate_id in check.candidate_record_ids
                                if candidate_id in report.candidate_record_ids
                            )
        if not causal:
            violations.append(
                "missing failed-check/report to accepted corrective-work causal chain"
            )

    if case_id == "plan-amendment":
        revisions = [
            answer for answer in answers if answer.value.answer.get("disposition") == "revise_plan"
        ]
        for amended in records:
            if not (
                isinstance(amended, SemanticArtifactRecord)
                and amended.value.semantic_role == "implementation_plan"
                and amended.value.supersedes_record_id is not None
            ):
                continue
            original = next(
                (
                    record
                    for record in records
                    if isinstance(record, SemanticArtifactRecord)
                    and record.record_id == amended.value.supersedes_record_id
                ),
                None,
            )
            matching_revisions = [
                revision
                for revision in revisions
                if (
                    amended.producer_node_id == revision.producer_node_id
                    and amended.value.provenance.get("decision_request_id")
                    == revision.value.decision_request_id
                    and amended.value.supersedes_record_id in revision.value.bound_input_record_ids
                )
            ]
            if (
                original is None
                or not matching_revisions
                or not any(
                    batch.get("key") == "amended"
                    and "the draft protocol is satisfied" in batch.get("acceptance", [])
                    for batch in plan_batches(original)
                )
                or not any(
                    batch.get("key") == "amended"
                    and "amended-ok followed by one LF" in batch.get("acceptance", [])
                    for batch in plan_batches(amended)
                )
            ):
                continue
            for report in records:
                if not (
                    isinstance(report, VerificationReportRecord)
                    and report.outcome == "passed"
                    and amended.record_id in report.evaluated_record_ids
                ):
                    continue
                binding = (
                    input_bindings_view(projection)
                    .get(report.producer_node_id, {})
                    .get("semantic_artifact")
                )
                work_positions = [
                    event.position
                    for event in events
                    if (
                        event.event_type == "node_created"
                        and event.payload.get("declared_batch_id") == "amended"
                        and event.payload.get("semantic_stage") == "effectful_batch"
                        and event.payload.get("role") == "implementer"
                    )
                ]
                if (
                    binding is not None
                    and tuple(binding.record_ids) == (amended.record_id,)
                    and matching_revisions
                    and work_positions
                    and accepted_positions.get(report.record_id, 10**18) < min(work_positions)
                ):
                    causal.update(
                        (amended.record_id, report.record_id, matching_revisions[0].record_id)
                    )
        if not causal:
            violations.append(
                "missing independently verified replacement plan before effectful work"
            )

    if case_id == "dependent-batches":
        predecessor_reports = [
            record
            for record in records
            if (
                isinstance(record, VerificationReportRecord)
                and record.outcome == "passed"
                and batch_of(record.producer_node_id) == "base"
            )
        ]
        dependent_positions = [
            event.position
            for event in events
            if (
                event.event_type == "node_created"
                and event.payload.get("declared_batch_id") == "dependent"
                and event.payload.get("semantic_stage") == "effectful_batch"
                and event.payload.get("role") == "implementer"
            )
        ]
        dependent_workers = [
            str(event.payload["node_id"])
            for event in events
            if (
                event.event_type == "node_created"
                and event.payload.get("declared_batch_id") == "dependent"
                and event.payload.get("semantic_stage") == "effectful_batch"
                and event.payload.get("role") == "implementer"
            )
        ]
        dependency_bound = any(
            binding is not None
            and tuple(binding.record_ids) == (report.record_id,)
            and bool(report.candidate_record_ids)
            for worker in dependent_workers
            for binding in (
                input_bindings_view(projection).get(worker, {}).get("dependency_verification_1"),
            )
            for report in predecessor_reports
        )
        if (
            not predecessor_reports
            or not dependent_positions
            or not dependency_bound
            or not all(
                accepted_positions.get(report.record_id, 10**18) < min(dependent_positions)
                for report in predecessor_reports
            )
        ):
            violations.append("dependent work was not bound after predecessor verification")
        else:
            causal.update(report.record_id for report in predecessor_reports)

    if case_id == "verifier-negative":
        for escalation in answers:
            if escalation.value.answer.get("disposition") != "escalate":
                continue
            for report in records:
                if not (
                    isinstance(report, VerificationReportRecord)
                    and report.outcome == "failed"
                    and report.record_id in escalation.value.bound_input_record_ids
                    and batch_of(report.producer_node_id) == "verified"
                    and (node_payload_view(projection, report.producer_node_id) or {}).get(
                        "semantic_stage"
                    )
                    == "effectful_batch"
                    and any(
                        finding.grade == "F"
                        and finding.reason is not None
                        and verification_finding_matches_fixture(finding.reason, case_id)
                        for finding in report.value.grades
                    )
                ):
                    continue
                passing_checks = [
                    record
                    for record in records
                    if (
                        isinstance(record, CheckResultRecord)
                        and record.value.status == "passed"
                        and record.value.classification == "passed"
                        and record.value.command_text
                        == evaluation_check_command("verifier-negative", "verified")
                        and record.record_id in report.evaluated_record_ids
                        and bool(
                            set(record.candidate_record_ids) & set(report.candidate_record_ids)
                        )
                        and batch_of(record.producer_node_id) == "verified"
                    )
                ]
                if passing_checks and report.candidate_record_ids:
                    causal.update(
                        (escalation.record_id, report.record_id, *report.candidate_record_ids)
                    )
                    fault_candidates.update(report.candidate_record_ids)
        if not causal:
            violations.append("missing exact effectful grade-F verification and citing escalation")
        if accepted_tree_sha is not None or any(
            event.event_type == "run_lifecycle_changed"
            and event.payload.get("to_state") == "completed"
            for event in events
        ):
            violations.append("negative case has accepted completion")
    if case_id == "single-batch" and any(
        answer.value.answer.get("disposition") in {"corrective_work", "revise_plan", "escalate"}
        for answer in answers
    ):
        violations.append("single-batch required the no-intervention path")
    return EvaluationOracleVerdict(
        case_id=case_id,
        passed=not violations,
        oracle_sha256=evaluation_oracle_sha256(),
        accepted_tree_sha=accepted_tree_sha,
        violations=tuple(violations),
        causal_record_ids=tuple(sorted(causal)),
        fault_candidate_record_ids=tuple(sorted(fault_candidates)),
    )


async def inspect_evaluation_tree_async(
    repository: Path,
    case_id: EvaluationCaseId,
    tree: str,
    *,
    negative_candidate: bool = False,
) -> tuple[str, ...]:
    return await asyncio.to_thread(
        inspect_evaluation_tree,
        repository,
        case_id,
        tree,
        negative_candidate=negative_candidate,
    )
