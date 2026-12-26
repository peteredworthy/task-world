"""Integration tests for project routine discovery from git repositories."""

import shutil
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from orchestrator.config import (
    GlobalConfig,
    PathsConfig,
    RoutineConfig,
    RoutineSource,
    discover_routines_in_repo,
    get_routine_from_repo,
)
from orchestrator.db import RunRepository, init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator, task_context_sources_view
from orchestrator.graph_runtime import (
    GraphController,
    assemble_graph_dispatch_context,
    render_graph_node_prompt,
    seed_run,
)

from tests.integration.git_helpers import _git


def _add_flat_routine(repo: Path, routine_id: str, name: str = "Test Routine") -> None:
    """Add a flat file routine to the repo."""
    routines_dir = repo / "routines"
    routines_dir.mkdir(exist_ok=True)
    routine_yaml = f"""id: {routine_id}
name: {name}
description: A test routine
inputs: []
steps:
  - id: S-01
    title: Step One
    tasks:
      - id: T-01
        title: Task One
        task_context: Do the task
        requirements:
          - id: R-01
            desc: Do something
            priority: critical
        artifacts: []
"""
    (routines_dir / f"{routine_id}.yaml").write_text(routine_yaml)
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", f"Add routine {routine_id}"], cwd=repo)


def _add_directory_routine(
    repo: Path, routine_id: str, name: str = "Dir Routine", with_scaffolding: bool = False
) -> None:
    """Add a directory-based routine to the repo."""
    routine_dir = repo / "routines" / routine_id
    routine_dir.mkdir(parents=True, exist_ok=True)
    routine_yaml = f"""id: {routine_id}
name: {name}
description: A directory-based routine
inputs: []
steps:
  - id: S-01
    title: Step One
    tasks:
      - id: T-01
        title: Task One
        task_context: Do the task
        requirements:
          - id: R-01
            desc: Do something
            priority: critical
        artifacts: []
"""
    (routine_dir / "routine.yaml").write_text(routine_yaml)

    if with_scaffolding:
        scaffolding_dir = routine_dir / "scaffolding"
        scaffolding_dir.mkdir(exist_ok=True)
        (scaffolding_dir / "template.md").write_text("# Template\n")

    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", f"Add directory routine {routine_id}"], cwd=repo)


def _add_multifile_directory_routine(repo: Path, routine_id: str) -> None:
    """Add a directory routine whose root YAML references external step files."""
    routine_dir = repo / "routines" / routine_id
    steps_dir = routine_dir / "steps"
    steps_dir.mkdir(parents=True, exist_ok=True)

    (routine_dir / "routine.yaml").write_text(
        f"""routine:
  id: {routine_id}
  name: Multi-file Routine
  description: A directory routine with step file references
  inputs: []
  steps:
    - id: S-01
      file: steps/step-01.yaml
"""
    )
    (steps_dir / "step-01.yaml").write_text(
        """step:
  title: Referenced Step
  tasks:
    - id: T-01
      title: Referenced Task
      task_context: Do the referenced task
      requirements:
        - id: R-01
          desc: Complete the referenced task
          priority: critical
      artifacts: []
"""
    )

    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", f"Add multi-file routine {routine_id}"], cwd=repo)


@pytest.fixture
def repo_with_routines(tmp_path: Path, _base_repo: Path) -> Path:
    """Create a git repo with sample routines.

    Uses shutil.copytree from the session-scoped base repo instead of
    git init + config + commit (saves ~150 ms per test).
    """
    return Path(shutil.copytree(str(_base_repo), str(tmp_path / "project")))


