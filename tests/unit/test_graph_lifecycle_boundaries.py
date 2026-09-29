"""Regression checks for the graph/legacy lifecycle source boundary."""

from pathlib import Path

import yaml

from scripts.check_graph_lifecycle_boundaries import check_graph_lifecycle_boundaries


ROOT = Path(__file__).resolve().parents[2]


def _source(tmp_path: Path, relative: str, content: str) -> Path:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_graph_driver_cannot_call_legacy_lifecycle_or_read_workflow_row_status(
    tmp_path: Path,
) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/workflow/graph_driver.py",
        """from orchestrator.config.enums import RunStatus

async def drive(service, run):
    if run.status == RunStatus.ACTIVE:
        await service.apply_complete_run(run.id)
    if run.pause_reason == 'server_shutdown':
        await service.apply_resume_run(run.id)
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert {item.code for item in violations} == {
        "graph-legacy-mutation",
        "graph-workflow-status",
        "graph-workflow-pause-reason",
    }


def test_graph_module_cannot_filter_by_legacy_run_model_status(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/graph_runtime/admission.py",
        """def candidates():
    return select(RunModel.id).where(RunModel.status == 'active')
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert [item.code for item in violations] == ["graph-workflow-status"]


def test_startup_retention_requires_graph_lifecycle_selection(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/api/app.py",
        """async def cleanup_startup_worktrees_once(app):
    all_runs = await list_runs()
    return {run.id: run.completed_at for run in all_runs if run.status == 'failed'}
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert [item.code for item in violations] == ["graph-retention-needs-lifecycle"]


def test_startup_retention_rejects_compatibility_row_terminal_fallback(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/api/app.py",
        """async def cleanup_startup_worktrees_once(app):
    view = await read_graph_lifecycle_view(app.session, 'run-1')
    if view.status == 'completed' or row.status == 'completed':
        await delete_worktree()
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert [item.code for item in violations] == ["graph-retention-needs-lifecycle"]


def test_graph_resume_must_apply_runner_before_arming(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/workflow/signals/consumer.py",
        """async def _handle_resume(self, current_run, service, run_id):
    if current_run.execution_mode == 'graph':
        await self.arm_graph_run(run_id)
        await service.apply_graph_runner_selection(run_id)
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert [item.code for item in violations] == ["graph-resume-runner-before-dispatch"]


def test_graph_recovery_cannot_use_legacy_status_or_reopen_marker(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/workflow/graph_recovery.py",
        """from orchestrator.config.enums import RunStatus
from orchestrator.workflow.graph_driver import GRAPH_OPERATOR_REOPEN_PAUSE_REASON

def select(run):
    return run.status == RunStatus.PAUSED or run.pause_reason == GRAPH_OPERATOR_REOPEN_PAUSE_REASON
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert {item.code for item in violations} == {
        "graph-workflow-status",
        "graph-workflow-pause-reason",
        "graph-reopen-marker",
    }


def test_signal_consumer_allows_legacy_mutation_only_after_mode_selection(
    tmp_path: Path,
) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/workflow/signals/consumer.py",
        """async def handle(run, service):
    if run.execution_mode == 'graph':
        await service.apply_pause_run(run.id)
    if run.execution_mode != 'graph':
        await service.apply_cancel_run(run.id)
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert [item.code for item in violations] == ["graph-legacy-mutation"]


def test_legacy_service_cannot_restore_graph_reopen_marker(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/workflow/service.py",
        "GRAPH_OPERATOR_REOPEN_PAUSE_REASON = 'graph_operator_reopen'\n",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert [item.code for item in violations] == ["graph-reopen-marker"]


def test_shared_service_and_api_graph_branches_cannot_restore_legacy_control(
    tmp_path: Path,
) -> None:
    service = _source(
        tmp_path,
        "src/orchestrator/workflow/service.py",
        """async def request(run, service):
    if run.execution_mode == 'graph':
        if run.status == 'paused':
            await service.apply_resume_run(run.id)
""",
    )
    route = _source(
        tmp_path,
        "src/orchestrator/api/routers/runs.py",
        """async def resume(run, service):
    if run.execution_mode == 'graph':
        await service.apply_start_run(run.id)
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(service, route))

    assert [(item.path, item.code) for item in violations] == [
        ("src/orchestrator/api/routers/runs.py", "graph-legacy-mutation"),
        ("src/orchestrator/workflow/service.py", "graph-workflow-status"),
        ("src/orchestrator/workflow/service.py", "graph-legacy-mutation"),
    ]


def test_shared_service_graph_predicate_branch_cannot_restore_legacy_control(
    tmp_path: Path,
) -> None:
    service = _source(
        tmp_path,
        "src/orchestrator/workflow/service.py",
        """async def request(run, service):
    if _is_graph_run(run):
        if run.status == 'active':
            await service.apply_pause_run(run.id)
""",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(service,))

    assert [item.code for item in violations] == [
        "graph-workflow-status",
        "graph-legacy-mutation",
    ]


def test_new_graph_workflow_module_cannot_import_legacy_status(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "src/orchestrator/workflow/graph_new_adapter.py",
        "from orchestrator.config import RunStatus\n",
    )

    violations = check_graph_lifecycle_boundaries(tmp_path, paths=(source,))

    assert [item.code for item in violations] == ["graph-workflow-status"]


def test_repository_graph_lifecycle_boundary_is_clean() -> None:
    assert not check_graph_lifecycle_boundaries(ROOT)


def test_graph_lifecycle_boundary_hook_runs_on_whole_repository() -> None:
    repositories = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())["repos"]
    local_repository = next(item for item in repositories if item["repo"] == "local")
    hooks = [
        hook for hook in local_repository["hooks"] if hook["id"] == "graph-lifecycle-boundaries"
    ]
    assert hooks == [
        {
            "id": "graph-lifecycle-boundaries",
            "name": "graph-lifecycle-boundaries",
            "entry": "uv run python scripts/check_graph_lifecycle_boundaries.py",
            "language": "system",
            "pass_filenames": False,
        }
    ]
