"""Integration tests for scaffolding module."""

import shutil
import subprocess
from pathlib import Path

import pytest

from orchestrator.runners import copy_scaffolding, ensure_gitignore

from tests.integration.git_helpers import _git


@pytest.fixture
def repo_with_scaffolding(tmp_path: Path, _base_repo: Path) -> tuple[Path, str, str]:
    """Create a git repo with a routine that has scaffolding.

    Returns: (repo_path, routine_path, commit_sha)
    """
    repo = Path(shutil.copytree(str(_base_repo), str(tmp_path / "repo")))

    # Create routine with scaffolding
    routine_dir = repo / "routines" / "my-routine"
    routine_dir.mkdir(parents=True)

    # Routine file
    routine_yaml = """id: my-routine
name: My Routine
description: Test routine with scaffolding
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

    # Scaffolding files
    scaffolding_dir = routine_dir / "scaffolding"
    scaffolding_dir.mkdir()
    (scaffolding_dir / "template.md").write_text("# Template File\n")

    # Nested scaffolding
    templates_dir = scaffolding_dir / "templates"
    templates_dir.mkdir()
    (templates_dir / "intent.md").write_text("# Intent Document\n")
    (templates_dir / "design.md").write_text("# Design Document\n")

    # Commit
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "Add routine with scaffolding"], cwd=repo)
    commit = _git(["rev-parse", "HEAD"], cwd=repo)

    return repo, "routines/my-routine/routine.yaml", commit


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    """Create a worktree directory."""
    wt = tmp_path / "worktree"
    wt.mkdir()
    return wt


class TestCopyScaffolding:
    def test_copies_all_files(
        self, repo_with_scaffolding: tuple[Path, str, str], worktree: Path
    ) -> None:
        """Copies all scaffolding files to worktree."""
        repo, routine_path, commit = repo_with_scaffolding

        result = copy_scaffolding(repo, routine_path, commit, worktree)

        assert result.files_copied == 3  # template.md + templates/intent.md + templates/design.md
        assert (worktree / ".orchestrator" / "scaffolding" / "template.md").exists()
        assert (worktree / ".orchestrator" / "scaffolding" / "templates" / "intent.md").exists()
        assert (worktree / ".orchestrator" / "scaffolding" / "templates" / "design.md").exists()

    def test_preserves_file_content(
        self, repo_with_scaffolding: tuple[Path, str, str], worktree: Path
    ) -> None:
        """File content is preserved correctly."""
        repo, routine_path, commit = repo_with_scaffolding

        copy_scaffolding(repo, routine_path, commit, worktree)

        content = (worktree / ".orchestrator" / "scaffolding" / "template.md").read_text()
        assert content == "# Template File\n"

        intent_content = (
            worktree / ".orchestrator" / "scaffolding" / "templates" / "intent.md"
        ).read_text()
        assert intent_content == "# Intent Document\n"

    def test_creates_gitignore(
        self, repo_with_scaffolding: tuple[Path, str, str], worktree: Path
    ) -> None:
        """Creates .gitignore with .orchestrator/ entry."""
        repo, routine_path, commit = repo_with_scaffolding

        result = copy_scaffolding(repo, routine_path, commit, worktree)

        assert result.gitignore_updated is True
        gitignore = worktree / ".gitignore"
        assert gitignore.exists()
        assert ".orchestrator/" in gitignore.read_text()

    def test_appends_to_existing_gitignore(
        self, repo_with_scaffolding: tuple[Path, str, str], worktree: Path
    ) -> None:
        """Appends to existing .gitignore without duplicating."""
        repo, routine_path, commit = repo_with_scaffolding
        (worktree / ".gitignore").write_text("*.pyc\n")

        result = copy_scaffolding(repo, routine_path, commit, worktree)

        assert result.gitignore_updated is True
        content = (worktree / ".gitignore").read_text()
        assert "*.pyc" in content
        assert ".orchestrator/" in content

    def test_no_duplicate_gitignore_entry(
        self, repo_with_scaffolding: tuple[Path, str, str], worktree: Path
    ) -> None:
        """Doesn't duplicate .orchestrator/ entry in .gitignore."""
        repo, routine_path, commit = repo_with_scaffolding
        (worktree / ".gitignore").write_text(".orchestrator/\n")

        result = copy_scaffolding(repo, routine_path, commit, worktree)

        assert result.gitignore_updated is False
        content = (worktree / ".gitignore").read_text()
        assert content.count(".orchestrator/") == 1

    def test_custom_target_dir(
        self, repo_with_scaffolding: tuple[Path, str, str], worktree: Path
    ) -> None:
        """Uses custom target directory."""
        repo, routine_path, commit = repo_with_scaffolding

        result = copy_scaffolding(
            repo, routine_path, commit, worktree, target_dir="custom/scaffolding"
        )

        assert result.target_path == str(worktree / "custom" / "scaffolding")
        assert (worktree / "custom" / "scaffolding" / "template.md").exists()

    def test_empty_scaffolding(self, tmp_path: Path, worktree: Path, _base_repo: Path) -> None:
        """Handles routine with empty scaffolding directory."""
        repo = Path(shutil.copytree(str(_base_repo), str(tmp_path / "repo")))

        # Routine with empty scaffolding
        routine_dir = repo / "routines" / "empty-scaffold"
        routine_dir.mkdir(parents=True)
        (routine_dir / "routine.yaml").write_text("id: empty-scaffold\nname: Empty\n")
        (routine_dir / "scaffolding").mkdir()

        _git(["add", "."], cwd=repo)
        _git(["commit", "-m", "Add routine with empty scaffolding"], cwd=repo)
        commit = _git(["rev-parse", "HEAD"], cwd=repo)

        result = copy_scaffolding(repo, "routines/empty-scaffold/routine.yaml", commit, worktree)

        assert result.files_copied == 0
        # Directory still gets created
        assert (worktree / ".orchestrator" / "scaffolding").exists()

    def test_no_scaffolding_directory(
        self, tmp_path: Path, worktree: Path, _base_repo: Path
    ) -> None:
        """Handles routine without scaffolding directory gracefully."""
        repo = Path(shutil.copytree(str(_base_repo), str(tmp_path / "repo")))

        # Routine without scaffolding
        routine_dir = repo / "routines" / "no-scaffold"
        routine_dir.mkdir(parents=True)
        (routine_dir / "routine.yaml").write_text("id: no-scaffold\nname: No Scaffold\n")

        _git(["add", "."], cwd=repo)
        _git(["commit", "-m", "Add routine without scaffolding"], cwd=repo)
        commit = _git(["rev-parse", "HEAD"], cwd=repo)

        result = copy_scaffolding(repo, "routines/no-scaffold/routine.yaml", commit, worktree)

        # No files copied, but no error
        assert result.files_copied == 0


