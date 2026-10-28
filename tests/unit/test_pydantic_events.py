"""Round-trip tests for all Pydantic WorkflowEvent subclasses.

Verifies construct → serialize → deserialize round-trips for every concrete
event type, checks enum field serialization to .value strings, and asserts
datetime fields produce ISO 8601 strings in model_dump(mode="json").
"""

from datetime import datetime, timezone

import pytest

from orchestrator.config.enums import AgentRunnerType, RunStatus
from orchestrator.workflow import (
    AgentChangedEvent,
    AgentErrorEvent,
    AgentOutputEvent,
    BackMergeReverted,
    ConflictResolved,
    PruneApplied,
    RunCreated,
    RunDeleted,
    RunWorktreeCommitCompleted,
    RunWorktreeCommitFailed,
    RunWorktreeCommitRequested,
    RunWorktreeCreationFailed,
    RunWorktreeCreationRequested,
    RunWorktreeUpdated,
    SignalEnqueued,
    SignalProcessed,
    TestRunCompleted,
    TestRunStarted,
    WorkflowEvent,
    deserialize_event,
)


def _legacy_usage_snapshot(value: object) -> object:
    return value


NOW = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
NOW_ISO = "2025-01-15T10:30:00Z"


def _round_trip(event: WorkflowEvent, cls: type) -> WorkflowEvent:
    """Serialize to JSON and deserialize back."""
    json_str = event.model_dump_json()
    return cls.model_validate_json(json_str)


def _assert_no_datetime_objects(d: dict) -> None:
    """Assert no raw datetime objects anywhere in a dict (recursively)."""
    for v in d.values():
        assert not isinstance(v, datetime), f"Expected str, got datetime: {v!r}"
        if isinstance(v, dict):
            _assert_no_datetime_objects(v)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, dict):
                    _assert_no_datetime_objects(item)
                assert not isinstance(item, datetime)


def test_agent_changed_event_round_trip() -> None:
    event = AgentChangedEvent(
        run_id="run-1",
        event_type="agent_changed",
        timestamp=NOW,
        old_agent=AgentRunnerType.CLI_SUBPROCESS,
        new_agent=AgentRunnerType.RETIRED,
        old_agent_runner_config={"model": "gpt-4"},
        new_agent_runner_config={"model": "claude-3"},
        reason="user_changed_on_resume",
    )
    rt = _round_trip(event, AgentChangedEvent)
    assert rt == event
    assert rt.old_agent == AgentRunnerType.CLI_SUBPROCESS
    assert rt.new_agent == AgentRunnerType.RETIRED


def test_agent_changed_event_enum_serialization() -> None:
    event = AgentChangedEvent(
        run_id="run-1",
        timestamp=NOW,
        old_agent=AgentRunnerType.CLI_SUBPROCESS,
        new_agent=AgentRunnerType.RETIRED,
    )
    assert event.event_type == "agent_changed"
    d = event.model_dump(mode="json")
    assert d["event_type"] == "agent_changed"
    assert d["old_agent"] == AgentRunnerType.CLI_SUBPROCESS.value
    assert d["new_agent"] == AgentRunnerType.RETIRED.value


def test_deserialize_event_normalizes_only_historical_runner_keys() -> None:
    payload = (
        '{"run_id":"run-legacy","event_type":"agent_changed",'
        '"timestamp":"2025-01-15T10:30:00Z","old_agent":"claude_sdk",'
        '"new_agent":"claude_sdk","old_agent_runner_config":'
        '{"note":"claude_sdk","nested":{"agent_runner_type":"claude_sdk"}},'
        '"new_agent_runner_config":{"runner_type":"claude_sdk"}}'
    )

    event = deserialize_event("agent_changed", payload)

    assert isinstance(event, AgentChangedEvent)
    assert event.old_agent is AgentRunnerType.RETIRED
    assert event.new_agent is AgentRunnerType.RETIRED
    assert event.old_agent_runner_config["note"] == "claude_sdk"
    assert event.old_agent_runner_config["nested"]["agent_runner_type"] == "retired"
    assert event.new_agent_runner_config["runner_type"] == "retired"
    assert "claude_sdk" in payload


