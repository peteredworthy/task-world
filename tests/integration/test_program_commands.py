"""Typed command observations flow through the production driver and durable graph."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import psutil
import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import ProgramCommand, RoutineConfig, RoutineSource
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    build_projection,
    output_record_payloads_view,
    program_result,
)
from orchestrator.graph_runtime import CheckWorkspaceExecutionRequest, execute_check_workspace
from tests.integration.git_helpers import _git, _init_repo, _commit_file
from tests.integration.prepared_journeys import ProgramApp, program_app
from tests.integration.test_backend_program import install_program
from tests.integration.test_graph_run_driver import (
    GradingAgent,
    SubmitAgent,
    _create_graph_run,
    _driver,
    _events,
    _routine,
    _workflow_events,
)
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(60)]


def _command(code: str, **settings: Any) -> ProgramCommand:
    return ProgramCommand(argv=[sys.executable, "-I", "-c", code], **settings)


async def test_data_command_cancellation_settles_child_before_discarding_snapshot(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    identity = subprocess.check_output(
        ["git", "rev-parse", "HEAD", "HEAD^{tree}"], cwd=repo, text=True
    ).splitlines()
    report = tmp_path / "report"
    argv = _command(
        "import subprocess,sys,time,os,json; from pathlib import Path; "
        "assert json.load(sys.stdin)=={'a': {}}; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(15)']); "
        f"Path({str(report)!r}).write_text(json.dumps([os.getcwd(),child.pid])); "
        "time.sleep(15)"
    ).argv
    request = CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation=argv,
        command_text="test",
        shell=False,
        timeout_seconds=20,
        snapshot_ref="HEAD",
        snapshot_id="routine-snapshot",
        expected_commit_sha=identity[0],
        expected_tree_sha=identity[1],
        data_stdin=b'{"a":{}}',
        max_output_bytes=128,
    )
    task = asyncio.create_task(
        execute_check_workspace(request, FilesystemArtifactStore(tmp_path / "artifacts"))
    )
    try:
        async with asyncio.timeout(10):
            while not report.exists() or not report.read_text():
                if task.done():
                    pytest.fail(str(await task))
                await asyncio.sleep(0.02)
        checkout, pid = json.loads(report.read_text())
        assert checkout != str(repo) and Path(checkout).exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not Path(checkout).exists()
        assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_changed_source_snapshot_refuses_before_command_start(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    commit = _git(["rev-parse", "HEAD"], cwd=repo)
    tree = _git(["rev-parse", "HEAD^{tree}"], cwd=repo)
    report = tmp_path / "invoked"
    request = CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation=_command(f"from pathlib import Path; Path({str(report)!r}).touch()").argv,
        command_text="test",
        shell=False,
        timeout_seconds=5,
        snapshot_ref="HEAD",
        snapshot_id="routine-snapshot",
        expected_commit_sha=commit,
        expected_tree_sha=tree,
        data_stdin=b"{}",
        max_output_bytes=128,
    )
    _commit_file(repo, "README.md", "changed", "Competing change")
    with pytest.raises(ValueError, match="does not name the accepted commit"):
        await execute_check_workspace(request, FilesystemArtifactStore(tmp_path / "artifacts"))
    assert not report.exists()


def _observer(**nodes: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "observe",
        "name": "Observe",
        "graph": {
            "version": 1,
            "nodes": {
                name: {"kind": "command", "binding": name, "output": "data", **node}
                for name, node in nodes.items()
            },
            "result": {"from": list(nodes)[-1] + ".data", "contract": "observation"},
            "contracts": {
                "observation": {
                    "meaning": "HTTP status and trash",
                    "schema": {
                        "type": "object",
                        "required": ["status", "trash"],
                        "properties": {
                            "status": {"type": "integer"},
                            "trash": {"type": "array"},
                        },
                        "additionalProperties": False,
                    },
                }
            },
        },
    }


async def _no_agent(*_args: Any) -> None:
    raise AssertionError("a command program starts no agent")


async def _assert_nothing_but_records(app: ProgramApp, run: dict[str, Any]) -> None:
    harness = app.harness
    assert not harness.factory.execution_contexts
    assert not any(e.event_type == "runner_baseline_recorded" for e in await app.events())
    assert not harness.process_registry.has_run_owners(app.run_id)
    for checkout in (harness.repo, Path(run["worktree_path"])):
        assert (checkout / "README.md").read_text() == "# Test\n"
    assert not _git(["status", "--porcelain"], cwd=Path(run["worktree_path"]))
    assert _git(["rev-list", "--count", "HEAD"], cwd=harness.repo) == "1"


async def test_commands_publish_an_observed_product_failure_and_its_exact_lineage(
    tmp_path: Path,
) -> None:
    invoked = tmp_path / "invoked"
    note = f"open({str(invoked)!r}, 'a').write('NAME '); "
    commands = {
        "observe": _command(
            note.replace("NAME", "observe")
            + "import os,sys,json; assert json.load(sys.stdin)=={}; "
            "assert os.environ['SETTING']=='yes' and 'HOME' not in os.environ; "
            "print('private diagnostics', file=sys.stderr); "
            "print(json.dumps({'status':413,'trash':[]}))",
            environment={"SETTING": "yes"},
        ),
        "report": _command(
            note.replace("NAME", "report") + "import sys,json; obj=json.load(sys.stdin); "
            "assert obj=={'previous':{'status':413,'trash':[]}}; "
            "print(json.dumps(obj['previous']))"
        ),
        "restore": _command(note.replace("NAME", "restore")),
    }
    routine = _observer(
        observe={},
        report={"inputs": {"previous": {"from": "observe.data", "contract": "observation"}}},
        restore={
            "inputs": {"previous": {"from": "report.data", "contract": "observation"}},
            "when": {"port": "previous", "nonempty": "trash"},
        },
    )
    async with program_app(tmp_path, _no_agent, routine, {}) as app:
        settings = app.harness.app.state.global_config
        settings.program_commands = commands
        await app.create()
        # Start may not silently switch to a new server binding.
        settings.program_commands = {}
        refused = await app.harness.client.post(app.path + "/start")
        assert refused.status_code == 422 and "approved command" in refused.text
        settings.program_commands = commands
        run = await app.finish()

        assert run["status"] == "completed", (run["last_error"], app.harness.outcomes)
        assert invoked.read_text().split() == ["observe", "report"]
        projection = build_projection(await app.events())
        result = await app.get("/graph/result")
        assert result == program_result(projection)
        assert result["content"] == {"status": 413, "trash": []}
        facts = {
            record.producer_node_id.removeprefix("program-"): record
            for record in output_record_payloads_view(projection).values()
            if record.record_type == "semantic_artifact"
        }
        observed, reported, passed_on = (facts[name] for name in commands)
        assert list(reported.value.source_record_ids) == [observed.record_id]
        assert list(passed_on.value.source_record_ids) == [reported.record_id]
        assert passed_on.value.provenance["source"] == "condition_passthrough"
        for name in ("observe", "report"):
            receipt = facts[name].value.provenance
            canonical = json.dumps(
                commands[name].model_dump(mode="json"), sort_keys=True, separators=(",", ":")
            )
            assert receipt["command_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
            assert receipt["source"] == "data_command"
            assert receipt["exit_code"] == 0 and receipt["duration_ms"] >= 0
            assert receipt["commit_sha"] and receipt["tree_sha"]
            assert "private diagnostics" not in json.dumps(receipt)
        assert observed.value.provenance["stderr_ref"]["content_hash"]
        await _assert_nothing_but_records(app, run)
        workflow = await _workflow_events(app.harness.app.state.session_factory, app.run_id)
        assert [event["event_type"] for event in workflow].count(
            "run_worktree_commit_completed"
        ) == 1


async def test_an_observation_of_the_wrong_shape_stops_the_run_unpublished(tmp_path: Path) -> None:
    command = _command("""print('{"status":413}')""")
    async with program_app(tmp_path, _no_agent, _observer(observe={}), {}) as app:
        app.harness.app.state.global_config.program_commands = {"observe": command}
        await app.create()
        run = await app.finish()

        assert run["status"] != "completed"
        events = await app.events()
        assert not any(event.payload.get("record_type") == "semantic_artifact" for event in events)
        reasons = [e.payload["reason"] for e in events if e.event_type == "agent_died"]
        assert reasons and all("content validation failed" in reason for reason in reasons)
        result = await app.harness.client.get(app.path + "/graph/result")
        assert result.status_code == 409, result.text
        await _assert_nothing_but_records(app, run)


async def test_routine_inputs_cannot_request_an_unapproved_path_or_command(tmp_path: Path):
    harness = await _make_joined_harness(tmp_path, None, scenario="program")
    try:
        source = tmp_path / "programs"
        install_program(source, "compare-inventories-local")
        harness.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        report = tmp_path / "invoked"
        command = _command(f"from pathlib import Path; Path({str(report)!r}).touch()")
        payload = {
            "routine_id": "compare-inventories-local",
            "repo_name": "project",
            "branch": "main",
            "agent_runner_type": "codex_server",
        }
        response = await harness.client.post("/api/runs", json=payload)
        assert response.status_code == 422 and "approved command" in response.text
        harness.app.state.global_config.program_commands = {
            f"inventory-{verb}": command for verb in ("before", "after", "difference", "report")
        }
        for config in (
            {"path": "../outside.txt"},
            {"_program_commands": {"inventory-before": {"argv": ["/bin/echo"]}}},
        ):
            response = await harness.client.post("/api/runs", json={**payload, "config": config})
            assert response.status_code == 422 and next(iter(config)) in response.text
        assert (await harness.client.get("/api/runs")).json()["runs"] == []
        assert not report.exists()
    finally:
        await harness.close()


class _RestoreWorker(SubmitAgent):
    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []

    async def execute(self, context: Any, on_checklist_update: Any, on_submit: Any, **kwargs: Any):
        self.prompts.append(context.prompt)
        items = [] if len(self.prompts) == 1 else ["document"]
        (Path(context.working_dir) / "trash.json").write_text(json.dumps(items))
        return await self._submit_and_result(on_submit)


async def test_preserved_413_drives_mandatory_check_and_reopens_only_the_responsible_task(
    tmp_path: Path,
):
    # What `graph/result` returned for a finished observation program.
    fact = {
        "record_id": "semantic-artifact-exec-1-semantic_artifact",
        "content": {"status": 413, "trash": []},
    }
    repo = tmp_path / "restore"
    repo.mkdir()
    _init_repo(repo)
    _commit_file(repo, "observed.json", json.dumps(fact), "Accepted restore observation")
    _commit_file(
        repo,
        "check.py",
        """import json