class TestEnsureGitignore:
    def test_creates_new_gitignore(self, worktree: Path) -> None:
        """Creates .gitignore if it doesn't exist."""
        result = ensure_gitignore(worktree, ".orchestrator/")

        assert result is True
        content = (worktree / ".gitignore").read_text()
        assert ".orchestrator/" in content

    def test_appends_to_existing(self, worktree: Path) -> None:
        """Appends to existing .gitignore."""
        (worktree / ".gitignore").write_text("*.log\n")

        result = ensure_gitignore(worktree, ".orchestrator/")

        assert result is True
        content = (worktree / ".gitignore").read_text()
        assert "*.log" in content
        assert ".orchestrator/" in content

    def test_no_duplicate(self, worktree: Path) -> None:
        """Doesn't add duplicate entry."""
        (worktree / ".gitignore").write_text(".orchestrator/\n")

        result = ensure_gitignore(worktree, ".orchestrator/")

        assert result is False
        content = (worktree / ".gitignore").read_text()
        assert content.count(".orchestrator/") == 1

    def test_handles_trailing_slash_variants(self, worktree: Path) -> None:
        """Handles entry with/without trailing slash."""
        (worktree / ".gitignore").write_text(".orchestrator\n")

        result = ensure_gitignore(worktree, ".orchestrator/")

        assert result is False  # .orchestrator (without slash) is already there

    def test_linked_worktree_uses_anchored_repository_exclude(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        linked = tmp_path / "linked"
        repo.mkdir()
        (repo / "SMOKE_SPEC.md").write_text("one source file\n", encoding="utf-8")
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "add", "SMOKE_SPEC.md"], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "fixture",
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "worktree", "add", "-b", "run-test", str(linked)],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        (linked / ".orchestrator").mkdir()
        (linked / ".orchestrator" / "runtime.json").write_text("{}\n", encoding="utf-8")
        nested = linked / "nested" / ".orchestrator"
        nested.mkdir(parents=True)
        (nested / "user.txt").write_text("user source\n", encoding="utf-8")

        assert ensure_gitignore(linked, ".orchestrator/") is True

        assert not (linked / ".gitignore").exists()
        assert not (repo / ".gitignore").exists()
        excluded = subprocess.run(
            ["git", "check-ignore", "-q", ".orchestrator/runtime.json"], cwd=linked
        )
        nested_not_excluded = subprocess.run(
            ["git", "check-ignore", "-q", "nested/.orchestrator/user.txt"], cwd=linked
        )
        assert excluded.returncode == 0
        assert nested_not_excluded.returncode == 1
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=linked,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert status == "?? nested/.orchestrator/user.txt\n"