def test_agent_output_event_round_trip() -> None:
    event = AgentOutputEvent(
        run_id="run-1",
        event_type="agent_output",
        timestamp=NOW,
        task_id="task-1",
        attempt_num=2,
        lines=["line 1", "line 2", "line 3"],
        line_offset=10,
    )
    rt = _round_trip(event, AgentOutputEvent)
    assert rt == event
    assert rt.lines == ["line 1", "line 2", "line 3"]
    assert rt.line_offset == 10


def test_agent_output_event_default_event_type() -> None:
    event = AgentOutputEvent(run_id="run-1", timestamp=NOW)
    assert event.event_type == "agent_output"


def test_agent_error_event_round_trip() -> None:
    event = AgentErrorEvent(
        run_id="run-1",
        event_type="agent_error",
        timestamp=NOW,
        task_id="task-1",
        attempt_num=1,
        error_type="AgentExecutionError",
        error_message="Process exited with code 1",
    )
    rt = _round_trip(event, AgentErrorEvent)
    assert rt == event
    assert rt.error_type == "AgentExecutionError"


def test_agent_error_event_default_event_type() -> None:
    event = AgentErrorEvent(run_id="run-1", timestamp=NOW)
    assert event.event_type == "agent_error"


def test_prune_applied_round_trip() -> None:
    event = PruneApplied(
        run_id="run-1",
        event_type="prune_applied",
        timestamp=NOW,
        commit_sha="abc123",
        files_affected=5,
        hunks_removed=10,
        lines_removed=200,
    )
    rt = _round_trip(event, PruneApplied)
    assert rt == event
    assert rt.files_affected == 5
    assert rt.lines_removed == 200


def test_test_run_started_round_trip() -> None:
    event = TestRunStarted(
        run_id="run-1",
        event_type="test_run_started",
        timestamp=NOW,
        test_run_id="tr-456",
    )
    rt = _round_trip(event, TestRunStarted)
    assert rt == event
    assert rt.test_run_id == "tr-456"


def test_test_run_completed_round_trip() -> None:
    event = TestRunCompleted(
        run_id="run-1",
        event_type="test_run_completed",
        timestamp=NOW,
        test_run_id="tr-456",
        status="passed",
        duration_ms=1500,
    )
    rt = _round_trip(event, TestRunCompleted)
    assert rt == event
    assert rt.status == "passed"
    assert rt.duration_ms == 1500


def test_conflict_resolved_round_trip() -> None:
    event = ConflictResolved(
        run_id="run-1",
        event_type="conflict_resolved",
        timestamp=NOW,
        file_path="src/foo.py",
        remaining_conflicts=3,
    )
    rt = _round_trip(event, ConflictResolved)
    assert rt == event
    assert rt.file_path == "src/foo.py"
    assert rt.remaining_conflicts == 3


def test_back_merge_reverted_round_trip() -> None:
    event = BackMergeReverted(
        run_id="run-1",
        event_type="back_merge_reverted",
        timestamp=NOW,
        reverted_commit="abc123",
        new_head="def456",
    )
    rt = _round_trip(event, BackMergeReverted)
    assert rt == event
    assert rt.reverted_commit == "abc123"
    assert rt.new_head == "def456"


def test_run_created_round_trip() -> None:
    event = RunCreated(
        run_id="run-1",
        event_type="run_created",
        timestamp=NOW,
        routine_id="routine-abc",
        project_path="/home/user/project",
        repo_name="my-repo",
        status=RunStatus.DRAFT,
        config={"key": "value"},
        parent_run_id=None,
        parent_task_id=None,
        created_at="2025-01-15T10:00:00Z",
        updated_at="2025-01-15T10:01:00Z",
        started_at="2025-01-15T10:02:00Z",
        completed_at="2025-01-15T10:03:00Z",
        agent_runner_started_at="2025-01-15T10:02:30Z",
        total_duration_ms=1500,
        total_num_actions=5,
        token_usage_by_model=[_legacy_usage_snapshot({"model": "gpt-test", "input_tokens": 3})],
    )
    rt = _round_trip(event, RunCreated)
    assert rt == event
    assert rt.routine_id == "routine-abc"
    assert rt.repo_name == "my-repo"
    assert rt.status == RunStatus.DRAFT
    assert rt.config == {"key": "value"}
    assert rt.parent_run_id is None
    assert rt.created_at == "2025-01-15T10:00:00Z"
    assert rt.updated_at == "2025-01-15T10:01:00Z"
    assert rt.started_at == "2025-01-15T10:02:00Z"
    assert rt.completed_at == "2025-01-15T10:03:00Z"
    assert rt.agent_runner_started_at == "2025-01-15T10:02:30Z"
    assert rt.total_duration_ms == 1500
    assert rt.total_num_actions == 5
    assert rt.token_usage_by_model == [
        _legacy_usage_snapshot({"model": "gpt-test", "input_tokens": 3})
    ]


