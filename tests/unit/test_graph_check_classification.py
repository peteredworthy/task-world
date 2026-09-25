from pathlib import Path

from orchestrator.graph_runtime.check_execution import (
    DependencyProvisionResult,
    _classify_check_result,
    _node_package_dirs,
)
from orchestrator.graph_runtime.decision_submission import (
    decision_answer_rejection_is_countable,
)
from orchestrator.graph_runtime.errors import StaleProjectionError, SubmissionCallbackConflictError


def test_candidate_missing_file_output_remains_candidate_failure() -> None:
    assert (
        _classify_check_result(
            status="failed",
            exit_code=1,
            stdout="FAILED: FileNotFoundError: No such file or directory: expected.json",
            stderr="",
            dependency_provisioning=[],
        )
        == "failed"
    )


def test_candidate_missing_import_output_remains_candidate_failure() -> None:
    assert (
        _classify_check_result(
            status="failed",
            exit_code=1,
            stdout="Error: Cannot find module './candidate-module'",
            stderr="",
            dependency_provisioning=[],
        )
        == "failed"
    )


def test_process_launch_failure_has_typed_unavailable_classification() -> None:
    assert (
        _classify_check_result(
            status="failed",
            exit_code=None,
            stdout="",
            stderr="",
            dependency_provisioning=[],
            process_launch_error=FileNotFoundError("runner executable absent"),
        )
        == "tool_unavailable"
    )


def test_candidate_exit_code_127_does_not_imply_tool_unavailable() -> None:
    assert (
        _classify_check_result(
            status="failed",
            exit_code=127,
            stdout="candidate intentionally returned 127",
            stderr="",
            dependency_provisioning=[],
        )
        == "failed"
    )


def test_dependency_provisioning_failure_is_environment_error_despite_child_text() -> None:
    assert (
        _classify_check_result(
            status="failed",
            exit_code=1,
            stdout="Cannot find module 'candidate-file'",
            stderr="",
            dependency_provisioning=[
                DependencyProvisionResult(".", "uv", "failed", "uv unavailable")
            ],
        )
        == "environment_error"
    )


def test_successful_check_retains_its_result_after_dependency_setup_failure() -> None:
    assert (
        _classify_check_result(
            status="passed",
            exit_code=0,
            stdout="",
            stderr="",
            dependency_provisioning=[
                DependencyProvisionResult("ui", "npm_ci", "failed", "npm unavailable")
            ],
        )
        == "passed"
    )


def test_answer_wording_that_says_stale_is_still_countable() -> None:
    assert decision_answer_rejection_is_countable(ValueError("stale choice wording"))


def test_typed_stale_projection_conflict_is_not_countable() -> None:
    assert not decision_answer_rejection_is_countable(
        StaleProjectionError("expected graph position did not match")
    )


def test_typed_nondecision_callback_conflict_is_not_countable() -> None:
    assert not decision_answer_rejection_is_countable(
        SubmissionCallbackConflictError("submit callback rejected: conflicting lease")
    )


def test_explicit_package_directory_does_not_provision_unrelated_root(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name":"root"}', encoding="utf-8")
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "package.json").write_text('{"name":"ui"}', encoding="utf-8")

    assert _node_package_dirs(tmp_path, "pnpm --dir ui test") == ["ui"]
    assert _node_package_dirs(tmp_path, "yarn --cwd ui test") == ["ui"]
    assert _node_package_dirs(tmp_path, "npm --prefix ui test") == ["ui"]


def test_typed_stale_cause_is_not_countable() -> None:
    try:
        try:
            raise StaleProjectionError("projection moved")
        except StaleProjectionError as cause:
            raise ValueError("submit rejected") from cause
    except ValueError as error:
        assert not decision_answer_rejection_is_countable(error)