class TestScaffoldingIntegration:
    """Integration tests for scaffolding in the workflow."""

    @pytest.mark.asyncio
    async def test_scaffolding_copied_on_worktree_creation(
        self, tmp_path: Path, _base_repo: Path
    ) -> None:
        """Scaffolding is copied when worktree is created during run start."""

        from orchestrator.graph_runtime import GraphWorktreePreparer
        from orchestrator.config import AgentRunnerType, RoutineSource
        from orchestrator.config.global_config import GlobalConfig, PathsConfig
        from orchestrator.db import create_engine, create_session_factory, init_db
        from orchestrator.db import create_wired_event_store_v2
        from orchestrator.db import RunRepository
        from orchestrator.state.factory import create_run_from_routine
        from orchestrator.workflow import LocalAutoVerifyRunner
        from orchestrator.workflow import PersistentEventEmitter
        from orchestrator.workflow.service import WorkflowService

        # Create a test repo with routine and scaffolding
        (tmp_path / "repos").mkdir()
        repo = Path(shutil.copytree(str(_base_repo), str(tmp_path / "repos" / "test-repo")))

        # Create routine with scaffolding
        routine_dir = repo / "routines" / "test-routine"
        routine_dir.mkdir(parents=True)

        routine_yaml = """id: test-routine
name: Test Routine
description: Test routine with scaffolding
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

        # Scaffolding files
        scaffolding_dir = routine_dir / "scaffolding"
        scaffolding_dir.mkdir()
        (scaffolding_dir / "template.md").write_text("# Template File\n")
        (scaffolding_dir / "guide.md").write_text("# Guide\n")

        # Commit
        _git(["add", "."], cwd=repo)
        _git(["commit", "-m", "Add routine with scaffolding"], cwd=repo)
        _git(["rev-parse", "HEAD"], cwd=repo)

        # Setup database
        engine = create_engine(":memory:")
        await init_db(engine)
        session_factory = create_session_factory(engine)

        # Setup global config with paths
        repos_dir = tmp_path / "repos"
        worktrees_dir = tmp_path / "worktrees"
        worktrees_dir.mkdir(parents=True)

        global_config = GlobalConfig(
            paths=PathsConfig(
                repos_dir=str(repos_dir),
                worktrees_dir=str(worktrees_dir),
            )
        )

        async def create_service(session):
            event_store = create_wired_event_store_v2(session)
            return WorkflowService(
                session=session,
                repo=RunRepository(session),
                event_store_v2=event_store,
                event_emitter=PersistentEventEmitter(event_store),
                auto_verify_runner=LocalAutoVerifyRunner(),
                global_config=global_config,
            )

        preparer = GraphWorktreePreparer(session_factory, create_service, global_config)

        # Create run
        async with session_factory() as session:
            from orchestrator.config import discover_routines_in_repo

            # For PROJECT routines, use discover_routines_in_repo which finds directory-based routines
            project_routines = discover_routines_in_repo(repo, "main")
            routine = next((r for r in project_routines if r.config.id == "test-routine"), None)
            assert routine is not None, (
                f"Routine not found. Available: {[r.config.id for r in project_routines]}"
            )

            run = create_run_from_routine(
                routine=routine.config,
                repo_name="test-repo",
                source_branch="main",
                routine_source=RoutineSource.PROJECT,
            )
            run.execution_mode = "graph"
            run.routine_embedded = routine.config.model_dump(mode="json")
            # For PROJECT routines, path is already relative to repo root
            run.routine_path = routine.path
            run.routine_commit = routine.commit
            run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
            run.worktree_enabled = True

            repo_db = RunRepository(session)
            event_store = create_wired_event_store_v2(session)
            emitter = PersistentEventEmitter(event_store)
            service = WorkflowService(
                session=session,
                repo=repo_db,
                event_store_v2=event_store,
                event_emitter=emitter,
                auto_verify_runner=LocalAutoVerifyRunner(),
            )

            await service.create_run(run)
            run_id = run.id

            await session.commit()

        assert await preparer.prepare(run_id)

        # Verify scaffolding was copied
        async with session_factory() as session:
            repo_db = RunRepository(session)
            run = await repo_db.get(run_id)

            assert run.worktree_path is not None
            worktree_path = Path(run.worktree_path)
            assert worktree_path.exists()

            # Check routine files were copied to .orchestrator/routine-files/
            routine_files_path = worktree_path / ".orchestrator" / "routine-files"
            assert routine_files_path.exists()
            assert (routine_files_path / "scaffolding" / "template.md").exists()
            assert (routine_files_path / "scaffolding" / "guide.md").exists()

            # Verify content
            assert (
                routine_files_path / "scaffolding" / "template.md"
            ).read_text() == "# Template File\n"
            assert (routine_files_path / "scaffolding" / "guide.md").read_text() == "# Guide\n"

            # Runtime scaffolding is ignored without changing project source.
            assert not (worktree_path / ".gitignore").exists()
            ignored = subprocess.run(
                [
                    "git",
                    "check-ignore",
                    "-q",
                    ".orchestrator/routine-files/scaffolding/template.md",
                ],
                cwd=worktree_path,
            )
            assert ignored.returncode == 0

        # Cleanup
        await engine.dispose()

    @pytest.mark.asyncio
    async def test_scaffolding_optional_if_missing(self, tmp_path: Path, _base_repo: Path) -> None:
        """Run should succeed even if routine has no scaffolding."""
        from orchestrator.graph_runtime import GraphWorktreePreparer
        from orchestrator.config import AgentRunnerType, RoutineSource
        from orchestrator.config.global_config import GlobalConfig, PathsConfig
        from orchestrator.db import create_engine, create_session_factory, init_db
        from orchestrator.db import create_wired_event_store_v2
        from orchestrator.db import RunRepository
        from orchestrator.state.factory import create_run_from_routine
        from orchestrator.workflow import LocalAutoVerifyRunner
        from orchestrator.workflow import PersistentEventEmitter
        from orchestrator.workflow.service import WorkflowService

        # Create a test repo with routine but NO scaffolding
        (tmp_path / "repos").mkdir()
        repo = Path(shutil.copytree(str(_base_repo), str(tmp_path / "repos" / "test-repo")))

        # Create routine WITHOUT scaffolding
        routine_dir = repo / "routines" / "no-scaffold"
        routine_dir.mkdir(parents=True)

        routine_yaml = """id: no-scaffold
