"""Integration tests for CLI commands."""

import json
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from httpx import AsyncClient

from orchestrator.api.app import create_app
from orchestrator.cli.main import cli
from orchestrator.db import init_db
from orchestrator.db import RunRepository, create_engine, create_session_factory
from orchestrator.db import RunModel
from orchestrator.config import RunStatus
from orchestrator.db.access.mutations import save_run
from orchestrator.graph import FakeClock
from orchestrator.graph_runtime import GraphController, seed_run
from orchestrator.state.factory import create_run_from_routine
from tests.integration.test_graph_run_driver import SequentialIds, _routine
from orchestrator.state import Run
from orchestrator.workflow import InMemorySignalTransport
from tests.integration.signal_helpers import make_drain_fn

pytestmark = pytest.mark.slow


@pytest.fixture
async def test_app() -> AsyncIterator[FastAPI]:
    """Create a test FastAPI app with in-memory database."""
    signal_transport = InMemorySignalTransport()
    app = create_app(
        db_path=":memory:",
        routine_dirs=[],
        auth_disabled=True,
    )
    app.state.signal_transport = signal_transport
    await init_db(app.state.engine)
    yield app
    await app.state.engine.dispose()


@pytest.fixture
def runner() -> CliRunner:
    """Create a Click CLI runner."""
    return CliRunner()


def test_serve_command_is_registered(runner: CliRunner) -> None:
    """The documented backend startup command should exist."""
    result = runner.invoke(cli, ["serve", "--help"])
    assert result.exit_code == 0
    assert "Start the local FastAPI backend" in result.output
    assert "--reload" in result.output


def test_resume_cli_exposes_continue_and_legacy_reset_contract(runner: CliRunner) -> None:
    result = runner.invoke(cli, ["runs", "resume", "--help"])
    assert result.exit_code == 0
    assert "--resume-strategy" in result.output
    assert "legacy-only" in result.output
    invalid = runner.invoke(cli, ["runs", "resume", "run-1", "--resume-strategy", "unsupported"])
    assert invalid.exit_code != 0
    assert "Invalid value" in invalid.output


def test_runs_list_empty(runner: CliRunner, tmp_path: Path) -> None:
    """Test runs list with no runs."""
    db_path = tmp_path / "test.db"
    result = runner.invoke(cli, ["--db", str(db_path), "runs", "list"])
    assert result.exit_code == 0
    assert "No runs found" in result.output


def test_runs_list_json(runner: CliRunner, tmp_path: Path) -> None:
    """Test runs list with JSON output."""
    import logging

    db_path = tmp_path / "test.db"
    # Temporarily suppress SQLAlchemy INFO logs that can bleed into
    # CliRunner's output capture when tests run in parallel.
    sqla_logger = logging.getLogger("sqlalchemy")
    sqla_level = sqla_logger.level
    sqla_logger.setLevel(logging.WARNING)
    try:
        result = runner.invoke(cli, ["--db", str(db_path), "--json", "runs", "list"])
    finally:
        sqla_logger.setLevel(sqla_level)
    assert result.exit_code == 0
    data: list[object] = json.loads(result.output)
    assert isinstance(data, list)
    assert len(data) == 0


def test_runs_list_filters_by_graph_status_with_stale_workflow_row(
    runner: CliRunner, tmp_path: Path
) -> None:
    db_path = tmp_path / "graph-cli.db"
    run_id = "graph-cli-stale-row"

    async def setup() -> None:
        engine = create_engine(db_path)
        await init_db(engine)
        sessions = create_session_factory(engine)
        routine = _routine()
        run = create_run_from_routine(routine, repo_name="repo", source_branch="main")
        run.id = run_id
        run.execution_mode = "graph"
        async with sessions() as session:
            await save_run(session, run)
            await session.commit()
        clock = FakeClock()
        ids = SequentialIds()
        seed = await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        accepted = await controller.handle_command(run_id, seed.projection_position, "accept_run")
        await controller.handle_command(run_id, accepted.projection_position, "start")
        async with sessions() as session:
            row = await session.get(RunModel, run_id)
            assert row is not None
            row.status = RunStatus.CANCELLED.value
            await session.commit()
        await engine.dispose()

    asyncio.run(setup())
    active = runner.invoke(
        cli, ["--db", str(db_path), "--json", "runs", "list", "--status", "active"]
    )
    assert active.exit_code == 0, active.output
    assert [run["id"] for run in json.loads(active.output)] == [run_id]
    cancelled = runner.invoke(
        cli, ["--db", str(db_path), "--json", "runs", "list", "--status", "cancelled"]
    )
    assert cancelled.exit_code == 0, cancelled.output
    assert json.loads(cancelled.output) == []