class TestDiscoverRoutinesInRepo:
    def test_no_routines_dir(self, repo_with_routines: Path) -> None:
        """Empty list when routines/ directory doesn't exist."""
        routines = discover_routines_in_repo(repo_with_routines, "main")
        assert routines == []

    def test_empty_routines_dir(self, repo_with_routines: Path) -> None:
        """Empty list when routines/ is empty."""
        (repo_with_routines / "routines").mkdir()
        _git(["add", "."], cwd=repo_with_routines)
        _git(["commit", "--allow-empty", "-m", "Add empty routines dir"], cwd=repo_with_routines)

        routines = discover_routines_in_repo(repo_with_routines, "main")
        assert routines == []

    def test_discover_flat_routine(self, repo_with_routines: Path) -> None:
        """Discovers flat file routines (routines/*.yaml)."""
        _add_flat_routine(repo_with_routines, "my-routine", "My Routine")

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert len(routines) == 1
        r = routines[0]
        assert r.config.id == "my-routine"
        assert r.config.name == "My Routine"
        assert r.source == RoutineSource.PROJECT
        assert r.path == "routines/my-routine.yaml"
        assert r.commit is not None and len(r.commit) == 40  # Full SHA
        assert r.has_scaffolding is False

    def test_discover_multiple_routines(self, repo_with_routines: Path) -> None:
        """Discovers multiple routines."""
        _add_flat_routine(repo_with_routines, "alpha", "Alpha")
        _add_flat_routine(repo_with_routines, "beta", "Beta")

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert len(routines) == 2
        ids = {r.config.id for r in routines}
        assert ids == {"alpha", "beta"}

    def test_discover_directory_routine(self, repo_with_routines: Path) -> None:
        """Discovers directory-based routines (routines/*/routine.yaml)."""
        _add_directory_routine(repo_with_routines, "feature-x", "Feature X")

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert len(routines) == 1
        r = routines[0]
        assert r.config.id == "feature-x"
        assert r.config.name == "Feature X"
        assert r.path == "routines/feature-x/routine.yaml"
        assert r.has_scaffolding is False

    def test_discover_directory_routine_with_scaffolding(self, repo_with_routines: Path) -> None:
        """Detects scaffolding directory in directory-based routines."""
        _add_directory_routine(
            repo_with_routines, "with-scaffold", "With Scaffold", with_scaffolding=True
        )

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert len(routines) == 1
        r = routines[0]
        assert r.config.id == "with-scaffold"
        assert r.has_scaffolding is True
        assert r.scaffolding_path == "routines/with-scaffold/scaffolding/"

    def test_discover_directory_routine_resolves_step_files(self, repo_with_routines: Path) -> None:
        """Resolves file: step references for project routines read from git."""
        _add_multifile_directory_routine(repo_with_routines, "multi-file")

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert len(routines) == 1
        step = routines[0].config.steps[0]
        assert step.id == "S-01"
        assert step.file is None
        assert step.title == "Referenced Step"
        assert len(step.tasks) == 1
        assert step.tasks[0].id == "T-01"

    def test_step_files_without_a_parent_id_keep_their_own(self, repo_with_routines: Path) -> None:
        """A routine may list several step files and leave the ids to them."""
        steps_dir = repo_with_routines / "routines" / "own-ids" / "steps"
        steps_dir.mkdir(parents=True)
        (steps_dir.parent / "routine.yaml").write_text(
            "id: own-ids\nname: Own ids\nsteps:\n"
            "  - file: steps/one.yaml\n  - file: steps/two.yaml\n"
        )
        for name, step_id in (("one", "S-01"), ("two", "S-02")):
            (steps_dir / f"{name}.yaml").write_text(
                f"id: {step_id}\ntitle: Step {name}\ntasks:\n"
                "  - id: T-01\n    title: Task\n    task_context: Do the task\n"
                "    requirements:\n      - id: R-01\n        desc: Do it\n"
            )
        _git(["add", "."], cwd=repo_with_routines)
        _git(["commit", "-m", "Add routine with step ids in files"], cwd=repo_with_routines)

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert [[step.id for step in r.config.steps] for r in routines] == [["S-01", "S-02"]]

    def test_discover_mixed_routines(self, repo_with_routines: Path) -> None:
        """Discovers both flat and directory-based routines."""
        _add_flat_routine(repo_with_routines, "flat-one", "Flat One")
        _add_directory_routine(repo_with_routines, "dir-one", "Dir One")

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert len(routines) == 2
        ids = {r.config.id for r in routines}
        assert ids == {"flat-one", "dir-one"}

    def test_discover_on_different_branch(self, repo_with_routines: Path) -> None:
        """Discovers routines from a specific branch."""
        # Add routine on main
        _add_flat_routine(repo_with_routines, "main-routine", "Main Routine")

        # Create feature branch and add a different routine
        _git(["checkout", "-b", "feature"], cwd=repo_with_routines)
        _add_flat_routine(repo_with_routines, "feature-routine", "Feature Routine")
        _git(["checkout", "main"], cwd=repo_with_routines)

        # Check main branch
        main_routines = discover_routines_in_repo(repo_with_routines, "main")
        assert len(main_routines) == 1
        assert main_routines[0].config.id == "main-routine"

        # Check feature branch
        feature_routines = discover_routines_in_repo(repo_with_routines, "feature")
        assert len(feature_routines) == 2
        ids = {r.config.id for r in feature_routines}
        assert ids == {"main-routine", "feature-routine"}

    def test_invalid_yaml_skipped(self, repo_with_routines: Path) -> None:
        """Invalid YAML files are silently skipped."""
        routines_dir = repo_with_routines / "routines"
        routines_dir.mkdir()
        (routines_dir / "invalid.yaml").write_text("not: valid: yaml: {{}")
        _add_flat_routine(repo_with_routines, "valid", "Valid")

        routines = discover_routines_in_repo(repo_with_routines, "main")

        assert len(routines) == 1
        assert routines[0].config.id == "valid"