from pathlib import Path
observed = json.loads(Path("observed.json").read_text())
print(observed["record_id"], observed["content"])
if observed["content"]["status"] == 413 and "document" not in json.loads(Path("trash.json").read_text()):
    print("Restore rejected with HTTP 413 must preserve document in trash")
    raise SystemExit(1)
""",
        "Check the observed restore failure",
    )
    routine = _routine().model_dump(mode="json", by_alias=True)
    task = routine["steps"][0]["tasks"][0]
    task["task_context"] = "Reject over-quota restore while preserving the original trash entry."
    task["auto_verify"] = {
        "items": [{"id": "restore", "cmd": shlex.join([sys.executable, "-I", "check.py"])}]
    }
    db = create_engine(tmp_path / "restore.db")
    try:
        await init_db(db)
        sessions = create_session_factory(db)
        run_id = "repair-restore"
        await _create_graph_run(
            sessions,
            RoutineConfig.model_validate(routine),
            run_id=run_id,
            repo=repo,
            config={"task_units": True},
        )
        worker = _RestoreWorker()
        outcome = await _driver(
            sessions,
            repo=repo,
            agents={"worker": worker, "verifier": GradingAgent("A")},
            dispatch_order=[],
        ).run(run_id)
        events = await _events(sessions, run_id)
        assert outcome.completed, (
            outcome,
            [e.payload.get("reason") for e in events if "reason" in e.payload][-8:],
        )
        checks = [
            e
            for e in events
            if e.event_type == "output_record_accepted"
            and e.payload["record_type"] == "check_result"
        ]
        # The mandatory submission gate rejects bad bytes before a candidate
        # exists. Local repair resumes that task from its failed checkpoint.
        workflow = await _workflow_events(sessions, run_id)
        gates = [
            event["payload"]
            for event in workflow
            if event["event_type"] == "graph_submission_gate_audited"
            and event["payload"]["phase"] == "submission"
        ]
        assert [gate["report"]["results"][0]["exit_code"] for gate in gates] == [1, 0]
        assert all(fact["record_id"] in json.dumps(gate["report"]) for gate in gates)
        (checkpoint,) = [e for e in events if e.event_type == "task_builder_checkpointed"]
        (closed,) = [e for e in events if e.event_type == "task_unit_closed"]
        assert checkpoint.payload["reason"] == "local_repair"
        assert checkpoint.payload["unit_id"] == closed.payload["unit_id"]
        assert checkpoint.payload["snapshot_id"] == gates[1]["base_snapshot_id"]
        assert gates[0]["node_id"] == gates[1]["node_id"] == checkpoint.payload["node_id"]
        assert gates[0]["execution_id"] != gates[1]["execution_id"]
        (check,) = checks
        assert check.payload["value"]["exit_code"] == 0
        assert fact["record_id"] in check.payload["value"]["stdout_tail"]
        assert checkpoint.position < check.position < closed.position
        assert len(worker.prompts) == 2 and "HTTP 413" in worker.prompts[1]
        assert json.loads((repo / "trash.json").read_bytes()) == ["document"]
        assert json.loads((repo / "observed.json").read_bytes()) == fact
    finally:
        await db.dispose()