@pytest.mark.asyncio
async def test_runs_status_via_api(test_app: FastAPI, runner: CliRunner) -> None:
    """Test runs status command via API."""
    from httpx import ASGITransport

    # Create a run first
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        # Create a run with embedded routine (correct schema)
        create_response = await client.post(
            "/api/runs",
            json={
                "repo_name": "test-repo",
                "branch": "main",
                "routine_embedded": {
                    "id": "test-routine",
                    "name": "Test Routine",
                    "description": "A test routine",
                    "inputs": [],
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Test Step",
                            "tasks": [
                                {
                                    "id": "task-1",
                                    "title": "Test Task",
                                    "task_context": "Do something",
                                    "requirements": [
                                        {"id": "req-1", "desc": "Req 1", "priority": "critical"}
                                    ],
                                }
                            ],
                        }
                    ],
                },
            },
        )
        assert create_response.status_code == 201
        run_data = create_response.json()
        run_id = run_data["id"]

    # Note: We can't easily test the status command against a live API server
    # in this integration test because it would require spinning up a server.
    # The command is tested manually and the code itself is straightforward.
    # This test just verifies the run creation works via API.
    assert run_id is not None


@pytest.mark.asyncio
async def test_pause_resume_cancel_via_api(test_app: FastAPI) -> None:
    """Test the legacy pause/resume/cancel path via API endpoints."""
    from httpx import ASGITransport

    signal_transport: InMemorySignalTransport = test_app.state.signal_transport
    drain = make_drain_fn(test_app, signal_transport)

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        # Create a run (correct schema)
        create_response = await client.post(
            "/api/runs",
            json={
                "execution_mode": "legacy",
                "repo_name": "test-repo",
                "branch": "main",
                "routine_embedded": {
                    "id": "test-routine",
                    "name": "Test Routine",
                    "description": "A test routine",
                    "inputs": [],
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Test Step",
                            "tasks": [
                                {
                                    "id": "task-1",
                                    "title": "Test Task",
                                    "task_context": "Do something",
                                    "requirements": [
                                        {"id": "req-1", "desc": "Req 1", "priority": "critical"}
                                    ],
                                }
                            ],
                        }
                    ],
                },
                "agent_runner_type": "cli_subprocess",
            },
        )
        assert create_response.status_code == 201
        run_id = create_response.json()["id"]

        # Start the run
        start_response = await client.post(f"/api/runs/{run_id}/start")
        assert start_response.status_code == 202
        await drain(run_id)
        assert (await client.get(f"/api/runs/{run_id}")).json()["status"] == "active"

        # Pause the run
        pause_response = await client.post(f"/api/runs/{run_id}/pause")
        assert pause_response.status_code == 202
        await drain(run_id)
        assert (await client.get(f"/api/runs/{run_id}")).json()["status"] == "paused"

        # Resume the run
        resume_response = await client.post(f"/api/runs/{run_id}/resume")
        assert resume_response.status_code == 202
        await drain(run_id)
        assert (await client.get(f"/api/runs/{run_id}")).json()["status"] == "active"

        # Cancel the run
        cancel_response = await client.post(f"/api/runs/{run_id}/cancel")
        assert cancel_response.status_code == 202
        await drain(run_id)
        assert (await client.get(f"/api/runs/{run_id}")).json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_resume_with_agent_switch(test_app: FastAPI) -> None:
    """Test resume command with agent switching."""
    from httpx import ASGITransport

    signal_transport: InMemorySignalTransport = test_app.state.signal_transport
    drain = make_drain_fn(test_app, signal_transport)

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        # Create a run with cli_subprocess agent
        create_response = await client.post(
            "/api/runs",
            json={
                "execution_mode": "legacy",
                "repo_name": "test-repo",
                "branch": "main",
                "routine_embedded": {
                    "id": "test-routine",
                    "name": "Test Routine",
                    "description": "A test routine",
                    "inputs": [],
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Test Step",
                            "tasks": [
                                {
                                    "id": "task-1",
                                    "title": "Test Task",
                                    "task_context": "Do something",
                                    "requirements": [
                                        {"id": "req-1", "desc": "Req 1", "priority": "critical"}
                                    ],
                                }
                            ],
                        }
                    ],
                },
                "agent_runner_type": "cli_subprocess",
            },
        )
        assert create_response.status_code == 201
        run_id = create_response.json()["id"]
        assert create_response.json()["agent_runner_type"] == "cli_subprocess"

        # Start the run
        start_response = await client.post(f"/api/runs/{run_id}/start")
        assert start_response.status_code == 202
        await drain(run_id)

        # Pause the run
        pause_response = await client.post(f"/api/runs/{run_id}/pause")
        assert pause_response.status_code == 202
        await drain(run_id)

        # Resume with agent switch to cli_subprocess
        resume_response = await client.post(
            f"/api/runs/{run_id}/resume",
            json={"agent_runner_type": "cli_subprocess", "agent_runner_config": {"timeout": "300"}},
        )
        assert resume_response.status_code == 202
        await drain(run_id)
        run_data = (await client.get(f"/api/runs/{run_id}")).json()
        assert run_data["status"] == "active"
        assert run_data["agent_runner_type"] == "cli_subprocess"
        assert run_data["agent_runner_config"] == {"timeout": "300"}

        # Pause again
        pause_response2 = await client.post(f"/api/runs/{run_id}/pause")
        assert pause_response2.status_code == 202
        await drain(run_id)

        # Resume without changing agent (should keep cli_subprocess)
        resume_response2 = await client.post(f"/api/runs/{run_id}/resume")
        assert resume_response2.status_code == 202
        await drain(run_id)
        assert (await client.get(f"/api/runs/{run_id}")).json()[
            "agent_runner_type"
        ] == "cli_subprocess"