def test_run_created_enum_serialization() -> None:
    event = RunCreated(
        run_id="run-1",
        event_type="run_created",
        timestamp=NOW,
        status=RunStatus.ACTIVE,
        repo_name="repo",
    )
    d = event.model_dump(mode="json")
    assert d["status"] == "active"
    _assert_no_datetime_objects(d)


def test_run_created_with_parent() -> None:
    event = RunCreated(
        run_id="run-child",
        event_type="run_created",
        timestamp=NOW,
        repo_name="repo",
        parent_run_id="run-parent",
        parent_task_id="task-parent",
    )
    rt = _round_trip(event, RunCreated)
    assert rt.parent_run_id == "run-parent"
    assert rt.parent_task_id == "task-parent"


def test_run_deleted_round_trip() -> None:
    event = RunDeleted(
        run_id="run-1",
        event_type="run_deleted",
        timestamp=NOW,
        deleted_by="user@example.com",
        reason="cleanup",
    )
    rt = _round_trip(event, RunDeleted)
    assert rt == event
    assert rt.event_type == "run_deleted"
    assert rt.deleted_by == "user@example.com"
    assert rt.reason == "cleanup"


def test_run_deleted_accepts_minimal_payload() -> None:
    event = RunDeleted(run_id="run-1", event_type="run_deleted", timestamp=NOW)
    assert event.deleted_by is None
    assert event.reason is None


def test_run_worktree_updated_round_trip() -> None:
    event = RunWorktreeUpdated(
        run_id="run-1",
        event_type="run_worktree_updated",
        timestamp=NOW,
        worktree_path="/tmp/worktrees/run-1",
        source_branch_sha="abc123",
    )
    rt = _round_trip(event, RunWorktreeUpdated)
    assert rt == event
    assert rt.worktree_path == "/tmp/worktrees/run-1"
    assert rt.source_branch_sha == "abc123"


def test_run_worktree_creation_requested_round_trip() -> None:
    event = RunWorktreeCreationRequested(
        run_id="run-1",
        event_type="run_worktree_creation_requested",
        timestamp=NOW,
        repo_name="repo",
        source_branch="main",
    )
    rt = _round_trip(event, RunWorktreeCreationRequested)
    assert rt == event
    assert rt.repo_name == "repo"
    assert rt.source_branch == "main"


def test_run_worktree_creation_failed_round_trip() -> None:
    event = RunWorktreeCreationFailed(
        run_id="run-1",
        event_type="run_worktree_creation_failed",
        timestamp=NOW,
        error="repo missing",
    )
    rt = _round_trip(event, RunWorktreeCreationFailed)
    assert rt == event
    assert rt.error == "repo missing"


def test_run_worktree_commit_requested_round_trip() -> None:
    event = RunWorktreeCommitRequested(
        run_id="run-1",
        event_type="run_worktree_commit_requested",
        timestamp=NOW,
        task_id="task-1",
        attempt_id="attempt-1",
        worktree_path="/tmp/worktrees/run-1",
        commit_type="builder_submit",
        message="Auto-commit builder changes for task task-1",
        head_before="abc123",
        reason="apply_submission",
    )
    rt = _round_trip(event, RunWorktreeCommitRequested)
    assert rt == event
    assert rt.commit_type == "builder_submit"
    assert rt.message.startswith("Auto-commit")