name: No Scaffold Routine
description: Routine without scaffolding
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

        # Commit
        _git(["add", "."], cwd=repo)
        _git(["commit", "-m", "Add routine without scaffolding"], cwd=repo)
        _git(["rev-parse", "HEAD"], cwd=repo)

        # Setup database
        engine = create_engine(":memory:")
        await init_db(engine)
        session_factory = create_session_factory(engine)

        # Setup global config with paths
        repos_dir = tmp_path / "repos"
        worktrees_dir = tmp_path / "worktrees"
        worktrees_dir.mkdir(parents=True)

        global_config = GlobalConfig(
            paths=PathsConfig(
                repos_dir=str(repos_dir),
                worktrees_dir=str(worktrees_dir),
            )
        )

        async def create_service(session):
            event_store = create_wired_event_store_v2(session)
            return WorkflowService(
                session=session,
                repo=RunRepository(session),
                event_store_v2=event_store,
                event_emitter=PersistentEventEmitter(event_store),
                auto_verify_runner=LocalAutoVerifyRunner(),
                global_config=global_config,
            )

        preparer = GraphWorktreePreparer(session_factory, create_service, global_config)

        # Create run
        async with session_factory() as session:
            from orchestrator.config import discover_routines_in_repo

            # For PROJECT routines, use discover_routines_in_repo which finds directory-based routines
            project_routines = discover_routines_in_repo(repo, "main")
            routine = next((r for r in project_routines if r.config.id == "no-scaffold"), None)
            assert routine is not None, (
                f"Routine not found. Available: {[r.config.id for r in project_routines]}"
            )

            run = create_run_from_routine(
                routine=routine.config,
                repo_name="test-repo",
                source_branch="main",
                routine_source=RoutineSource.PROJECT,
            )
            run.execution_mode = "graph"
            run.routine_embedded = routine.config.model_dump(mode="json")
            # For PROJECT routines, path is already relative to repo root
            run.routine_path = routine.path
            run.routine_commit = routine.commit
            run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
            run.worktree_enabled = True

            repo_db = RunRepository(session)
            event_store = create_wired_event_store_v2(session)
            emitter = PersistentEventEmitter(event_store)
            service = WorkflowService(
                session=session,
                repo=repo_db,
                event_store_v2=event_store,
                event_emitter=emitter,
                auto_verify_runner=LocalAutoVerifyRunner(),
            )

            await service.create_run(run)
            run_id = run.id

            await session.commit()

        assert await preparer.prepare(run_id)

        # Verify run succeeded and worktree was created
        async with session_factory() as session:
            repo_db = RunRepository(session)
            run = await repo_db.get(run_id)

            assert run.worktree_path is not None
            worktree_path = Path(run.worktree_path)
            assert worktree_path.exists()

            # Scaffolding directory may or may not exist, but run should succeed
            # (copy_scaffolding creates the target directory even if no files copied)

        # Cleanup
        await engine.dispose()