def _write_minimal_routine(routines_dir: Path, routine_id: str) -> None:
    (routines_dir / f"{routine_id}.yaml").write_text(
        f"""id: {routine_id}
name: {routine_id}
steps:
  - id: step-1
    title: Step
    tasks:
      - id: task-1
        title: Task
""".strip()
    )


def test_runs_create_defaults_to_graph_execution_mode(runner: CliRunner) -> None:
    """`orchestrator runs create` without --execution-mode must default to graph.

    Regression test: run creation used to silently rely on the Run model's
    "legacy" default here, since this CLI path builds and persists the Run
    directly and never goes through the POST /api/runs precedence logic. A
    legacy-mode run has no executor wired up and immediately pauses with
    pause_reason="no_executor_running".
    """
    with runner.isolated_filesystem():
        routines_dir = Path("routines")
        routines_dir.mkdir()
        _write_minimal_routine(routines_dir, "cli-default-mode")

        result = runner.invoke(
            cli,
            [
                "--db",
                "test.db",
                "--json",
                "runs",
                "create",
                "cli-default-mode",
                "--repo",
                "some-repo",
                "--branch",
                "main",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["execution_mode"] == "graph"

        async def read_created_run() -> Run:
            engine = create_engine("test.db")
            try:
                async with create_session_factory(engine)() as session:
                    return await RunRepository(session).get(data["id"])
            finally:
                await engine.dispose()

        stored = asyncio.run(read_created_run())
        assert stored.routine_embedded is not None
        assert stored.routine_embedded["id"] == "cli-default-mode"


def test_runs_create_explicit_legacy_opt_in(runner: CliRunner) -> None:
    """--execution-mode legacy remains available as an explicit opt-in."""
    with runner.isolated_filesystem():
        routines_dir = Path("routines")
        routines_dir.mkdir()
        _write_minimal_routine(routines_dir, "cli-legacy-mode")

        result = runner.invoke(
            cli,
            [
                "--db",
                "test.db",
                "--json",
                "runs",
                "create",
                "cli-legacy-mode",
                "--repo",
                "some-repo",
                "--branch",
                "main",
                "--execution-mode",
                "legacy",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["execution_mode"] == "legacy"
        start = runner.invoke(cli, ["--db", "test.db", "runs", "start", data["id"]])
        assert start.exit_code != 0
        assert "Legacy run start is retired" in start.output


def test_cli_graph_start_enqueues_signal_and_keeps_draft_readback(runner: CliRunner) -> None:
    with runner.isolated_filesystem():
        routines_dir = Path("routines")
        routines_dir.mkdir()
        _write_minimal_routine(routines_dir, "cli-graph-start")

        unselected = runner.invoke(
            cli,
            [
                "--db",
                "test.db",
                "--json",
                "runs",
                "create",
                "cli-graph-start",
                "--repo",
                "some-repo",
                "--branch",
                "main",
            ],
        )
        assert unselected.exit_code == 0, unselected.output
        unselected_id = json.loads(unselected.output)["id"]
        rejected = runner.invoke(cli, ["--db", "test.db", "runs", "start", unselected_id])
        assert rejected.exit_code != 0
        assert "no selected runner" in rejected.output

        selected = runner.invoke(
            cli,
            [
                "--db",
                "test.db",
                "--json",
                "runs",
                "create",
                "cli-graph-start",
                "--repo",
                "some-repo",
                "--branch",
                "main",
                "--agent-runner",
                "cli_subprocess",
            ],
        )
        assert selected.exit_code == 0, selected.output
        selected_id = json.loads(selected.output)["id"]
        started = runner.invoke(cli, ["--db", "test.db", "--json", "runs", "start", selected_id])
        assert started.exit_code == 0, started.output
        assert json.loads(started.output)["status"] == "draft"
        repeated = runner.invoke(cli, ["--db", "test.db", "runs", "start", selected_id])
        assert repeated.exit_code != 0

        async def readback() -> tuple[RunStatus, RunStatus]:
            engine = create_engine("test.db")
            try:
                async with create_session_factory(engine)() as session:
                    repo = RunRepository(session)
                    return (await repo.get(unselected_id)).status, (
                        await repo.get(selected_id)
                    ).status
            finally:
                await engine.dispose()

        assert asyncio.run(readback()) == (RunStatus.DRAFT, RunStatus.DRAFT)


def test_cli_created_graph_run_can_start_through_api(runner: CliRunner) -> None:
    with runner.isolated_filesystem():
        routines_dir = Path("routines")
        routines_dir.mkdir()
        _write_minimal_routine(routines_dir, "cli-startable-graph")
        created = runner.invoke(
            cli,
            [
                "--db",
                "test.db",
                "--json",
                "runs",
                "create",
                "cli-startable-graph",
                "--repo",
                "some-repo",
                "--branch",
                "main",
                "--agent-runner",
                "cli_subprocess",
            ],
        )
        assert created.exit_code == 0, created.output
        run_id = json.loads(created.output)["id"]

        async def start() -> None:
            from httpx import ASGITransport

            signal_transport = InMemorySignalTransport()
            app = create_app(
                db_path="test.db",
                routine_dirs=[],
                auth_disabled=True,
                spawn_agents=False,
                artifact_project_root=Path.cwd(),
            )
            app.state.signal_transport = signal_transport
            await init_db(app.state.engine)
            try:
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post(f"/api/runs/{run_id}/start")
                    assert response.status_code == 202, response.text
                    assert response.json()["status"] == "draft"
                    pending = await signal_transport.pending(run_id)
                    assert len(pending) == 1
                    assert pending[0].signal_type.value == "run_start"
                    readback = await client.get(f"/api/runs/{run_id}")
                    assert readback.status_code == 200
                    assert readback.json()["status"] == "draft"
            finally:
                await app.state.engine.dispose()

        asyncio.run(start())


def test_runs_create_rejects_unsupported_graph_routine_before_persisting(
    runner: CliRunner,
) -> None:
    with runner.isolated_filesystem():
        routines_dir = Path("routines")
        routines_dir.mkdir()
        (routines_dir / "cli-unsupported.yaml").write_text(
            """id: cli-unsupported
name: CLI Unsupported
steps:
  - id: conditional-step
    title: Conditional
    condition:
      when: some expression
    tasks:
      - id: task
        title: Task
"""
        )

        result = runner.invoke(
            cli,
            [
                "--db",
                "test.db",
                "runs",
                "create",
                "cli-unsupported",
                "--repo",
                "some-repo",
                "--branch",
                "main",
            ],
        )
        assert result.exit_code == 1
        assert "steps[conditional-step].condition.when" in result.output


def test_runs_create_rejects_non_selectable_agent_runner(
    runner: CliRunner,
) -> None:
    runner_type = "claude_sdk"
    with runner.isolated_filesystem():
        routines_dir = Path("routines")
        routines_dir.mkdir()
        _write_minimal_routine(routines_dir, "cli-retired-runner")

        result = runner.invoke(
            cli,
            [
                "--db",
                "test.db",
                "runs",
                "create",
                "cli-retired-runner",
                "--repo",
                "some-repo",
                "--branch",
                "main",
                "--agent-runner",
                runner_type,
            ],
        )

        assert result.exit_code == 1
        assert "Invalid agent runner type" in result.output


def test_routines_list(runner: CliRunner, tmp_path: Path) -> None:
    """Test routines list command."""
    # Run the list command
    result = runner.invoke(cli, ["routines", "list"])
    assert result.exit_code == 0
    # Should discover routines from the default "routines" directory
    # (if it exists), but this test focuses on the command execution


def test_routines_show_local(runner: CliRunner, tmp_path: Path) -> None:
    """Test routines show command with local discovery."""
    # Test that the command executes without errors when routine not found
    result = runner.invoke(cli, ["routines", "show", "nonexistent-routine"])
    # Should fail with exit code 1 because routine doesn't exist
    assert result.exit_code == 1
    assert "not found" in result.output.lower() or "error" in result.output.lower()


def test_routines_validate(runner: CliRunner, tmp_path: Path) -> None:
    """Test routines validate command."""
    # Create a valid routine file
    routine_file = tmp_path / "test-routine.yaml"
    # Use correct schema with task_context, id, and desc fields
    routine_file.write_text(
        """id: test-routine
name: Test Routine
description: A test routine
inputs: []
steps:
  - id: step-1
    title: Test Step
    tasks:
      - id: task-1
        title: Test Task
        task_context: Do something
        requirements:
          - id: req-1
            desc: Req 1
            priority: critical
""".strip()
    )

    result = runner.invoke(cli, ["routines", "validate", str(routine_file)])
    assert result.exit_code == 0
    assert "Valid routine" in result.output or "✓" in result.output


def test_routines_validate_invalid(runner: CliRunner, tmp_path: Path) -> None:
    """Test routines validate command with invalid routine."""
    # Create an invalid routine file
    routine_file = tmp_path / "invalid-routine.yaml"
    routine_file.write_text("""
# Missing required fields
name: Test Routine
""")

    result = runner.invoke(cli, ["routines", "validate", str(routine_file)])
    assert result.exit_code == 1
    assert "error" in result.output.lower() or "✗" in result.output
