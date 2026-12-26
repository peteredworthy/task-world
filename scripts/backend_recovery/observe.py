"""Capture foreground make runs and file the named, revision-bound observations."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict

from .report import Mode, PROOF_CASES, ProofError, identity, record_result, verify_result
from .workspace import ROOT, digest

TARGETS = ("test", "test-codex-e2e")


class Observation(BaseModel):
    model_config = ConfigDict(frozen=True)
    mode: Mode
    tests: tuple[str, ...]
    gap: str = ""


def _case(mode: Mode, *tests: str, gap: str = "") -> Observation:
    return Observation(mode=mode, tests=tuple("tests." + t for t in tests), gap=gap)


LAUNCH = "integration.test_backend_program.test_committed_receiver_runs_and_replays_on_public_path"
RECEIVER = "e2e.test_codex_server_program.test_program_cli_and_http_reject_old_receiver_and_keep_only_corrected_result"
JOURNEY = "integration.test_coding_program.test_a_named_program_is_launched_repaired_audited_and_committed"
DELIVERY = "unit.test_program_delivery.test_"
FIXED = DELIVERY + "audit_receives_every_link_from_the_first_tree_to_the_last"
GROW = DELIVERY + "planner_sees_accepted_work_and_an_open_feature_until_audit"
CSV = tuple(
    f"{DELIVERY}planned_work_gets_the_same_graph_as_fixed_work[{n}]" for n in ("shared", "separate")
)
CODING = "integration.test_coding_evidence.test_"
REPAIR = DELIVERY + "each_retry_sees_only_the_failures_that_opened_it"
ARGUMENT = DELIVERY + "the_approved_command_reaches_each_receipt_reviewer_and_audit"
REFUSED = DELIVERY + "an_invalid_proposal_changes_nothing_and_a_corrected_one_is_accepted"
INTEGRATION = (
    "integration.test_delivery_integration.test_the_cross_feature_command_observes_the_accepted_tree",
    DELIVERY + "a_failed_integration_opens_a_scoped_repair_then_a_fresh_audit",
)
LATE = DELIVERY + "a_late_audit_cannot_close_over_work_added_while_it_ran"
RECEIVERS = "unit.test_program_receivers.test_"
OBSERVER = "unit.test_data_command.test_"
PROCESS = "integration.test_graph_commit_process_restart.test_"
CUTS = (
    PROCESS + "a_delivery_killed_before_its_first_plan_still_completes_both_changes",
    PROCESS + "a_committed_plan_expands_the_graph_once",
    PROCESS + "a_committed_review_opens_one_revision",
)
DECISION = "unit.test_graph_decisions.test_"
COMMAND = "integration.test_program_commands.test_"
UNIT = "unit.test_decision_unit_delivery.test_"
AUDIT = "integration.test_graph_decision_unit_product_path.test_"
CODEX = "e2e.test_codex_server_task_units.test_"
DRIVER = "integration.test_graph_run_driver.test_"
LIFECYCLE = "integration.test_backend_recovery_lifecycle.test_"

# Only exact, fully qualified JUnit names count. A gap is an unmet acceptance
# condition even when every associated regression passed.
OBSERVATIONS = {
    "L1": _case(
        "transport",
        LAUNCH,
        RECEIVER,
        JOURNEY,
        "e2e.test_codex_server_program.test_coding_cli_and_http_produce_the_same_operations_from_separate_grants",
    ),
    "L2": _case(
        "scripted",
        LAUNCH,
        JOURNEY,
        FIXED,
        GROW,
        "integration.test_backend_program.test_strict_graph_program_round_trip_and_rejection",
        "integration.test_program_launch.test_stale_wrong_version_and_incapable_launch_never_consume_a_grant",
        DELIVERY + "a_full_specification_fits_one_event_and_an_oversized_one_is_refused",
    ),
    "L3": _case(
        "transport",
        RECEIVER,
        *CUTS,
        PROCESS + "a_reply_to_a_dead_execution_cannot_answer_for_its_replacement",
        PROCESS + "a_witnessed_answer_finishes_without_a_second_start",
    ),
    "L4": _case(
        "transport",
        CODEX + "a17_typed_repair_reaches_both_codex_turns",
        "unit.test_verification_evidence_context.test_long_candidate_ids_remain_literal_selectors_in_packet_and_receipt",
        *(
            f"{DECISION}typed_revision_receipt_matches_the_reason_offered_to_the_verifier[{n}]"
            for n in (50, 16000)
        ),
        *(
            f"unit.test_graph_task_unit_prompts.test_revision_receipt_never_claims_undelivered_report_feedback[{n}]"
            for n in (50, 16000)
        ),
        "integration.test_backend_recovery_feedback.test_report_feedback_reaches_worker_then_refuses_oversized_review_before_start",
        "integration.test_backend_recovery_feedback.test_oversized_typed_finding_refuses_worker_before_start",
    ),
    "L5": _case(
        "transport",
        CODEX + "a4_exhaustion_escalates_pauses_and_an_operator_extension_finishes_it",
        "unit.test_graph_task_unit_prompts.test_the_escalation_planner_is_briefed_on_the_attempts_and_their_findings",
        DELIVERY + "an_escalation_may_read_earlier_reviews_without_gaining_authority",
        "integration.test_backend_recovery_controls.test_an_escalation_reads_a_private_copy_and_only_its_plan_leaves_it",
        "integration.test_backend_recovery_controls.test_incompatible_second_receiver_cannot_create_a_run",
    ),
    "D1": _case(
        "scripted",
        "integration.test_inventory_programs.test_mixed_readers_join_and_deliver_the_exact_difference",
        *(
            f"{RECEIVERS}a_join_receives_each_value_on_its_own_port_in_either_order[{first}]"
            for first in ("before", "after")
        ),
    ),
    "D2": _case(
        "deterministic",
        "integration.test_inventory_programs.test_authenticated_server_runs_a_local_program_and_serves_it_after_a_restart",
        *(
            f"{OBSERVER}a_conditional_command_runs_only_for_a_nonempty_input[{trash}]"
            for trash in ("nonempty", "empty")
        ),
    ),
    "D3": _case(
        "scripted",
        COMMAND + "commands_publish_an_observed_product_failure_and_its_exact_lineage",
        COMMAND + "an_observation_of_the_wrong_shape_stops_the_run_unpublished",
        *(
            f"{OBSERVER}a_failed_command_yields_no_observation[{case}]"
            for case in (
                "exit-code",
                "lost-executable",
                "timeout",
                "not-json",
                "repeated-key",
                "oversized-output",
            )
        ),
        COMMAND + "preserved_413_drives_mandatory_check_and_reopens_only_the_responsible_task",
        *INTEGRATION,
    ),
    "D4": _case(
        "deterministic",
        COMMAND + "routine_inputs_cannot_request_an_unapproved_path_or_command",
        OBSERVER + "a_failed_command_yields_no_observation[edited-checkout]",
        COMMAND + "changed_source_snapshot_refuses_before_command_start",
        COMMAND + "data_command_cancellation_settles_child_before_discarding_snapshot",
        RECEIVERS + "a_repeated_delivery_returns_the_first_receipt_and_a_changed_one_conflicts",
        RECEIVERS + "a_result_needs_the_output_of_every_command_behind_it[absent]",
        PROCESS + "a_live_check_owner_keeps_its_checkout_until_its_group_exits",
    ),
    "C1": _case(
        "scripted",
        JOURNEY,
        GROW,
    ),
    "C2": _case(
        "scripted",
        FIXED,
        DELIVERY + "result_refuses_a_chain_with_a_foreign_base_or_a_missing_link",
        AUDIT + "decision_unit_revision_releases_successor_with_accepted_evidence",
        UNIT + "the_audit_receives_the_original_handoff_and_each_dependent_revision",
        UNIT + "a_dependent_built_on_the_rejected_predecessor_cannot_be_audited",
    ),
    "C3": _case(
        "scripted",
        DECISION + "two_checks_and_reversed_grades_replay_the_same_failures_to_both_roles",
        DECISION + "check_only_revision_recovers_the_exact_nonpassing_receipt[failed]",
        DECISION + "revision_replays_only_the_failed_criterion_beside_an_expected_b",
        REPAIR,
    ),
    "C4": _case(
        "scripted",
        DECISION + "revision_requires_original_check_producer_for_each_port[duplicate]",
        DECISION + "revision_requires_original_check_producer_for_each_port[swap]",
        DECISION + "missing_exhausted_judgment_preserves_readable_blocker_without_regrading",
        "integration.test_graph_revision_evidence_readback.test_missing_judgment_remains_identifiable_in_pending_actions",
        DELIVERY + "verifier_and_result_refuse_a_receipt_from_another_check",
        "integration.test_coding_fault_readback.test_substituted_check_pauses_before_review_and_names_missing_port_after_restart",
    ),
    "C5": _case(
        "scripted",
        AUDIT + "full_spec_review_reads_exact_oversized_candidate_and_rejects_late_defect",
        JOURNEY,
        *CSV,
        ARGUMENT,
        CODING + "unrenderable_mandatory_program_input_spends_no_start",
    ),
    "C6": _case(
        "scripted",
        DECISION + "check_owner_drives_plan_declaration_and_submit_schema",
        "unit.test_verification_evidence_context.test_initial_plan_cannot_replace_frozen_exact_check_with_prose_and_broad_binding",
        ARGUMENT,
        DELIVERY + "every_assigned_duty_gets_its_own_grade",
    ),
    "G1": _case("scripted", *CSV),
    "G2": _case(
        "scripted",
        *CSV,
        FIXED,
        GROW,
    ),
    "G3": _case(
        "scripted",
        GROW,
        REFUSED,
        *CUTS,
        LATE,
    ),
    "G4": _case(
        "scripted",
        "integration.test_graph_final_audit_source_ownership.test_final_audit_rejects_newer_snapshot_after_checkout_wait",
        "integration.test_graph_final_audit_source_ownership.test_final_audit_starts_when_latest_snapshot_remains_current",
        LATE,
    ),
    "G5": _case(
        "scripted",
        GROW,
        "integration.test_delivery_amendments.test_a_refused_amendment_is_corrected_on_the_same_question",
        REFUSED,
    ),
    "G6": _case(
        "scripted",
        *INTEGRATION,
        "integration.test_delivery_review_repair.test_a_failed_feature_audit_asks_the_planner_for_a_correction",
        "integration.test_delivery_review_repair.test_an_exhausted_feature_audit_exposes_the_finding_in_run_status",
        DELIVERY + "a_failed_audit_opens_one_repair_and_a_fresh_audit",
    ),
    "R1": _case("scripted", PROCESS + "a_witnessed_worker_finishes_without_a_second_start", *CUTS),
    "R2": _case(
        "deterministic",
        PROCESS + "a_check_whose_owner_already_exited_runs_again",
        PROCESS + "a_live_check_owner_keeps_its_checkout_until_its_group_exits",
    ),
    "R3": _case(
        "scripted",
        PROCESS + "finalization_refuses_a_branch_that_moved_after_the_commit",
        PROCESS + "an_existing_final_commit_is_receipted_without_another_commit",
    ),
    "R4": _case(
        "scripted",
        "integration.test_graph_gate_restart_ownership.test_gate_owner_must_be_proven_before_operator_can_resume_to_completion",
        "integration.test_graph_task_unit_resolution_api.test_only_one_operator_can_extend_and_old_answers_cannot_resolve_a_new_exhaustion",
    ),
    "R5": _case(
        "scripted",
        LIFECYCLE + "manual_pause_resumes_the_saved_worker_draft",
        LIFECYCLE + "cancel_stays_terminal_without_an_owner_after_restart",
        LIFECYCLE + "exact_clarification_reaches_worker_and_verifier_once_after_restart",
    ),
    "R6": _case(
        "scripted",
        DRIVER + "runner_start_ceiling_drains_the_ready_check_before_blocking_the_reviewer",
        DRIVER + "evaluation_expired_turn_cannot_submit",
        DRIVER + "evaluation_last_allowed_runner_can_finish_mechanical_finalization",
    ),
    "R7": _case(
        "transport",
        CODEX + "a1_a_failed_verdict_is_fixed_in_place_and_the_next_step_waits",
        CODEX + "a17_typed_repair_reaches_both_codex_turns",
        "integration.test_artifact_api.test_private_execution_refs_survive_collection_without_steps_or_turn_acknowledgement",
    ),
}


def read_suite(path: Path, sha: str) -> list[dict[str, str]]:
    data = path.read_bytes()
    if digest(data) != sha:
        raise ProofError(f"JUnit digest mismatch: {path}")
    outcomes = []
    for item in ElementTree.fromstring(data).iter("testcase"):
        # xdist appends this fixture group only under --dist loadgroup.
        # Preserve parameter IDs and any unrecognized suffix for exact matching.
        name = item.attrib["name"].removesuffix("@two_start_run")
        result = next(
            (k for k in ("failure", "error", "skipped") if item.find(k) is not None), "passed"
        )
        outcomes.append(
            dict(
                name=item.attrib["classname"] + "." + name,
                observed=result,
                run_id=sha,
                seconds=item.attrib.get("time", ""),
                stdout=(item.findtext("system-out") or "")[:6000],
            )
        )
    return outcomes


def assess(
    case: Observation, outcomes: list[dict[str, str]]
) -> tuple[list[dict[str, str]], str | None]:
    checks = [dict(row, expected="passed") for row in outcomes if row["name"] in case.tests]
    errors = [case.gap] if case.gap else []
    for test in case.tests:
        results = [row["observed"] for row in checks if row["name"] == test]
        if not results or set(results) != {"passed"}:
            errors.append(f"{test} {results or 'absent'}")
    return checks, " ".join(errors) or None


def capture(directory: Path, target: str) -> int:
    current = identity().model_dump()
    folder = directory / target
    folder.mkdir(parents=True)
    # GNU make expands $@ for the target, including in the graph submake.
    # The log retains the collection and serial timing runs before parallel pytest.
    # Use a private system temporary path so user input never enters a make expression.
    with TemporaryDirectory(dir="/tmp", prefix="recovery-") as scratch:
        argv = [
            "make",
            target,
            f"PYTEST_ADDOPTS=--junitxml={scratch}/$@.xml -o junit_logging=system-out",
        ]
        log = folder / "make.log"
        with (
            log.open("xb") as stream,
            subprocess.Popen(
                argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
            ) as proc,
        ):
            assert proc.stdout is not None
            for line in proc.stdout:
                stream.write(line)
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            code = proc.wait()
        suites = {}
        for path in Path(scratch).iterdir():
            if path.stat().st_size:
                name = path.name
                payload = path.read_bytes()
                (folder / name).write_bytes(payload)
                suites[name] = digest(payload)
    metadata = dict(
        command=argv,
        identity=current,
        exit_code=code,
        log_sha256=digest(log.read_bytes()),
        suites=suites,
        final_identity=identity().model_dump(),
    )
    (folder / "receipt.json").write_text(json.dumps(metadata, indent=2) + "\n")
    if current != metadata["final_identity"]:
        raise ProofError("source changed during make")
    return code


def load_capture(
    directory: Path, target: str, current: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    folder = directory / target
    receipt = json.loads((folder / "receipt.json").read_bytes())
    if receipt["identity"] != current or receipt["final_identity"] != current:
        raise ProofError(f"stale {target} capture")
    log = (folder / "make.log").read_bytes()
    if receipt["command"][:2] != ["make", target] or digest(log) != receipt["log_sha256"]:
        raise ProofError(f"wrong command or altered log for {target}")
    outcomes = []
    for name, sha in receipt["suites"].items():
        if Path(name).name != name or not name.endswith(".xml"):
            raise ProofError("invalid suite path")
        outcomes.extend(read_suite(folder / name, sha))
    receipt["log_tail"] = log.decode(errors="replace").splitlines()[-20:]
    receipt["tests"] = len(outcomes)
    receipt["skipped"] = sum(r["observed"] == "skipped" for r in outcomes)
    valid = (
        receipt["exit_code"] == 0
        and outcomes
        and all(r["observed"] in {"passed", "skipped"} for r in outcomes)
    )
    if target == "test":
        valid = valid and all(
            s in log
            for s in (
                b"test-graph-qualification",
                b"--audit-graph-qualification",
                b"tests/unit/test_graph_projection_performance.py",
                b"npm --prefix ui run lint",
                b"npm --prefix ui run typecheck",
                b"npm --prefix ui test",
            )
        )
        valid = valid and {"test.xml", "test-graph-qualification.xml"} <= receipt["suites"].keys()
    else:
        valid = (
            valid
            and not receipt["skipped"]
            and b"codex --version" in log
            and "test-codex-e2e.xml" in receipt["suites"]
        )
    receipt["result"] = "passed" if valid else "failed"
    return receipt, outcomes


def file_results(directory: Path) -> None:
    report = directory / "report.json"
    verify_result(report, "T0")
    current = identity().model_dump()
    command = [
        "uv",
        "run",
        "python",
        "-m",
        "scripts.backend_recovery.observe",
        "file",
        str(directory),
    ]
    trial_path = directory / "trial.json"
    trial = json.loads(trial_path.read_bytes())
    if trial.get("identity") != current or trial.get("mode") != "scripted":
        raise ProofError("stale or mislabeled trial")
    receipts = {}
    outcomes = []
    for target in TARGETS:
        receipt, rows = load_capture(directory, target, current)
        receipts[target] = receipt
        outcomes.extend(rows)
    results: dict[str, dict[str, str]] = {}

    def save(
        case: str, mode: Mode, facts: dict[str, Any], failure: str | None, argv: list[str] = command
    ) -> None:
        payload = dict(identity=current, mode=mode) | facts
        artifact = record_result(
            report, case, command=argv, mode=mode, evidence=payload, failure=failure
        )
        if failure is None:
            try:
                verify_result(report, case)
            except ProofError as error:
                failure = str(error)
                artifact = record_result(
                    report, case, command=argv, mode=mode, evidence=payload, failure=failure
                )
        status = "failed" if failure else "passed"
        results[case] = dict(
            name=case, run_id=digest(artifact.read_bytes()), expected="passed", observed=status
        )
        print(case, status, failure or "", flush=True)

    for case, spec in OBSERVATIONS.items():
        checks, failure = assess(spec, outcomes)
        save(
            case,
            spec.mode,
            dict(checks=checks, commands=[r["command"] for r in receipts.values()]),
            failure,
        )
    for case in ("E1", "E2"):
        save(
            case,
            "scripted",
            trial,
            trial.get("failure"),
            [
                "uv",
                "run",
                "python",
                "-m",
                "scripts.backend_recovery.trial",
                "--output",
                str(trial_path),
            ],
        )
    status = {"make " + k: r["result"] for k, r in receipts.items()}
    save(
        "E4",
        "transport",
        {"captures": receipts, **status},
        None if set(status.values()) == {"passed"} else "Incomplete foreground release suites",
    )
    for proof, mode, required, gap in (
        ("general-runner", "scripted", ("D1", "D2"), None),
        (
            "feature-delivery",
            "scripted",
            ("E1", "E2"),
            "Scripted decisions cannot establish independent real planning.",
        ),
        ("correctness", "scripted", ("E2",), None),
        (
            "reliability",
            "scripted",
            ("R1", "R2", "R3", "R4", "R5", "R6", "R7"),
            "Three consecutive real deliveries remain unverified.",
        ),
        (
            "architecture",
            "scripted",
            PROOF_CASES["architecture"],
            None,
        ),
    ):
        checks = [results[k] for k in required]
        missing = [r["name"] for r in checks if r["observed"] != "passed"]
        save(
            proof,
            mode,
            dict(checks=checks),
            gap or (f"Missing proofs {missing}" if missing else None),
        )
    print("E3 requires separate real trials. Run the release checker for the whole verdict.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    capture_cmd = actions.add_parser("capture")
    capture_cmd.add_argument("directory", type=Path)
    capture_cmd.add_argument("target", choices=TARGETS)
    actions.add_parser("file").add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.action == "capture":
        return capture(args.directory, args.target)
    file_results(args.directory)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