def test_run_worktree_commit_completed_round_trip() -> None:
    event = RunWorktreeCommitCompleted(
        run_id="run-1",
        event_type="run_worktree_commit_completed",
        timestamp=NOW,
        task_id="task-1",
        attempt_id="attempt-1",
        worktree_path="/tmp/worktrees/run-1",
        commit_type="builder_submit",
        message="Auto-commit builder changes for task task-1",
        created_commit=True,
        head_before="abc123",
        head_after="def456",
        commit_sha="def456",
        reason="apply_submission",
    )
    rt = _round_trip(event, RunWorktreeCommitCompleted)
    assert rt == event
    assert rt.created_commit is True
    assert rt.commit_sha == "def456"


def test_run_worktree_commit_failed_round_trip() -> None:
    event = RunWorktreeCommitFailed(
        run_id="run-1",
        event_type="run_worktree_commit_failed",
        timestamp=NOW,
        task_id="task-1",
        attempt_id="attempt-1",
        worktree_path="/tmp/worktrees/run-1",
        commit_type="builder_submit",
        message="Auto-commit builder changes for task task-1",
        error="git commit failed",
        head_before="abc123",
        reason="apply_submission",
    )
    rt = _round_trip(event, RunWorktreeCommitFailed)
    assert rt == event
    assert rt.error == "git commit failed"


def test_signal_enqueued_round_trip() -> None:
    event = SignalEnqueued(
        run_id="run-1",
        event_type="signal_enqueued",
        timestamp=NOW,
        signal_type="pause",
        payload={"reason": "user_requested"},
    )
    rt = _round_trip(event, SignalEnqueued)
    assert rt == event
    assert rt.signal_type == "pause"
    assert rt.payload == {"reason": "user_requested"}


def test_signal_enqueued_no_payload() -> None:
    event = SignalEnqueued(
        run_id="run-1",
        event_type="signal_enqueued",
        timestamp=NOW,
        signal_type="cancel",
    )
    rt = _round_trip(event, SignalEnqueued)
    assert rt.payload is None
    assert rt.signal_type == "cancel"


def test_signal_enqueued_serialization() -> None:
    event = SignalEnqueued(
        run_id="run-1",
        event_type="signal_enqueued",
        timestamp=NOW,
        signal_type="resume",
        payload={"extra": 42},
    )
    d = event.model_dump(mode="json")
    assert d["signal_type"] == "resume"
    assert d["payload"] == {"extra": 42}
    assert d["event_type"] == "signal_enqueued"
    _assert_no_datetime_objects(d)


def test_signal_processed_round_trip() -> None:
    event = SignalProcessed(
        run_id="run-1",
        event_type="signal_processed",
        timestamp=NOW,
        enqueued_position=42,
    )
    rt = _round_trip(event, SignalProcessed)
    assert rt == event
    assert rt.enqueued_position == 42


def test_signal_processed_default_position() -> None:
    event = SignalProcessed(
        run_id="run-1",
        event_type="signal_processed",
        timestamp=NOW,
    )
    rt = _round_trip(event, SignalProcessed)
    assert rt.enqueued_position == 0


def test_signal_processed_serialization() -> None:
    event = SignalProcessed(
        run_id="run-1",
        event_type="signal_processed",
        timestamp=NOW,
        enqueued_position=99,
    )
    d = event.model_dump(mode="json")
    assert d["enqueued_position"] == 99
    assert d["event_type"] == "signal_processed"
    _assert_no_datetime_objects(d)


def test_timestamp_default_factory() -> None:
    event = AgentOutputEvent(run_id="run-1")
    assert event.timestamp is not None
    assert event.timestamp.tzinfo is not None


def test_mutable_list_defaults_are_independent() -> None:
    first = AgentOutputEvent(run_id="r1")
    second = AgentOutputEvent(run_id="r2")
    first.lines.append("first output")
    assert second.lines == []


@pytest.mark.parametrize(
    "event,expected_type",
    [
        (AgentOutputEvent(run_id="r"), "agent_output"),
        (AgentErrorEvent(run_id="r"), "agent_error"),
        (RunDeleted(run_id="r"), "run_deleted"),
    ],
)
def test_event_type_string_value(event: WorkflowEvent, expected_type: str) -> None:
    assert event.model_dump(mode="json")["event_type"] == expected_type
    assert f'"event_type":"{expected_type}"' in event.model_dump_json()
