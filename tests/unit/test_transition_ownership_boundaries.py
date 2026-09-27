"""Permanent source boundary for lifecycle transition ownership."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from orchestrator.db import RunModel, StepModel, TaskModel
from scripts.check_transition_ownership_boundaries import check_transition_ownership_boundaries


ROOT = Path(__file__).resolve().parents[2]


def test_force_accept_caller_applies_policy_run_action_without_status_branch() -> None:
    source = (ROOT / "src/orchestrator/workflow/engine/engine.py").read_text()
    start = source.index("    def force_accept(")
    end = source.index("\n    def ", start + 5)
    body = source[start:end]
    assert "decision.run_action" in body
    assert "run.status == RunStatus.FAILED" not in body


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
        (
            "src/orchestrator/api/routers/runs.py",
            "def approve_step(step_config):\n"
            "    return step_config.gate.type == GateType.HUMAN_APPROVAL\n",
            "caller-owned-gate-eligibility",
        ),
        (
            "src/orchestrator/runners/runtime/monitor.py",
            "async def on_agent_died(run):\n"
            "    if run.status != RunStatus.ACTIVE:\n"
            "        return False\n",
            "caller-owned-run-legality",
        ),
        (
            "src/orchestrator/workflow/service.py",
            "def execute_script_task(run):\n"
            "    StepCompleted(run_id=run.id, step_id=run.steps[0].id)\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/workflow/service.py",
            "def repeat(run):\n    StepRepeated(run_id=run.id, step_id='s')\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/workflow/service.py",
            "def advance(run):\n    RunStepAdvanced(run_id=run.id, from_step_index=0, "
            "to_step_index=1)\n",
            "unauthorized-transition-producer",
        ),
        (
            "src/orchestrator/workflow/service.py",
            "def rewind(run):\n    RunStepBackward(run_id=run.id, from_step_index=1, "
            "to_step_index=0)\n",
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


@pytest.mark.parametrize(
    ("relative", "source"),
    [
        (
            "src/orchestrator/api/routers/runs.py",
            "def _run_to_response(step_config):\n"
            "    return step_config.gate.type == GateType.HUMAN_APPROVAL\n",
        ),
        (
            "src/orchestrator/runners/runtime/monitor.py",
            "async def recover_active_runs_on_startup(repo):\n"
            "    return await repo.list_liveness_records_by_status(RunStatus.ACTIVE)\n",
        ),
        (
            "src/orchestrator/api/routers/runs.py",
            "def resource_display(run):\n    return run.status\n",
        ),
    ],
)
def test_no_event_decision_guard_allows_display_and_resource_queries(
    tmp_path: Path, relative: str, source: str
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(source)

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


@pytest.mark.parametrize(
    ("import_source", "event_reference"),
    (
        ("from orchestrator.workflow import RunStatusChanged as Changed", "Changed"),
        ("from orchestrator.workflow import events as lifecycle", "lifecycle.RunStatusChanged"),
        ("import orchestrator.workflow.events as lifecycle", "lifecycle.RunStatusChanged"),
    ),
)
def test_event_constructor_import_forms_are_rejected(
    tmp_path: Path, import_source: str, event_reference: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"{import_source}\ndef bypass():\n    return {event_reference}(new_status='completed')\n"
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


def test_module_qualified_orm_row_write_in_new_route_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "import orchestrator.db as db\n"
        "async def bypass(session, run_id):\n"
        "    row = await session.get(db.RunModel, run_id)\n"
        "    row.status = 'completed'\n"
        "    await session.commit()\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 4) in {
        (violation.code, violation.line) for violation in violations
    }


def test_aliased_sql_update_in_new_route_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update as change\n"
        "async def bypass(session, run_id):\n"
        "    await session.execute("
        "change(RunModel).where(RunModel.id == run_id).values(status='completed'))\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    ("model", "field", "assigned"),
    (
        ("RunModel", "status", "'completed'"),
        ("TaskModel", "status", "'completed'"),
        ("StepModel", "completed", "True"),
    ),
)
@pytest.mark.parametrize(
    ("import_template", "model_template"),
    (
        ("from orchestrator.db import {model} as Stored", "Stored"),
        ("import orchestrator.db as db", "db.{model}"),
        ("from orchestrator import db as storage", "storage.{model}"),
    ),
)
def test_orm_model_import_forms_protect_lifecycle_fields(
    tmp_path: Path,
    model: str,
    field: str,
    assigned: str,
    import_template: str,
    model_template: str,
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"{import_template.format(model=model)}\n"
        "async def bypass(session, identifier):\n"
        f"    row = await session.get({model_template.format(model=model)}, identifier)\n"
        f"    row.{field} = {assigned}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 4) in {
        (violation.code, violation.line) for violation in violations
    }


@pytest.mark.parametrize(
    ("model", "field", "assigned"),
    (
        ("RunModel", "status", "'completed'"),
        ("TaskModel", "status", "'completed'"),
        ("StepModel", "completed", "True"),
    ),
)
@pytest.mark.parametrize(
    ("import_source", "update_reference"),
    (
        ("from sqlalchemy import update as change", "change"),
        ("import sqlalchemy as sa", "sa.update"),
        ("from sqlalchemy.sql import update as change", "change"),
    ),
)
def test_sql_update_import_forms_protect_lifecycle_fields(
    tmp_path: Path,
    model: str,
    field: str,
    assigned: str,
    import_source: str,
    update_reference: str,
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"{import_source}\n"
        "async def bypass(session, identifier):\n"
        f"    await session.execute({update_reference}({model})"
        f".where({model}.id == identifier).values({field}={assigned}))\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_unrelated_model_and_sql_update_aliases_are_not_flagged(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "import unrelated.db as db\n"
        "from unrelated import update as change\n"
        "async def unrelated(session, identifier):\n"
        "    row = await session.get(db.RunModel, identifier)\n"
        "    row.status = 'completed'\n"
        "    await session.execute(change(RunModel).values(status='completed'))\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_sql_update_statement_alias_is_rejected_at_construction(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "async def bypass(session):\n"
        "    stmt = update(RunModel).values(status='completed')\n"
        "    await session.execute(stmt)\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 3) in {
        (violation.code, violation.line) for violation in violations
    }


def test_module_import_sqlalchemy_update_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "import sqlalchemy\n"
        "def bypass():\n"
        "    sqlalchemy.update(RunModel).values(status='completed')\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 3) in {
        (violation.code, violation.line) for violation in violations
    }


def test_literal_mapping_sql_update_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "def bypass():\n"
        "    update(RunModel).values({'status': 'completed'})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 3) in {
        (violation.code, violation.line) for violation in violations
    }


def test_session_scalar_chained_select_row_write_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "async def bypass(session, ident):\n"
        "    row = await session.scalar(select(RunModel).where(RunModel.id == ident))\n"
        "    row.status = 'completed'\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 4) in {
        (violation.code, violation.line) for violation in violations
    }


@pytest.mark.parametrize(
    ("model", "field", "assigned"),
    (
        ("RunModel", "status", "'completed'"),
        ("TaskModel", "status", "'completed'"),
        ("StepModel", "completed", "True"),
    ),
)
@pytest.mark.parametrize(
    ("import_source", "update_reference", "values_template"),
    (
        ("import sqlalchemy", "sqlalchemy.update", "{field}={assigned}"),
        ("import sqlalchemy as sa", "sa.update", "{{'{field}': {assigned}}}"),
        ("from sqlalchemy import update as change", "change", "dict({field}={assigned})"),
        ("from sqlalchemy.sql import update", "update", "**{{'{field}': {assigned}}}"),
    ),
)
def test_sql_update_literal_value_forms_protect_lifecycle_fields(
    tmp_path: Path,
    model: str,
    field: str,
    assigned: str,
    import_source: str,
    update_reference: str,
    values_template: str,
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    values = values_template.format(field=field, assigned=assigned)
    path.write_text(
        f"{import_source}\n"
        "async def bypass(session):\n"
        f"    await session.execute({update_reference}({model}).values({values}))\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 3) in {
        (violation.code, violation.line) for violation in violations
    }


@pytest.mark.parametrize(
    ("model", "field", "assigned"),
    (
        ("RunModel", "status", "'completed'"),
        ("TaskModel", "status", "'completed'"),
        ("StepModel", "completed", "True"),
    ),
)
@pytest.mark.parametrize(
    ("import_source", "select_reference", "query", "row_expression"),
    (
        (
            "import sqlalchemy",
            "sqlalchemy.select",
            "",
            "await session.scalar({select})",
        ),
        (
            "import sqlalchemy as sa",
            "sa.select",
            "",
            "await session.scalar({select}.where({model}.id == ident))",
        ),
        (
            "from sqlalchemy import select as choose",
            "choose",
            "result = await session.execute({select}.where({model}.id == ident))\n",
            "result.scalar_one()",
        ),
        (
            "from sqlalchemy.sql import select",
            "select",
            "result = await session.scalars({select}.filter_by(id=ident))\n",
            "result.first()",
        ),
    ),
)
def test_sql_select_scalar_forms_protect_lifecycle_rows(
    tmp_path: Path,
    model: str,
    field: str,
    assigned: str,
    import_source: str,
    select_reference: str,
    query: str,
    row_expression: str,
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    selected = f"{select_reference}({model})"
    path.write_text(
        f"{import_source}\n"
        "async def bypass(session, ident):\n"
        + (f"    {query.format(select=selected, model=model)}" if query else "")
        + f"    row = {row_expression.format(select=selected, model=model)}\n"
        + f"    row.{field} = {assigned}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "statement",
    (
        "sqlalchemy.update(OtherModel).values({'status': 'completed'})",
        "sqlalchemy.update(RunModel).values({'description': 'completed'})",
        "sqlalchemy.update(RunModel).where(RunModel.status == expected).values({'status': expected})",
    ),
)
def test_sql_update_literal_negative_controls(tmp_path: Path, statement: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text("import sqlalchemy\ndef unrelated(expected):\n    " + statement + "\n")

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_sql_select_other_model_row_write_is_not_flagged(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "import sqlalchemy\n"
        "async def unrelated(session):\n"
        "    row = await session.scalar(sqlalchemy.select(OtherModel).where(OtherModel.id == 1))\n"
        "    row.status = 'completed'\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    ("body", "field", "expected"),
    (
        (
            "session.execute(update(RunModel).values({RunModel.status: 'completed'}))",
            "status",
            "completed",
        ),
        (
            "session.execute(update(RunModel.__table__).values({RunModel.__table__.c.status: 'completed'}))",
            "status",
            "completed",
        ),
        (
            "session.execute(update(RunModel.__table__).values({RunModel.__table__.c['status']: 'completed'}))",
            "status",
            "completed",
        ),
        (
            "stmt = update(RunModel).where(RunModel.id == 'r')\n"
            "    session.execute(stmt.values(status='completed'))",
            "status",
            "completed",
        ),
        (
            "query = session.query(RunModel).filter(RunModel.id == 'r')\n"
            "    query.update({'status': 'completed'})",
            "status",
            "completed",
        ),
        (
            "session.execute(update(RunModel), [{'id': 'r', 'status': 'completed'}])",
            "status",
            "completed",
        ),
        (
            "session.bulk_update_mappings(RunModel, [{'id': 'r', 'status': 'completed'}])",
            "status",
            "completed",
        ),
        ("session.execute(update(RunModel).values(current_step_index=2))", "current_step_index", 2),
        (
            "session.execute(update(RunModel).values(pause_reason='waiting'))",
            "pause_reason",
            "waiting",
        ),
        (
            "changes = {'status': 'completed'}\n"
            "    session.execute(update(RunModel).values(**changes))",
            "status",
            "completed",
        ),
    ),
)
def test_sqlalchemy_lifecycle_write_forms_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, body: str, field: str, expected: object
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}

    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert getattr(row, field) == expected


@pytest.mark.parametrize(
    ("model", "field", "value"),
    (
        ("RunModel", "status", "'completed'"),
        ("RunModel", "pause_reason", "'waiting'"),
        ("RunModel", "last_error", "'failed'"),
        ("RunModel", "current_step_index", "2"),
        ("TaskModel", "status", "'completed'"),
        ("TaskModel", "current_attempt", "2"),
        ("TaskModel", "pending_action_type", "'approval'"),
        ("TaskModel", "pending_clarification_id", "'c'"),
        ("StepModel", "completed", "True"),
        ("StepModel", "skipped", "True"),
        ("StepModel", "skip_reason", "'manual'"),
        ("StepModel", "human_approval", "{'approved': True}"),
    ),
)
def test_all_scoped_sql_lifecycle_fields_are_rejected(
    tmp_path: Path, model: str, field: str, value: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        f"def bypass():\n    update({model}).values({{{model}.{field}: {value}}})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_non_lifecycle_sql_update_executes_without_checker_violation(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "from orchestrator.db import RunModel\n"
        "def update_metadata(session):\n"
        "    changes = {'repo_name': 'renamed'}\n"
        "    session.execute(update(RunModel).values(**changes))\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))

    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    update_metadata = cast(Callable[[Session], None], namespace["update_metadata"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        update_metadata(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.repo_name == "renamed"
        assert row.status == "cancelled"


@pytest.mark.parametrize(
    "body",
    (
        "stmt = update(RunModel)\n    stmt = update(OtherModel)\n    stmt.values(status='completed')",
        "query = session.query(RunModel)\n"
        "    query = session.query(OtherModel)\n"
        "    query.update({'status': 'completed'})",
        "changes = {'status': 'completed'}\n"
        "    changes = {'repo_name': 'renamed'}\n"
        "    update(RunModel).values(**changes)",
        "update(RunModel).where(RunModel.status == expected).values({'status': expected})",
    ),
)
def test_sql_write_provenance_negative_controls(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\ndef unrelated(session, expected):\n    " + body + "\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_unknown_local_mapping_on_lifecycle_model_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "def bypass(changes):\n"
        "    update(RunModel).values(**changes)\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_dynamic_column_key_on_lifecycle_model_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "def bypass(field):\n"
        "    update(RunModel).values({getattr(RunModel, field): 'completed'})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_parameter_mapping_shadows_non_lifecycle_module_mapping(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "changes = {'repo_name': 'renamed'}\n"
        "def bypass(changes):\n"
        "    update(RunModel).values(**changes)\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    ("relative", "function", "model", "field", "value"),
    (
        (
            "src/orchestrator/workflow/commands/status_mutations.py",
            "handle_start_fan_out_parent",
            "RunModel",
            "pause_reason",
            "'waiting'",
        ),
        (
            "src/orchestrator/workflow/commands/attempt_and_fanout.py",
            "handle_retry_fan_out_child",
            "TaskModel",
            "current_attempt",
            "2",
        ),
    ),
)
def test_sql_reservation_owner_does_not_exempt_other_lifecycle_writes(
    tmp_path: Path, relative: str, function: str, model: str, field: str, value: str
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        f"def {function}():\n"
        f"    update({model}).values({field}={value})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    ("statement", "call", "table", "field", "expected"),
    (
        (
            "UPDATE runs SET status='completed' WHERE id='r'",
            "await session.execute(text({sql}))",
            "runs",
            "status",
            "completed",
        ),
        (
            "UPDATE runs SET pause_reason='waiting' WHERE id='r'",
            "await conn.exec_driver_sql({sql})",
            "runs",
            "pause_reason",
            "waiting",
        ),
        (
            "UPDATE tasks SET status='completed' WHERE id='r'",
            "await session.execute(text({sql}))",
            "tasks",
            "status",
            "completed",
        ),
        (
            "UPDATE tasks SET current_attempt=2 WHERE id='r'",
            "await conn.exec_driver_sql({sql})",
            "tasks",
            "current_attempt",
            2,
        ),
        (
            "UPDATE steps SET completed=1 WHERE id='r'",
            "await session.execute(text({sql}))",
            "steps",
            "completed",
            1,
        ),
        (
            "UPDATE steps SET skip_reason='manual' WHERE id='r'",
            "await conn.exec_driver_sql({sql})",
            "steps",
            "skip_reason",
            "manual",
        ),
    ),
)
def test_literal_raw_sql_lifecycle_writes_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, statement: str, call: str, table: str, field: str, expected: object
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import text\n"
        "async def bypass(session, conn):\n"
        f"    {call.format(sql=repr(statement))}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, {field} TEXT)")
        connection.exec_driver_sql(f"INSERT INTO {table} (id, {field}) VALUES ('r', NULL)")
        if "exec_driver_sql" in call:
            connection.exec_driver_sql(statement)
        else:
            connection.execute(text(statement))
        actual = connection.exec_driver_sql(f"SELECT {field} FROM {table} WHERE id='r'").scalar()
        assert actual == expected or str(actual) == str(expected)


@pytest.mark.parametrize(
    "statement",
    (
        "UPDATE other_table SET status='completed' WHERE id='r'",
        "UPDATE runs SET repo_name='renamed' WHERE id='r'",
        "SELECT 'UPDATE runs SET status=completed'",
        "UPDATE tasks SET current_attempt=current_attempt WHERE id='r'",
        "-- UPDATE runs SET status='completed'\nSELECT 1",
        "INSERT INTO other_table (id, status) VALUES ('r', 'completed')",
    ),
)
def test_literal_raw_sql_negative_controls(tmp_path: Path, statement: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import text\n"
        "async def unrelated(session):\n"
        f"    await session.execute(text({statement!r}))\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    ("prefix", "body"),
    (
        (
            "from sqlalchemy import text as sql_text",
            "statement = sql_text(\"UPDATE runs SET status='completed' WHERE id='r'\")\n"
            "    await session.execute(statement)",
        ),
        (
            "from sqlalchemy import text",
            "sql = \"UPDATE runs SET status='completed' WHERE id='r'\"\n"
            "    await session.execute(text(sql))",
        ),
        (
            "import sqlalchemy as sa",
            "await session.execute(sa.text(\"UPDATE runs SET status='completed' WHERE id='r'\"))",
        ),
        (
            "from sqlalchemy import text",
            "sql = \"UPDATE runs SET status='completed' WHERE id='r'\"\n"
            "    await conn.exec_driver_sql(sql)",
        ),
        (
            "from sqlalchemy import text",
            "await session.execute(text(\"UPDATE runs SET repo_name='WHERE', status='completed' WHERE id='r'\"))",
        ),
        (
            "from sqlalchemy import text",
            'await session.execute(text("UPDATE runs SET status=source.status FROM status_source AS source WHERE runs.id=source.id"))',
        ),
    ),
)
def test_literal_raw_sql_provenance_forms_are_rejected(
    tmp_path: Path, prefix: str, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(f"{prefix}\nasync def bypass(session, conn):\n    {body}\n")

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    ("table", "field"),
    tuple(
        (table, field)
        for table, fields in (
            ("runs", ("status", "pause_reason", "last_error", "current_step_index")),
            (
                "tasks",
                ("status", "current_attempt", "pending_action_type", "pending_clarification_id"),
            ),
            ("steps", ("completed", "skipped", "skip_reason", "human_approval")),
        )
        for field in fields
    ),
)
def test_literal_raw_sql_all_scoped_fields_are_rejected(
    tmp_path: Path, table: str, field: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    statement = f"UPDATE {table} SET {field} = :value WHERE id = :id"
    path.write_text(
        "from sqlalchemy import text\n"
        "async def bypass(session):\n"
        f"    await session.execute(text({statement!r}), {{'value': 1, 'id': 'r'}})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_bare_string_execute_is_not_treated_as_sqlalchemy_text(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "async def unrelated(session):\n"
        "    sql = \"UPDATE runs SET status='completed'\"\n"
        "    await session.execute(sql)\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_unrelated_text_factory_is_not_treated_as_sqlalchemy(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from unrelated import text\n"
        "async def unrelated(session):\n"
        "    await session.execute(text(\"UPDATE runs SET status='completed'\"))\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    ("body", "driver"),
    (
        (
            "target = 'completed'\n"
            "    sql = f\"UPDATE runs SET status = '{target}' WHERE id = 'r'\"\n"
            "    await session.execute(text(sql))",
            False,
        ),
        (
            "column = 'status'\n"
            "    sql = 'UPDATE runs SET ' + column + ' = :v WHERE id=:id'\n"
            "    await conn.exec_driver_sql(sql, {'v': 'completed', 'id': 'r'})",
            True,
        ),
    ),
)
def test_computed_raw_sql_lifecycle_writes_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, body: str, driver: bool
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(f"from sqlalchemy import text\nasync def bypass(session, conn):\n    {body}\n")

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE runs (id TEXT PRIMARY KEY, status TEXT)")
        connection.exec_driver_sql("INSERT INTO runs (id, status) VALUES ('r', 'cancelled')")
        if driver:
            column = "status"
            sql = "UPDATE runs SET " + column + " = :v WHERE id=:id"
            connection.exec_driver_sql(sql, {"v": "completed", "id": "r"})
        else:
            target = "completed"
            sql = f"UPDATE runs SET status = '{target}' WHERE id = 'r'"
            connection.execute(text(sql))
        assert (
            connection.exec_driver_sql("SELECT status FROM runs WHERE id='r'").scalar()
            == "completed"
        )


@pytest.mark.parametrize(
    "body",
    (
        "sql = build_sql()\n    await session.execute(text(sql))",
        "sql = build_sql()\n    await conn.exec_driver_sql(sql)",
    ),
)
def test_unresolved_raw_sql_is_rejected_from_new_route(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import text\nasync def bypass(session, conn):\n    " + body + "\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "sql = 'SELECT status FROM runs WHERE id='r''\n    await session.execute(text(sql))",
        "column = 'repo_name'\n"
        "    sql = 'UPDATE runs SET ' + column + ' = :v WHERE id=:id'\n"
        "    await conn.exec_driver_sql(sql, {'v': 'renamed', 'id': 'r'})",
    ),
)
def test_computed_raw_sql_non_lifecycle_controls(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import text\nasync def unrelated(session, conn):\n    " + body + "\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_augmented_literal_sql_assignment_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "async def bypass(conn):\n"
        "    sql = 'UPDATE runs SET '\n"
        "    sql += \"status='completed' WHERE id='r'\"\n"
        "    await conn.exec_driver_sql(sql)\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        'session.execute(text("UPDATE runs SET status=:status WHERE id=:id").bindparams(status="completed", id="r"))',
        'session.execute(RunModel.__table__.update().where(RunModel.id=="r").values(status="completed"))',
        'session.execute(update(RunModel).where(RunModel.id=="r").ordered_values((RunModel.status,"completed")))',
        'changes={"status":"completed"}; session.execute(update(RunModel).where(RunModel.id=="r").values(dict(changes)))',
        "session.execute(text(\"WITH target AS (SELECT 'r' AS id) UPDATE runs SET status='completed' WHERE id IN (SELECT id FROM target)\"))",
        'row=session.query(RunModel).filter_by(id="r").one(); row.status="completed"',
        'row=session.query(RunModel).filter_by(id="r").first(); row.status="completed"',
        'for row in session.scalars(select(RunModel).where(RunModel.id=="r")):\n        row.status="completed"',
        'stmt=select(RunModel).where(RunModel.id=="r"); row=session.scalar(stmt); row.status="completed"',
        "session.execute(statement=text(\"UPDATE runs SET status='completed' WHERE id='r'\"))",
        'session.execute(update(RunModel), params=[{"id":"r","status":"completed"}])',
        'session.bulk_update_mappings(mapper=RunModel,mappings=[{"id":"r","status":"completed"}])',
        'table=RunModel.__table__; session.execute(update(table).where(table.c.id=="r").values(status="completed"))',
        "session.execute(text(\"UPDATE runs SET (status, pause_reason)=('completed', NULL) WHERE id='r'\"))",
    ),
)
def test_common_sqlalchemy_write_sinks_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update, text, select\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}

    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"


@pytest.mark.parametrize(
    "body",
    (
        "session.execute(select(RunModel))",
        'session.execute(RunModel.__table__.update().values(repo_name="renamed"))',
        'session.execute(update(RunModel).ordered_values((RunModel.repo_name,"renamed")))',
        'changes={"repo_name":"renamed"}; session.execute(update(RunModel).values(dict(changes)))',
        "session.execute(text(\"WITH target AS (SELECT 'r' AS id) UPDATE runs SET repo_name='renamed' WHERE id IN (SELECT id FROM target)\"))",
        'row=session.query(RunModel).first(); row.repo_name="renamed"',
        'for row in session.scalars(select(RunModel)):\n        row.repo_name="renamed"',
        'stmt=select(RunModel); row=session.scalar(stmt); row.repo_name="renamed"',
        'session.execute(update(RunModel), params=[{"id":"r","repo_name":"renamed"}])',
        'session.bulk_update_mappings(mapper=RunModel,mappings=[{"id":"r","repo_name":"renamed"}])',
        'table=RunModel.__table__; session.execute(update(table).values(repo_name="renamed"))',
        "session.execute(text(\"UPDATE runs SET (repo_name, updated_at)=('renamed', '2026-01-01') WHERE id='r'\"))",
    ),
)
def test_common_sqlalchemy_read_and_non_lifecycle_sinks_are_allowed(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update, text, select\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    ("model", "field", "assigned"),
    (
        ("RunModel", "status", "'completed'"),
        ("TaskModel", "status", "'completed'"),
        ("StepModel", "completed", "True"),
    ),
)
@pytest.mark.parametrize(
    "body",
    (
        "session.execute({model}.__table__.update().values({field}={assigned}))",
        "session.execute(update({model}).ordered_values(({model}.{field},{assigned})))",
        "session.execute(update({model}), params=[{{'id':'r','{field}':{assigned}}}])",
        "session.bulk_update_mappings(mapper={model},mappings=[{{'id':'r','{field}':{assigned}}}])",
        "row=session.query({model}).first(); row.{field}={assigned}",
        "for row in session.scalars(select({model})):\n        row.{field}={assigned}",
    ),
)
def test_common_write_sink_matrix_covers_each_scoped_model(
    tmp_path: Path, model: str, field: str, assigned: str, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update, select\n"
        "from orchestrator.db import RunModel, TaskModel, StepModel\n"
        "def bypass(session):\n"
        f"    {body.format(model=model, field=field, assigned=assigned)}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize("model", ("RunModel", "TaskModel", "StepModel"))
@pytest.mark.parametrize("statement", ("insert({model})", "{model}.__table__.insert()"))
def test_scoped_sqlalchemy_inserts_require_an_owner(
    tmp_path: Path, model: str, statement: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import insert\n"
        "from orchestrator.db import RunModel, TaskModel, StepModel\n"
        "def bypass(session):\n"
        f"    session.execute({statement.format(model=model)})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    ("import_line", "expression"),
    (
        (
            "from sqlalchemy.dialects.sqlite import insert as sqlite_insert",
            "sqlite_insert(RunModel)",
        ),
        ("import sqlalchemy.dialects.sqlite as sqlite", "sqlite.insert(RunModel)"),
        ("import sqlalchemy as sa", "sa.insert(RunModel)"),
    ),
)
def test_sqlalchemy_insert_import_forms_are_scoped(
    tmp_path: Path, import_line: str, expression: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"{import_line}\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    session.execute({expression})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_unrelated_local_insert_function_is_not_sqlalchemy(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel\n"
        "def insert(model):\n"
        "    return model\n"
        "def unrelated():\n"
        "    insert(RunModel)\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "row=session.get(RunModel,'r'); setattr(row,'status','completed')",
        "row=session.get(RunModel,'r'); changes={'status':'completed'}\n    "
        "for key,value in changes.items():\n        setattr(row,key,value)",
        "session.get(RunModel,'r').status='completed'",
        "session.scalar(select(RunModel).where(RunModel.id=='r')).status='completed'",
        "session.query(RunModel).filter_by(id='r').one().status='completed'",
        "row,=session.execute(select(RunModel).where(RunModel.id=='r')).one(); "
        "row.status='completed'",
        "for row, in session.execute(select(RunModel).where(RunModel.id=='r')):\n"
        "        row.status='completed'",
        "for item in session.scalars(select(RunModel)).all():\n        item.status='completed'",
        "item=session.scalars(select(RunModel)).all()[0]; item.status='completed'",
        "item=session.execute(select(RunModel)).one()[0]; item.status='completed'",
        "item=session.get(entity=RunModel, ident='r'); item.status='completed'",
        "item=session.scalar(statement=select(RunModel)); item.status='completed'",
        "for item in session.query(RunModel).all():\n        item.status='completed'",
        "items=session.scalars(select(RunModel)).all()\n    "
        "for item in items:\n        item.status='completed'",
        "item=session.query(RunModel).all()[0]; item.status='completed'",
        "item=session.execute(select(RunModel)).all()[0][0]; item.status='completed'",
        "items=session.scalars(select(RunModel)).all(); items[-1].status='completed'",
        "session.merge(RunModel(id='r', status='completed'))",
        "obj=session.scalars(select(RunModel)).unique().one(); obj.status='completed'",
        "for obj in session.scalars(select(RunModel)).fetchmany(1):\n"
        "        obj.status='completed'",
        "obj=session.execute(statement=select(RunModel)).scalar_one(); obj.status='completed'",
        "session.merge(instance=RunModel(id='r', status='completed'))",
        "pending=RunModel(id='r', status='completed'); session.merge(pending)",
        "pending=RunModel(id='r', status='completed'); alias=pending; session.merge(alias)",
        "changes={'status':'completed'}; session.merge(RunModel(id='r', **changes))",
        "item=session.execute(select(RunModel)).scalars().one(); item.status='completed'",
        "item=session.execute(select(RunModel)).scalar(); item.status='completed'",
        "item=session.query(RunModel).get('r'); item.status='completed'",
        "item=session.get_one(RunModel,'r'); item.status='completed'",
        "item=next(session.scalars(select(RunModel))); item.status='completed'",
        "session.execute(insert(RunModel).values(id='r', repo_name='demo', "
        "status='completed', created_at=datetime(2026,1,1), "
        "updated_at=datetime(2026,1,1)).on_conflict_do_update("
        "index_elements=['id'], set_={'status':'completed'}))",
        "session.execute(text(\"INSERT INTO runs SELECT * FROM runs WHERE id='r' "
        "ON CONFLICT(id) DO UPDATE SET status='completed'\"))",
        "items=list(session.scalars(select(RunModel))); items[0].status='completed'",
        "for item in session.query(RunModel).yield_per(10):\n        item.status='completed'",
        "item=session.execute(select(RunModel)).mappings().one()['RunModel']; "
        "item.status='completed'",
        "alias=aliased(RunModel); item=session.scalar(select(alias)); item.status='completed'",
        "item=session.scalar(select(RunModel).execution_options(populate_existing=True)); "
        "item.status='completed'",
        "item=session.execute(select(RunModel)).one().RunModel; item.status='completed'",
        "item=session.execute(select(RunModel)).fetchone()[0]; item.status='completed'",
        "mapping=session.execute(select(RunModel)).mappings().one(); "
        "item=mapping['RunModel']; item.status='completed'",
        "for mapping in session.execute(select(RunModel)).mappings():\n"
        "        mapping['RunModel'].status='completed'",
        "for index,item in enumerate(session.scalars(select(RunModel))):\n"
        "        item.status='completed'",
        "row=session.execute(select(RunModel)).fetchone(); row[0].status='completed'",
        "for row in session.execute(select(RunModel)):\n        row.RunModel.status='completed'",
        "mapping=session.execute(select(RunModel)).mappings().all()[0]; "
        "mapping['RunModel'].status='completed'",
        "for index,mapping in enumerate(session.execute(select(RunModel)).mappings()):\n"
        "        mapping['RunModel'].status='completed'",
        "items=[item for item in session.scalars(select(RunModel))]\n    "
        "for item in items:\n        item.status='completed'",
        "[setattr(item,'status','completed') for item in session.scalars(select(RunModel))]",
        "for batch in session.scalars(select(RunModel)).partitions(10):\n"
        "        for item in batch:\n            item.status='completed'",
        "for index,item in enumerate(session.scalars(select(RunModel)),1):\n"
        "        item.status='completed'",
        "item=session.execute(select(literal(1),RunModel)).one()[1]; item.status='completed'",
        "value,item=session.execute(select(literal(1),RunModel)).one(); item.status='completed'",
        "stmt=select(literal(1),RunModel); "
        "item=session.execute(stmt).one()[1]; item.status='completed'",
        "batches=session.scalars(select(RunModel)).partitions(10)\n    "
        "for batch in batches:\n        for item in batch:\n"
        "            item.status='completed'",
        "items=list(item for item in session.scalars(select(RunModel)))\n    "
        "for item in items:\n        item.status='completed'",
        "for value,item in session.execute(select(literal(1),RunModel)):\n"
        "        item.status='completed'",
    ),
)
def test_orm_row_write_forms_are_rejected_and_execute_on_sqlite(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from datetime import datetime\n"
        "from sqlalchemy import literal, select, text\n"
        "from sqlalchemy.dialects.sqlite import insert\n"
        "from sqlalchemy.orm import aliased\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}

    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"


@pytest.mark.parametrize(
    ("body", "model", "field", "expected"),
    (
        ("session.get(StepModel,'s').run.status='completed'", RunModel, "status", "completed"),
        ("session.get(RunModel,'r').steps[0].completed=True", StepModel, "completed", True),
        (
            "session.get(RunModel,'r').steps[0].tasks[0].status='done'",
            TaskModel,
            "status",
            "done",
        ),
        (
            "record=session.get(TaskModel,'t'); record.step.run.status='completed'",
            RunModel,
            "status",
            "completed",
        ),
        (
            "record=session.get(RunModel,'r')\n    for entry in record.steps:\n"
            "        entry.skipped=True",
            StepModel,
            "skipped",
            True,
        ),
    ),
)
def test_relationship_lifecycle_writes_are_rejected_and_execute_on_sqlite(
    tmp_path: Path,
    body: str,
    model: type[RunModel] | type[StepModel] | type[TaskModel],
    field: str,
    expected: object,
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel, StepModel, TaskModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )
    engine = create_engine("sqlite:///:memory:")
    for table in (RunModel.__table__, StepModel.__table__, TaskModel.__table__):
        table.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r",
                repo_name="demo",
                status="cancelled",
                created_at=moment,
                updated_at=moment,
                steps=[
                    StepModel(
                        id="s",
                        config_id="s",
                        order_index=0,
                        tasks=[TaskModel(id="t", config_id="t", order_index=0, status="pending")],
                    )
                ],
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(model, {RunModel: "r", StepModel: "s", TaskModel: "t"}[model])
        assert row is not None
        assert getattr(row, field) == expected
    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "session.get(StepModel,'s').run.repo_name='renamed'",
        "session.get(RunModel,'r').steps[0].title='renamed'",
        "session.get(RunModel,'r').steps[0].tasks[0].title='renamed'",
        "record=session.get(TaskModel,'t'); record.step.title='renamed'",
        "record=session.get(RunModel,'r')\n    for entry in record.steps:\n"
        "        entry.title='renamed'",
        "other=session.get(OtherModel,'x'); other.steps[0].completed=True",
    ),
)
def test_relationship_non_lifecycle_and_unscoped_controls(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel, StepModel, TaskModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "row=session.execute(select(RunModel.id,RunModel)).scalars(1).one(); "
        "row.status='completed'",
        "row=session.scalars(select(RunModel).from_statement("
        "text('SELECT * FROM runs'))).one(); row.status='completed'",
        "row=session.execute(select(RunModel.id,RunModel)).columns(RunModel).scalar_one(); "
        "row.status='completed'",
        "rows=session.scalars(select(RunModel)).all(); row=rows.pop(); row.status='completed'",
        "row=session.execute(select(RunModel.id,RunModel)).scalars(index=1).one(); "
        "row.status='completed'",
        "row=session.execute(select(RunModel.id,RunModel)).columns(1).scalar_one(); "
        "row.status='completed'",
        "rows=session.scalars(select(RunModel)).all(); row=rows.pop(0); row.status='completed'",
    ),
)
def test_result_adapter_lifecycle_writes_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select, text\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )
    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"
    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "row=session.execute(select(RunModel.id,RunModel)).scalars(0).one(); "
        "row.status='completed'",
        "row=session.execute(select(RunModel.id,RunModel)).columns(0).scalar_one(); "
        "row.status='completed'",
        "row=session.execute(select(RunModel.id,RunModel)).columns(RunModel.id).scalar_one(); "
        "row.status='completed'",
        "row=session.scalars(select(OtherModel).from_statement(text('SELECT * FROM other'))).one(); "
        "row.status='completed'",
        "rows=session.scalars(select(RunModel)).all(); row=rows.pop(); row.repo_name='renamed'",
    ),
)
def test_result_adapter_unscoped_and_non_lifecycle_controls(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select, text\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "target=RunModel.__table__.alias('target'); session.execute("
        "update(target).where(target.c.id=='r').values(status='completed'))",
        "target=aliased(element=RunModel); session.execute("
        "update(target).where(target.id=='r').values(status='completed'))",
        "session.execute(update(RunModel.__table__.alias('target')).values(status='completed'))",
        "session.execute(update(aliased(RunModel)).values(status='completed'))",
    ),
)
def test_aliased_sql_updates_are_rejected_and_execute_on_sqlite(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "from sqlalchemy.orm import aliased\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )
    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"
    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "target=OtherModel.__table__.alias('target'); "
        "session.execute(update(target).values(status='completed'))",
        "target=aliased(element=OtherModel); "
        "session.execute(update(target).values(status='completed'))",
        "target=RunModel.__table__.alias('target'); "
        "session.execute(update(target).values(repo_name='renamed'))",
        "target=aliased(element=RunModel); "
        "session.execute(update(target).values(repo_name='renamed'))",
    ),
)
def test_aliased_sql_update_unscoped_and_non_lifecycle_controls(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update\n"
        "from sqlalchemy.orm import aliased\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "session.execute(update(table=RunModel).where(RunModel.id=='r').values("
        "status='completed'))",
        "session.execute(insert(table=RunModel).values(id='r',repo_name='demo',"
        "status='completed',created_at=datetime(2026,1,1),updated_at=datetime(2026,1,1))"
        ".on_conflict_do_update(index_elements=['id'],set_={'status':'completed'}))",
        "rows=session.scalars(select(RunModel)).all()\n    "
        "for obj in reversed(rows):\n        obj.status='completed'",
        "for obj in filter(None,session.scalars(select(RunModel))):\n"
        "        obj.status='completed'",
        "order=reversed(session.scalars(select(RunModel)).all())\n    "
        "for obj in order:\n        obj.status='completed'",
        "for obj in sorted(session.scalars(select(RunModel)),key=lambda row: row.id):\n"
        "        obj.status='completed'",
        "for obj in iter(session.scalars(select(RunModel))):\n        obj.status='completed'",
    ),
)
def test_keyword_write_targets_and_iterator_adapters_are_rejected_on_sqlite(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from datetime import datetime\n"
        "from sqlalchemy import select, update\n"
        "from sqlalchemy.dialects.sqlite import insert\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )
    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"
    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "session.execute(update(table=OtherModel).values(status='completed'))",
        "session.execute(insert(table=OtherModel).values(status='completed'))",
        "session.execute(update(table=RunModel).values(repo_name='renamed'))",
        "rows=session.scalars(select(OtherModel)).all()\n    "
        "for obj in reversed(rows):\n        obj.status='completed'",
        "for obj in filter(None,session.scalars(select(OtherModel))):\n"
        "        obj.status='completed'",
        "for obj in reversed(session.scalars(select(RunModel)).all()):\n"
        "        obj.repo_name='renamed'",
    ),
)
def test_keyword_write_target_and_iterator_negative_controls(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select, update\n"
        "from sqlalchemy.dialects.sqlite import insert\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "entry=session.execute(select(RunModel)).tuples().one()[0]; entry.status='completed'",
        "entry=session.execute(select(RunModel)).t.one()[0]; entry.status='completed'",
        "entry=session.query(RunModel).with_entities(RunModel).one(); entry.status='completed'",
        "entry=session.scalar(select(RunModel.id).with_only_columns(RunModel)); "
        "entry.status='completed'",
        "entry=session.scalar(select(RunModel).slice(0,1)); entry.status='completed'",
        "entries=session.scalars(select(RunModel)).all()\n    "
        "for entry in entries[:1]:\n        entry.status='completed'",
        "result=session.execute(select(RunModel)); entry=result.t.one()[0]; "
        "entry.status='completed'",
        "statement=select(RunModel.id).with_only_columns(RunModel); "
        "entry=session.scalar(statement); entry.status='completed'",
        "entries=session.scalars(select(RunModel)).all(); window=entries[:1]\n    "
        "for entry in window:\n        entry.status='completed'",
        "entry=session.query(RunModel).with_entities(RunModel.id,RunModel).one()[1]; "
        "entry.status='completed'",
    ),
)
def test_result_and_select_adapters_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )
    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"
    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "entry=session.execute(select(RunModel.id)).tuples().one()[0]; entry.status='completed'",
        "entry=session.execute(select(RunModel.id)).t.one()[0]; entry.status='completed'",
        "entry=session.query(RunModel).with_entities(RunModel.id).one(); entry.status='completed'",
        "entry=session.scalar(select(RunModel).with_only_columns(RunModel.id)); "
        "entry.status='completed'",
        "entry=session.scalar(select(OtherModel).slice(0,1)); entry.status='completed'",
        "entries=session.scalars(select(OtherModel)).all()\n    "
        "for entry in entries[:1]:\n        entry.status='completed'",
        "entries=session.scalars(select(RunModel)).all()\n    "
        "for entry in entries[:1]:\n        entry.repo_name='renamed'",
    ),
)
def test_result_and_select_adapter_non_lifecycle_and_unscoped_controls(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "entry=session.scalar(select(RunModel).add_columns(RunModel.id)); entry.status='completed'",
        "entry=session.query(RunModel.id).add_entity(RunModel).one()[1]; entry.status='completed'",
        "entry=session.scalar(select(RunModel).select_from(RunModel)); entry.status='completed'",
        "entry=session.scalar(select(RunModel).with_for_update()); entry.status='completed'",
        "entry=session.query(RunModel).populate_existing().one(); entry.status='completed'",
        "entry=session.query(RunModel).union(session.query(RunModel)).one(); "
        "entry.status='completed'",
        "entries=session.scalars(select(RunModel)).all(); entries=entries.copy(); "
        "entry=entries[0]; entry.status='completed'",
        "entry=session.execute(select(RunModel.id).add_columns(RunModel)).one()[1]; "
        "entry.status='completed'",
        "entry=session.query(RunModel).union_all(session.query(RunModel)).one(); "
        "entry.status='completed'",
        "entries=session.scalars(select(RunModel)).all(); "
        "entry=entries.copy()[0]; entry.status='completed'",
    ),
)
def test_query_transform_and_copy_writes_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )
    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"
    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "entry=session.scalar(select(RunModel.id).add_columns(RunModel.id)); "
        "entry.status='completed'",
        "entry=session.query(RunModel.id).add_entity(OtherModel).one()[1]; "
        "entry.status='completed'",
        "entry=session.scalar(select(RunModel.id).select_from(RunModel)); entry.status='completed'",
        "entry=session.scalar(select(RunModel.id).with_for_update()); entry.status='completed'",
        "entry=session.query(RunModel.id).populate_existing().one(); entry.status='completed'",
        "entry=session.query(RunModel.id).union(session.query(RunModel.id)).one(); "
        "entry.status='completed'",
        "entries=session.scalars(select(OtherModel)).all(); "
        "entry=entries.copy()[0]; entry.status='completed'",
        "entries=session.scalars(select(RunModel)).all(); entries=entries.copy(); "
        "entry=entries[0]; entry.repo_name='renamed'",
    ),
)
def test_query_transform_and_copy_non_lifecycle_and_unscoped_controls(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "entry=session.scalar(select(RunModel).prefix_with('/* read */')); "
        "entry.status='completed'",
        "entry=session.query(RunModel).enable_assertions(False).one(); entry.status='completed'",
        "entries={entry.id:entry for entry in session.scalars(select(RunModel))}; "
        "entries['r'].status='completed'",
        "for entry,label in zip(session.scalars(select(RunModel)),['label']):\n"
        "        entry.status='completed'",
        "entries=session.scalars(select(RunModel)).all()\n    "
        "for entry in session.identity_map.values():\n        entry.status='completed'",
        "entries={entry.id:entry for entry in session.scalars(select(RunModel))}; "
        "alias=entries; alias['r'].status='completed'",
        "for label,entry in zip(['label'],session.scalars(select(RunModel))):\n"
        "        entry.status='completed'",
        "for pair in zip(session.scalars(select(RunModel)),['label']):\n"
        "        pair[0].status='completed'",
        "entries=session.scalars(select(RunModel)).all(); "
        "values=session.identity_map.values()\n    "
        "for entry in values:\n        entry.status='completed'",
    ),
)
def test_query_mapping_and_iterator_writes_are_rejected_and_execute_on_sqlite(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def bypass(session):\n"
        f"    {body}\n"
    )
    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    bypass = cast(Callable[[Session], None], namespace["bypass"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        bypass(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "completed"
    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))
    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


@pytest.mark.parametrize(
    "body",
    (
        "entry=session.scalar(select(RunModel.id).prefix_with('/* read */')); "
        "entry.status='completed'",
        "entry=session.query(RunModel.id).enable_assertions(False).one(); entry.status='completed'",
        "entries={value:value for value in ['x']}; entries['x'].status='completed'",
        "entries={entry.id:entry for entry in session.scalars(select(OtherModel))}; "
        "entries['r'].status='completed'",
        "for label,entry in zip(['label'],session.scalars(select(RunModel))):\n"
        "        label.status='completed'",
        "for entry in session.identity_map.values():\n        entry.repo_name='renamed'",
    ),
)
def test_query_mapping_and_iterator_non_lifecycle_and_unscoped_controls(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    "body",
    (
        "row=session.get(RunModel,'r'); setattr(row,'repo_name','renamed')",
        "row=session.get(RunModel,'r'); changes={'repo_name':'renamed'}\n"
        "    for key,value in changes.items():\n        setattr(row,key,value)",
        "session.get(RunModel,'r').repo_name='renamed'",
        "session.scalar(select(RunModel)).repo_name='renamed'",
        "session.query(RunModel).first().repo_name='renamed'",
        "row,=session.execute(select(RunModel)).one(); row.repo_name='renamed'",
        "for row, in session.execute(select(RunModel)):\n        row.repo_name='renamed'",
        "for item in session.scalars(select(RunModel)).all():\n        item.repo_name='renamed'",
        "item=session.scalars(select(RunModel)).all()[0]; item.repo_name='renamed'",
        "item=session.execute(select(RunModel)).one()[0]; item.repo_name='renamed'",
        "item=session.get(entity=RunModel, ident='r'); item.repo_name='renamed'",
        "item=session.scalar(statement=select(RunModel)); item.repo_name='renamed'",
        "for item in session.query(RunModel).all():\n        item.repo_name='renamed'",
        "items=session.scalars(select(RunModel)).all()\n    "
        "for item in items:\n        item.repo_name='renamed'",
        "item=session.query(RunModel).all()[0]; item.repo_name='renamed'",
        "item=session.execute(select(RunModel)).all()[0][0]; item.repo_name='renamed'",
        "items=session.scalars(select(RunModel)).all(); items[-1].repo_name='renamed'",
        "session.merge(RunModel(id='r', repo_name='renamed'))",
        "obj=session.scalars(select(RunModel)).unique().one(); obj.repo_name='renamed'",
        "for obj in session.scalars(select(RunModel)).fetchmany(1):\n"
        "        obj.repo_name='renamed'",
        "obj=session.execute(statement=select(RunModel)).scalar_one(); obj.repo_name='renamed'",
        "session.merge(instance=RunModel(id='r', repo_name='renamed'))",
        "pending=RunModel(id='r', repo_name='renamed'); session.merge(pending)",
        "pending=RunModel(id='r', repo_name='renamed'); alias=pending; session.merge(alias)",
        "changes={'repo_name':'renamed'}; session.merge(RunModel(id='r', **changes))",
        "item=session.execute(select(RunModel)).scalars().one(); item.repo_name='renamed'",
        "item=session.execute(select(RunModel)).scalar(); item.repo_name='renamed'",
        "item=session.query(RunModel).get('r'); item.repo_name='renamed'",
        "item=session.get_one(RunModel,'r'); item.repo_name='renamed'",
        "item=next(session.scalars(select(RunModel))); item.repo_name='renamed'",
        "items=list(session.scalars(select(RunModel))); items[0].repo_name='renamed'",
        "for item in session.query(RunModel).yield_per(10):\n        item.repo_name='renamed'",
        "item=session.execute(select(RunModel)).mappings().one()['RunModel']; "
        "item.repo_name='renamed'",
        "alias=aliased(RunModel); item=session.scalar(select(alias)); item.repo_name='renamed'",
        "item=session.scalar(select(RunModel).execution_options(populate_existing=True)); "
        "item.repo_name='renamed'",
        "item=session.execute(select(RunModel)).one().RunModel; item.repo_name='renamed'",
        "item=session.execute(select(RunModel)).fetchone()[0]; item.repo_name='renamed'",
        "mapping=session.execute(select(RunModel)).mappings().one(); "
        "item=mapping['RunModel']; item.repo_name='renamed'",
        "for mapping in session.execute(select(RunModel)).mappings():\n"
        "        mapping['RunModel'].repo_name='renamed'",
        "for index,item in enumerate(session.scalars(select(RunModel))):\n"
        "        item.repo_name='renamed'",
        "row=session.execute(select(RunModel)).fetchone(); row[0].repo_name='renamed'",
        "for row in session.execute(select(RunModel)):\n        row.RunModel.repo_name='renamed'",
        "mapping=session.execute(select(RunModel)).mappings().all()[0]; "
        "mapping['RunModel'].repo_name='renamed'",
        "for index,mapping in enumerate(session.execute(select(RunModel)).mappings()):\n"
        "        mapping['RunModel'].repo_name='renamed'",
        "items=[item for item in session.scalars(select(RunModel))]\n    "
        "for item in items:\n        item.repo_name='renamed'",
        "[setattr(item,'repo_name','renamed') for item in session.scalars(select(RunModel))]",
        "for batch in session.scalars(select(RunModel)).partitions(10):\n"
        "        for item in batch:\n            item.repo_name='renamed'",
        "for index,item in enumerate(session.scalars(select(RunModel)),1):\n"
        "        item.repo_name='renamed'",
        "item=session.execute(select(literal(1),RunModel)).one()[1]; item.repo_name='renamed'",
        "value,item=session.execute(select(literal(1),RunModel)).one(); item.repo_name='renamed'",
        "stmt=select(literal(1),RunModel); "
        "item=session.execute(stmt).one()[1]; item.repo_name='renamed'",
        "batches=session.scalars(select(RunModel)).partitions(10)\n    "
        "for batch in batches:\n        for item in batch:\n"
        "            item.repo_name='renamed'",
        "items=list(item for item in session.scalars(select(RunModel)))\n    "
        "for item in items:\n        item.repo_name='renamed'",
        "for value,item in session.execute(select(literal(1),RunModel)):\n"
        "        item.repo_name='renamed'",
        "first=session.execute(select(OtherModel,RunModel)).one()[0]; first.status='completed'",
        "session.execute(insert(OtherModel).values(status='completed'))",
        "session.get(OtherModel,'r').status='completed'",
        "row=session.get(OtherModel,'r'); setattr(row,'status','completed')",
    ),
)
def test_orm_row_non_lifecycle_and_other_model_controls(tmp_path: Path, body: str) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from datetime import datetime\n"
        "from sqlalchemy import literal, select, text\n"
        "from sqlalchemy.dialects.sqlite import insert\n"
        "from sqlalchemy.orm import aliased\n"
        "from orchestrator.db import RunModel\n"
        "def unrelated(session):\n"
        f"    {body}\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_merge_non_lifecycle_field_keeps_run_status_on_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel\n"
        "def update_name(session):\n"
        "    session.merge(RunModel(id='r', repo_name='renamed'))\n"
    )
    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))

    engine = create_engine("sqlite:///:memory:")
    RunModel.__table__.create(engine)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    namespace: dict[str, object] = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    update_name = cast(Callable[[Session], None], namespace["update_name"])
    with Session(engine) as session:
        session.add(
            RunModel(
                id="r", repo_name="demo", status="cancelled", created_at=moment, updated_at=moment
            )
        )
        session.commit()
        update_name(session)
        session.commit()
        session.expire_all()
        row = session.get(RunModel, "r")
        assert row is not None
        assert row.status == "cancelled"
        assert row.repo_name == "renamed"


def test_nested_arguments_shadow_collection_and_constructor_provenance(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def outer(session):\n"
        "    items = session.scalars(select(RunModel)).all()\n"
        "    pending = RunModel(id='r', status='completed')\n"
        "    def inner(items, pending):\n"
        "        for value in items:\n"
        "            value.status = 'completed'\n"
        "        session.merge(pending)\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_nested_argument_shadows_query_result_provenance(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def outer(session):\n"
        "    result = session.execute(select(RunModel))\n"
        "    def inner(result):\n"
        "        item = result.scalars().one()\n"
        "        item.status = 'completed'\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_nested_argument_shadows_materialized_mapping_provenance(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "from orchestrator.db import RunModel\n"
        "def outer(session):\n"
        "    mapping = session.execute(select(RunModel)).mappings().one()\n"
        "    def inner(mapping):\n"
        "        item = mapping['RunModel']\n"
        "        item.status = 'completed'\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_comprehension_target_shadows_outer_model_row(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel\n"
        "def unrelated(session, others):\n"
        "    item = session.get(RunModel, 'r')\n"
        "    [setattr(item, 'status', 'completed') for item in others]\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_cyclic_mapping_aliases_do_not_recurse_forever(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "def unrelated():\n"
        "    first = {}\n"
        "    second = {**first}\n"
        "    first = {**second}\n"
        "    for key, value in first.items():\n"
        "        pass\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_unknown_setattr_key_on_scoped_row_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/probe.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel\n"
        "def bypass(session, key):\n"
        "    row = session.get(RunModel, 'r')\n"
        "    setattr(row, key, 'completed')\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "unauthorized-lifecycle-write" in {violation.code for violation in violations}


def test_projector_setattr_remains_owned(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/db/projections/run_state.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.db import RunModel\n"
        "def apply_event(row: RunModel):\n"
        "    setattr(row, 'status', 'completed')\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_query_result_scalar_row_write_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "async def bypass(session):\n"
        "    result = await session.execute(select(RunModel))\n"
        "    row = result.scalar_one()\n"
        "    row.status = 'completed'\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 5) in {
        (violation.code, violation.line) for violation in violations
    }


def test_event_class_alias_factory_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from orchestrator.workflow import RunStatusChanged\n"
        "def bypass():\n"
        "    Event = RunStatusChanged\n"
        "    return Event.model_construct(new_status='completed')\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-transition-producer", 4) in {
        (violation.code, violation.line) for violation in violations
    }


@pytest.mark.parametrize(
    ("model", "field", "assigned"),
    (
        ("RunModel", "status", "'completed'"),
        ("TaskModel", "status", "'completed'"),
        ("StepModel", "completed", "True"),
    ),
)
@pytest.mark.parametrize(
    ("import_source", "select_reference", "row_expression"),
    (
        ("from sqlalchemy import select as choose", "choose", "result.scalar_one()"),
        ("import sqlalchemy as sa", "sa.select", "result.scalar_one_or_none()"),
        ("from sqlalchemy.sql import select as choose", "choose", "result.scalars().first()"),
    ),
)
def test_query_result_import_and_scalar_forms_are_rejected(
    tmp_path: Path,
    model: str,
    field: str,
    assigned: str,
    import_source: str,
    select_reference: str,
    row_expression: str,
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"{import_source}\n"
        "async def bypass(session):\n"
        f"    result = await session.execute({select_reference}({model}))\n"
        f"    row = {row_expression}\n"
        f"    row.{field} = {assigned}\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-lifecycle-write", 5) in {
        (violation.code, violation.line) for violation in violations
    }


@pytest.mark.parametrize("method", ("model_validate", "model_construct"))
@pytest.mark.parametrize(
    ("import_source", "class_reference"),
    (
        ("from orchestrator.workflow import RunStatusChanged", "RunStatusChanged"),
        ("from orchestrator.workflow import events", "events.RunStatusChanged"),
    ),
)
def test_event_class_alias_chain_is_rejected(
    tmp_path: Path, method: str, import_source: str, class_reference: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    argument = (
        "{'new_status': 'completed'}" if method == "model_validate" else "new_status='completed'"
    )
    path.write_text(
        f"{import_source}\n"
        "def bypass():\n"
        f"    Event = {class_reference}\n"
        "    AliasedEvent = Event\n"
        f"    return AliasedEvent.{method}({argument})\n"
    )

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert ("unauthorized-transition-producer", 5) in {
        (violation.code, violation.line) for violation in violations
    }


def test_unrelated_query_result_and_reassigned_event_alias_are_not_flagged(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from unrelated import select as choose\n"
        "from orchestrator.workflow import RunStatusChanged\n"
        "async def unrelated(session):\n"
        "    result = await session.execute(choose(RunModel))\n"
        "    row = result.scalar_one()\n"
        "    row.status = 'completed'\n"
        "    Event = RunStatusChanged\n"
        "    Event = OtherEvent\n"
        "    return Event.model_construct()\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


def test_query_result_reassignment_clears_model_provenance(tmp_path: Path) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import select\n"
        "async def unrelated(session):\n"
        "    result = await session.execute(select(RunModel))\n"
        "    result = OtherResult()\n"
        "    row = result.scalar_one()\n"
        "    row.status = 'completed'\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


@pytest.mark.parametrize(
    ("model", "field", "expected"),
    (
        ("RunModel", "status", "expected"),
        ("TaskModel", "status", "expected"),
        ("StepModel", "completed", "expected"),
    ),
)
def test_aliased_sql_same_value_reservation_is_not_flagged(
    tmp_path: Path, model: str, field: str, expected: str
) -> None:
    path = tmp_path / "src/orchestrator/api/routers/backdoor.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from sqlalchemy import update as change\n"
        "def reserve(expected):\n"
        f"    change({model}).where({model}.{field} == {expected})"
        f".values({field}={expected})\n"
    )

    assert not check_transition_ownership_boundaries(tmp_path, paths=(path,))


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


@pytest.mark.parametrize(
    "source",
    [
        "def _apply_task_decision_to_legacy_object(task):\n    return task\n",
        "from orchestrator.workflow import transition_to_building\n",
        "from orchestrator.workflow import transition_to_building as start_task\n",
        "import orchestrator.workflow as workflow\ndef bypass(task, now):\n"
        "    return workflow.transition_to_building(task, now)\n",
        "from orchestrator import workflow\nstart_task = workflow.transition_to_building\n",
        "__all__ = ['transition_to_building']\n",
    ],
)
def test_removed_transition_adapter_cannot_be_reintroduced(tmp_path: Path, source: str) -> None:
    path = tmp_path / "src/orchestrator/workflow/engine/transitions.py"
    path.parent.mkdir(parents=True)
    path.write_text(source)

    violations = check_transition_ownership_boundaries(tmp_path, paths=(path,))

    assert "retired-transition-adapter" in {violation.code for violation in violations}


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
