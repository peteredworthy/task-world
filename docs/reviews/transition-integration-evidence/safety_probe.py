import orchestrator
import pytest
import sys
from pathlib import Path

source = Path.cwd()
tests = source
sys.path.insert(0, str(source / "src"))
sys.path.insert(1, str(tests))

assert Path(orchestrator.__file__).resolve().is_relative_to(source.resolve()), orchestrator.__file__
print("PRODUCTION_SOURCE", orchestrator.__file__, flush=True)
selection = " or ".join(
    [
        "stale_recovery_reloads_competing_attempt_budget",
        "reset_path_recovery_redecides_after_competing_acceptance",
        "submit_reloads_checklist_after_git_receipt_commit",
        "apply_submission_reloads_checklist_after_git_receipt_commit",
        "submit_rejects_receipt_for_replacement_attempt",
        "apply_submission_rejects_receipt_for_replacement_attempt",
        "failed_submission_auto_verify_cannot_overwrite_recovered_attempt",
        "checked_submission_auto_verify_cannot_approve_recovered_attempt",
        "step_auto_verify_subprocess_does_not_hold_sqlite_writer",
        "step_auto_verify_result_cannot_complete_replacement_attempt",
        "step_auto_verify_rejects_downstream_task_reset_by_recovery",
        "stale_child_attempt_callbacks_cannot_mutate_retried_attempt",
        "superseded_executor_callback_stops_without_retrying_replacement",
        "accepted_empty_expansion_stays_empty_when_input_appears_later",
        "queued_executor_start_preserves_newer_manual_pause",
        "gate_broadcast_preserves_newer_manual_pause_diagnostics",
        "executor_entry_resume_preserves_replaced_pause_marker",
        "stale_active_executor_exit_preserves_newer_gate_pause",
        "approval_resume_signal_preserves_newer_manual_pause",
        "terminal_retry_reuses_intent_across_restart_and_intervening_signal",
        "recovery_discards_uncommitted_terminal_intent_after_restart",
    ]
)
files = [
    "test_workflow_service.py",
    "test_auto_verify_workflow.py",
    "test_executor_loop_invariant.py",
    "test_fan_out.py",
    "test_api_human_approval.py",
    "test_legacy_lifecycle_effect_redelivery.py",
]
args = [
    "-c",
    str(tests / "pyproject.toml"),
    "--run-slow",
    "-n",
    "0",
    "-q",
    "-p",
    "no:cacheprovider",
    "--import-mode=importlib",
    "--tb=short",
    "-k",
    selection,
] + [str(tests / "tests/integration" / x) for x in files]
raise SystemExit(pytest.main(args))
