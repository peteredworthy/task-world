"""CLI commands that work on local files: runs, database care, routines, runners."""

import json
import sqlite3
from pathlib import Path

from click.testing import CliRunner

from orchestrator.cli import cli

ROUTINE = """id: demo
name: Demo
description: Shows things
inputs:
  - name: goal
    description: What to do
    required: true
steps:
  - id: step-1
    title: Build
    tasks:
      - id: task-1
        title: Code
        requirements:
          - id: req-1
            desc: Works
"""


def _json(runner: CliRunner, *arguments: str) -> object:
    result = runner.invoke(cli, ["--db", "local.db", "--json", *arguments])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _create(runner: CliRunner, repo: str) -> str:
    options = ("--repo", repo, "--branch", "main", "--config", "goal=ship")
    created = _json(runner, "runs", "create", "demo", *options)
    assert isinstance(created, dict)
    return created["id"]


def _listed(runner: CliRunner, *filters: str) -> dict[str, tuple[str, str]]:
    runs = _json(runner, "runs", "list", *filters)
    assert isinstance(runs, list)
    return {run["id"]: (run["repo_name"], run["status"]) for run in runs}


def test_local_runs_survive_backup_restore_and_rebuild(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(tmp_path):
        Path("routines").mkdir()
        Path("routines/demo.yaml").write_text(ROUTINE)
        first = _create(runner, "app")
        backup = _json(runner, "db", "create-backup", "--notes", "before", "--backup-dir", "kept")
        assert isinstance(backup, dict)
        assert backup["notes"] == "before"
        second = _create(runner, "other")

        assert _listed(runner) == {first: ("app", "draft"), second: ("other", "draft")}
        assert _listed(runner, "--repo", "other") == {second: ("other", "draft")}
        assert _listed(runner, "--status", "active") == {}

        # A damaged run row comes back from the event log, but not under a live server.
        with sqlite3.connect("local.db") as database:
            database.execute("update runs set repo_name = 'damaged'")
        database.close()
        lock = Path(".orchestrator/server.lock")
        lock.parent.mkdir(exist_ok=True)
        lock.touch()
        refused = runner.invoke(cli, ["--db", "local.db", "db", "rebuild-projections"])
        assert refused.exit_code == 1
        assert "Stop the server" in refused.output
        assert {repo for repo, _status in _listed(runner).values()} == {"damaged"}
        lock.unlink()
        rebuilt = runner.invoke(cli, ["--db", "local.db", "db", "rebuild-projections"])
        assert rebuilt.exit_code == 0, rebuilt.output
        assert _listed(runner) == {first: ("app", "draft"), second: ("other", "draft")}

        restored = _json(
            runner, "db", "restore-backup", backup["metadata_path"], "--target-db", "restored.db"
        )
        assert isinstance(restored, dict)
        assert restored["backup_id"] == backup["backup_id"]
        from_backup = runner.invoke(cli, ["--db", "restored.db", "runs", "list"])
        assert from_backup.output.split(" | ") == [first, "demo", "draft", "app\n"]


def test_local_commands_refuse_what_does_not_exist(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(tmp_path):
        Path("routines").mkdir()
        for arguments, message in (
            (["db", "create-backup"], "Database file not found: local.db"),
            (["runs", "list", "--status", "sleeping"], "Invalid status 'sleeping'"),
            (["runs", "start", "no-such-run"], "Error: "),
            (
                ["runs", "create", "demo", "--repo", "app", "--branch", "main"],
                "Routine 'demo' not found",
            ),
            (["routines", "show", "demo"], "Routine 'demo' not found"),
            (["server-status", "--log-dir", "nowhere"], "no valid supervisor state"),
            (["crash-barrier-crash", "--slot", "1", "--state-dir", "nowhere"], "disabled"),
        ):
            result = runner.invoke(cli, ["--db", "local.db", *arguments])
            assert (result.exit_code, message in result.output) == (1, True), result.output


def test_routine_commands_read_local_files(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(tmp_path):
        Path("routines").mkdir()
        Path("routines/demo.yaml").write_text(ROUTINE)
        Path("project/routines").mkdir(parents=True)
        Path("project/routines/own.yaml").write_text(ROUTINE.replace("id: demo", "id: own"))
        Path("broken.yaml").write_text("id: [")
        Path("invalid.yaml").write_text("name: No identity\n")

        listed = runner.invoke(cli, ["routines", "list", "--project", "project"])
        assert "demo | Demo | 1 steps | [local]" in listed.output.splitlines()
        assert "own | Demo | 1 steps | [project]" in listed.output.splitlines()

        shown = _json(runner, "routines", "show", "demo")
        assert shown == {
            "id": "demo",
            "name": "Demo",
            "description": "Shows things",
            "inputs": [{"name": "goal", "description": "What to do", "required": True}],
            "steps": [
                {
                    "id": "step-1",
                    "title": "Build",
                    "tasks": [{"id": "task-1", "title": "Code", "requirements": 1}],
                }
            ],
        }
        text = runner.invoke(cli, ["routines", "show", "own", "--project", "project"])
        for fact in ("Routine: Demo", "- goal: What to do [required]", "- Code (1 requirements)"):
            assert fact in text.output

        valid = _json(runner, "routines", "validate", "routines/demo.yaml")
        assert valid == {"valid": True, "id": "demo", "name": "Demo", "steps": 1, "inputs": 1}
        for path in ("broken.yaml", "invalid.yaml"):
            result = runner.invoke(cli, ["--json", "routines", "validate", path])
            assert result.exit_code == 1
            report = json.loads(result.output)
            assert report["valid"] is False and report["errors"]


def test_agent_list_reports_each_runner_and_how_to_install_missing_ones() -> None:
    runner = CliRunner()
    environment = {"PATH": "/nonexistent"}
    listed = runner.invoke(cli, ["--json", "agents", "detect"], env=environment)
    assert listed.exit_code == 0, listed.output
    options = json.loads(listed.output)
    text = runner.invoke(cli, ["agents", "list"], env=environment)

    assert "codex_server" in {option["agent_runner_type"] for option in options}
    for option in options:
        assert f"{'✓' if option['available'] else '✗'} {option['name']}" in text.output
        if not option["available"] and option["install_hint"]:
            assert f"Install: {option['install_hint']}" in text.output


def test_a_refused_command_leaves_the_database_in_one_file(tmp_path: Path) -> None:
    """A leftover WAL would make a later restore refuse the path."""
    runner = CliRunner()
    with runner.isolated_filesystem(tmp_path):
        for refused in (("list", "--status", "unknown"), ("start", "missing")):
            assert runner.invoke(cli, ["--db", "local.db", "runs", *refused]).exit_code == 1
            assert [path.name for path in Path().glob("local.db*")] == ["local.db"]