class TestGetRoutineFromRepo:
    def test_get_existing_routine(self, repo_with_routines: Path) -> None:
        """Gets a specific routine by ID."""
        _add_flat_routine(repo_with_routines, "target", "Target")
        _add_flat_routine(repo_with_routines, "other", "Other")

        routine = get_routine_from_repo(repo_with_routines, "main", "target")

        assert routine is not None
        assert routine.config.id == "target"
        assert routine.config.name == "Target"

    def test_get_nonexistent_routine(self, repo_with_routines: Path) -> None:
        """Returns None for non-existent routine."""
        _add_flat_routine(repo_with_routines, "exists", "Exists")

        routine = get_routine_from_repo(repo_with_routines, "main", "does-not-exist")

        assert routine is None


# --- API Tests ---


@pytest.fixture
def repos_dir(tmp_path: Path) -> Path:
    """Create a repos directory."""
    repos = tmp_path / "repos"
    repos.mkdir()
    return repos


@pytest.fixture
def app_with_repos(repos_dir: Path, repo_with_routines: Path):
    """Create an app with a custom repos directory containing our test repo."""
    # Copy repo into repos_dir
    target = repos_dir / "test-project"
    shutil.copytree(repo_with_routines, target)

    app = create_app(
        db_path=":memory:",
        auth_disabled=True,
        global_config=GlobalConfig(paths=PathsConfig(repos_dir=str(repos_dir))),
    )
    return app, target


@pytest.fixture
async def client_with_repo(
    app_with_repos: tuple,
) -> AsyncGenerator[tuple[AsyncClient, Path], None]:
    """Create test client with a repo in the repos directory."""
    app, target = app_with_repos
    await init_db(app.state.engine)
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, target
    await app.state.engine.dispose()


async def test_list_routines_empty(
    client_with_repo: tuple[AsyncClient, Path],
) -> None:
    """List routines returns empty when no routines exist."""
    client, _repo = client_with_repo

    response = await client.get("/api/repos/test-project/routines?branch=main")

    assert response.status_code == 200
    data = response.json()
    assert data["routines"] == []
    assert data["branch"] == "main"


