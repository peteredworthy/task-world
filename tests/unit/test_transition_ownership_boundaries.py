"""Permanent source boundary for lifecycle transition ownership."""

from pathlib import Path

import pytest
import yaml

from scripts.check_transition_ownership_boundaries import check_transition_ownership_boundaries


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("relative", "source", "expected"),
    [
        (
            "src/orchestrator/api/routers/runs.py",
            "def skip(run):\n    RunStatusChanged(run_id=run.id, old_status='paused', new_status='active')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/runs.py",
            "def bypass():\n    return RunStatusChanged.model_validate({'new_status': 'active'})\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/runs.py",
            "def bypass():\n    return RunStatusChanged.model_construct(new_status='active')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/runners/runtime/monitor.py",
            "def lost(run):\n    run.status = RunStatus.PAUSED\n",
            "unauthorized-lifecycle-write",
        ),
        (
            "src/orchestrator/workflow/service.py",
            "async def force(run):\n    run.status = RunStatus.CANCELLED\n",
            "unauthorized-lifecycle-write",
        ),
        (
            "src/orchestrator/workflow/__init__.py",
            "from orchestrator.workflow.commands import UpdateRunStatusCommand\n"
            "__all__ = ['UpdateRunStatusCommand']\n",
            "public-generic-status-setter",
        ),
        (
            "src/orchestrator/api/routers/runs.py",
            "def rewind(run):\n    StepIndexRewound(run_id=run.id, target_step_index=0)\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/runs.py",
            "def skip(step):\n    step.skipped = True\n    step.completed = True\n",
            "unauthorized-lifecycle-write",
        ),
        (
            "src/orchestrator/runners/runtime/monitor.py",
            "def lost(run_row):\n    run_row.status = RunStatus.PAUSED\n",
            "unauthorized-lifecycle-write",
        ),
        (
            "src/orchestrator/db/access/mutations.py",
            "def force():\n    update(TaskModel).where(TaskModel.id == 't').values(status='failed')\n",
            "unauthorized-lifecycle-write",
        ),
        (
            "src/orchestrator/api/routers/runs.py",
            "def force(make_event):\n    make_event('run_lifecycle_changed', {'to_state': 'failed'})\n",
            "unauthorized-graph-lifecycle-producer",
        ),
        (
            "src/orchestrator/graph/commands/schedule.py",
            "def force(make_event):\n    make_event('run_lifecycle_changed', {'to_state': 'failed'})\n",
            "unauthorized-graph-lifecycle-producer",
        ),
        (
            "src/orchestrator/workflow/commands/clarifications.py",
            "class RecordClarificationResponseCommand(BaseModel):\n    new_status: TaskStatus\n",
            "public-generic-status-setter",
        ),
        (
            "src/orchestrator/workflow/commands/attempt_and_fanout.py",
            "class UpdateLatestAttemptCommand(BaseModel):\n"
            "    new_task_status: TaskStatus | None = None\n",
            "public-generic-status-setter",
        ),
        (
            "src/orchestrator/workflow/commands/attempt_and_fanout.py",
            "class CreateFanOutChildrenCommand(BaseModel):\n"
            "    parent_new_status: TaskStatus | None = None\n",
            "public-generic-status-setter",
        ),
        (
            "src/orchestrator/api/routers/runs.py",
            "def bypass(cmd):\n    ClarificationResponded(new_status=cmd.new_status)\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/backdoor.py",
            "def bypass():\n    FanOutChildrenReset(run_id='r', parent_task_id='p')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/runners/runtime/monitor.py",
            "def bypass():\n    FanOutChildRetried(run_id='r', child_task_id='c')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/backdoor.py",
            "def bypass():\n    TaskReverted(run_id='r', task_id='t')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/backdoor.py",
            "def bypass():\n    ClarificationRequested(run_id='r', task_id='t')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/backdoor.py",
            "def bypass():\n    TaskAttemptCreated(run_id='r', task_id='t')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/api/routers/backdoor.py",
            "def bypass():\n    StepCompleted(run_id='r', step_id='s')\n",
            "unauthorized-transition-producer",
        ),
    ],
)
def test_representative_bypass_is_rejected(
    tmp_path: Path, relative: str, source: str, expected: str
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(source)

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert expected in {violation.code for violation in violations}


def test_decode_of_accepted_history_remains_permitted(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/signals/consumer.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "async def _rebuild_projector():\n"
        "    data = json.loads(row.payload)\n"
        "    event = RunStatusChanged.model_validate(data)\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize("method", ("model_validate", "model_construct"))
@pytest.mark.parametrize(
    ("import_source", "event_reference"),
    (
        ("from orchestrator.workflow import events", "events"),
        ("import orchestrator.workflow.events as transition_events", "transition_events"),
        ("from orchestrator import workflow as lifecycle", "lifecycle.events"),
    ),
)
def test_qualified_event_factory_in_new_route_is_rejected(
    tmp_path: Path, method: str, import_source: str, event_reference: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    argument = (
        "{'new_status': 'completed'}" if method == "model_validate" else "new_status='completed'"
    )
    path.write_text(
        f"{import_source}\n"
        f"def bypass():\n    return {event_reference}.RunStatusChanged.{method}({argument})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-transition-producer" in {violation.code for violation in violations}


def test_loaded_orm_row_lifecycle_write_in_new_route_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "async def bypass(session, run_id):\n"
        "    row = await session.get(RunModel, run_id)\n"
        "    row.status = 'completed'\n"
        "    await session.commit()\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 3) in {
        (violation.code, violation.line) for violation in violations
    }


def test_typed_orm_alias_lifecycle_write_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel as StoredRun\n"
        "def bypass(row: StoredRun):\n"
        "    alias = row\n"
        "    alias.status = 'completed'\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 4) in {
        (violation.code, violation.line) for violation in violations
    }


def test_unrelated_event_module_and_untyped_row_are_not_flagged(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from unrelated_package import events\n"
        "async def unrelated(session):\n"
        "    row = await session.get(OtherModel, 'id')\n"
        "    row.status = 'completed'\n"
        "    return events.RunStatusChanged.model_construct()\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_run_application_must_use_guarded_event_factory(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/commands/status_mutations.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def handle_legacy_run_action():\n    RunStatusChanged(run_id='r')\n"
        "def bypass():\n    RunStatusChanged(run_id='r')\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert [(violation.code, violation.line) for violation in violations] == [
        ("unauthorized-transition-producer", 2),
        ("unauthorized-transition-producer", 4),
    ]


def test_step_approval_owner_must_call_policy_and_guard(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/commands/step_gates.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "async def handle_record_step_human_approval(cmd):\n"
        "    event = StepHumanApprovalRecorded(run_id=cmd.run_id)\n"
        "    return event\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unproven-step-approval" in {violation.code for violation in violations}


def test_manual_gate_copy_write_exception_is_function_scoped(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/commands/status_mutations.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def handle_skip_manual_gate(run):\n"
        "    run = run.model_copy(deep=True)\n"
        "    step = run.steps[0]\n"
        "    step.skipped = True\n"
        "def bypass(step):\n    step.skipped = True\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert len(violations) == 1
    assert violations[0].code == "unauthorized-lifecycle-write"
    assert violations[0].line == 6


def test_manual_gate_writer_requires_copy_before_lifecycle_mutation(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/commands/status_mutations.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def handle_skip_manual_gate(run):\n    step = run.steps[0]\n    step.skipped = True\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unproven-manual-copy" in {violation.code for violation in violations}
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_copy_policy_writer_requires_an_explicit_deep_copy(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/engine/transitions.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def decide_step_progression(run):\n"
        "    candidate = run\n"
        "    return _progress_step_copy(candidate)\n"
        "def _progress_step_copy(candidate):\n"
        "    candidate_step = candidate.steps[0]\n"
        "    candidate_step.completed = True\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unproven-policy-copy" in {violation.code for violation in violations}
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_copy_policy_writer_is_scoped_to_the_proven_policy(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/engine/transitions.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def decide_step_progression(run):\n"
        "    candidate = run.model_copy(deep=True)\n"
        "    return _progress_step_copy(candidate)\n"
        "def _progress_step_copy(candidate):\n"
        "    candidate_step = candidate.steps[0]\n"
        "    candidate_step.completed = True\n"
        "def bypass(step):\n"
        "    step.completed = True\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert [(violation.code, violation.line) for violation in violations] == [
        ("unauthorized-lifecycle-write", 8)
    ]


def test_copy_policy_cannot_mutate_its_original_input(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/engine/transitions.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def decide_step_progression(run):\n"
        "    candidate = run.model_copy(deep=True)\n"
        "    run.status = 'completed'\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert [(violation.code, violation.line) for violation in violations] == [
        ("unauthorized-lifecycle-write", 3)
    ]


def test_in_memory_adapter_must_invoke_pure_decision(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/engine/transitions.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def _apply_task_decision_to_legacy_object(task):\n    task.status = 'completed'\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "adapter-bypasses-policy" in {violation.code for violation in violations}


def test_accepted_event_factory_must_raise_on_rejected_decision(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/legacy_policy.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def legacy_run_event_from_decision(decision):\n"
        "    if not decision.accepted:\n"
        "        pass\n"
        "    return RunStatusChanged(new_status='completed')\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unguarded-event-factory" in {violation.code for violation in violations}
    assert "unauthorized-transition-producer" in {violation.code for violation in violations}


def test_status_bearing_event_requires_policy_provenance(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/commands/attempt_and_fanout.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def bypass(decision):\n    return AttemptUpdated(new_task_status=decision.task.status)\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-transition-producer" in {violation.code for violation in violations}


def test_same_status_sql_reservation_is_allowed_but_transition_is_not(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/workflow/service.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def reserve(expected):\n"
        "    update(RunModel).where(RunModel.status == expected).values(status=expected)\n"
        "def bypass(expected):\n"
        "    update(RunModel).where(RunModel.status == expected).values(status='completed')\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert [(violation.code, violation.line) for violation in violations] == [
        ("unauthorized-lifecycle-write", 4)
    ]


def test_checker_covers_current_production_tree_and_commit_hook() -> None:
    assert not check_transition_ownership_boundaries(ROOT)
    configuration = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    hooks = [hook for repo in configuration["repos"] for hook in repo["hooks"]]
    assert any(
        hook["id"] == "transition-ownership-boundaries"
        and hook["entry"] == "uv run python scripts/check_transition_ownership_boundaries.py"
        for hook in hooks
    )