async def test_list_routines_with_routines(
    client_with_repo: tuple[AsyncClient, Path],
) -> None:
    """List routines returns routines from the repo."""
    client, repo = client_with_repo
    _add_flat_routine(repo, "api-routine", "API Routine")

    response = await client.get("/api/repos/test-project/routines?branch=main")

    assert response.status_code == 200
    data = response.json()
    assert len(data["routines"]) == 1
    r = data["routines"][0]
    assert r["id"] == "api-routine"
    assert r["name"] == "API Routine"
    assert r["source"] == "PROJECT"
    assert r["path"] == "routines/api-routine.yaml"
    assert r["has_scaffolding"] is False
    assert "config" in r


async def test_get_routine(
    client_with_repo: tuple[AsyncClient, Path],
) -> None:
    """Get a specific routine by ID."""
    client, repo = client_with_repo
    _add_flat_routine(repo, "target-routine", "Target Routine")

    response = await client.get("/api/repos/test-project/routines/target-routine?branch=main")

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == "target-routine"
    assert data["name"] == "Target Routine"
    assert "config" in data


@pytest.mark.graph_qualification
async def test_project_routine_round_trip_keeps_context_alias_in_worker_prompt(
    client_with_repo: tuple[AsyncClient, Path],
    app_with_repos: tuple,
) -> None:
    client, repo = client_with_repo
    routine_path = repo / "routines" / "bound-context.yaml"
    routine_path.parent.mkdir()
    routine_path.write_text(
        """id: bound-context
name: Bound context
inputs:
  - name: feature
    required: true
steps:
  - id: S-01
    title: Scope the task
    tasks:
      - id: T-01
        title: Read its original intent
        task_context: 'INTENT: {{context.original_intent}}'
        context_from:
          - artifact: 'docs/{{feature}}/scope.md'
            as: original_intent
        requirements:
          - id: R-01
            desc: Review the supplied intent
""",
        encoding="utf-8",
    )
    source = repo / "docs" / "changes" / "scope.md"
    source.parent.mkdir(parents=True)
    source.write_text("Keep the garden clock paused while applying settings.\n", encoding="utf-8")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "Declare named context for a routine"], cwd=repo)

    routine = await client.get("/api/repos/test-project/routines/bound-context?branch=main")
    assert routine.status_code == 200, routine.text
    created = await client.post(
        "/api/runs",
        json={
            "repo_name": "test-project",
            "branch": "main",
            "routine_embedded": routine.json()["config"],
            "config": {"feature": "changes", "task_units": True},
        },
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    app, _ = app_with_repos
    sessions = app.state.session_factory
    clock, ids = FakeClock(), SequentialIdGenerator()
    async with sessions() as session:
        stored = await RunRepository(session).get(run_id)
    await seed_run(
        sessions,
        RoutineConfig.model_validate(stored.routine_embedded),
        run_id=run_id,
        clock=clock,
        id_gen=ids,
        run_config=stored.config,
        task_units=True,
    )
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(
        run_id, await controller.current_position(run_id), "accept_run"
    )
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    scheduled = await controller.handle_command(
        run_id, started.projection_position, "schedule_tick", {"max_grants": 1}
    )
    dispatched = [item for item in scheduled.outbox_items if item.kind == "agent_dispatch"]
    assert dispatched, [
        (event.event_type, event.payload)
        for result in (accepted, started, scheduled)
        for event in result.events
    ]
    (item,) = dispatched
    context = await assemble_graph_dispatch_context(sessions, item, worktree_path=str(repo))
    sources = task_context_sources_view(
        context.graph_projection, context.node_payload["task_region_id"]
    )
    assert [(source["as"], source["artifact"]) for source in sources] == [
        ("original_intent", "docs/changes/scope.md")
    ]
    prompt = render_graph_node_prompt(context)
    assert "INTENT: Keep the garden clock paused while applying settings." in prompt
    assert "{{context.original_intent}}" not in prompt


async def test_get_routine_not_found(
    client_with_repo: tuple[AsyncClient, Path],
) -> None:
    """Get routine returns 404 for non-existent routine."""
    client, _repo = client_with_repo

    response = await client.get("/api/repos/test-project/routines/nonexistent?branch=main")

    assert response.status_code == 404
