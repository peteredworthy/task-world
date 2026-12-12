"""Typed command observations flow through the production driver and durable graph."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import psutil
import pytest
import yaml

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import ProgramCommand, RoutineConfig, RoutineSource
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    SemanticArtifactRecord,
    build_projection,
    output_record_payloads_view,
    program_result,
)
from orchestrator.graph_runtime import CheckWorkspaceExecutionRequest, execute_check_workspace
from tests.integration.git_helpers import _git, _init_repo, _commit_file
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


async def _run(
    tmp_path: Path,
    commands: dict[str, ProgramCommand],
    *,
    condition: bool = False,
    retire: Path | None = None,
    redeliver: bool = False,
):
    harness = await _make_joined_harness(tmp_path, None, scenario="program")
    try:
        observed = {
            "type": "object",
            "required": ["status", "trash"],
            "properties": {"status": {"type": "integer"}, "trash": {"type": "array"}},
            "additionalProperties": False,
        }
        nodes: dict[str, dict[str, Any]] = {}
        result: dict[str, str] = {}
        for name in commands:
            node: dict[str, Any] = {"kind": "command", "binding": name, "output": "data"}
            if result:
                node["inputs"] = {"previous": result}
                if condition:
                    node["when"] = {"port": "previous", "nonempty": "trash"}
            nodes[name] = node
            result = {"from": name + ".data", "contract": "observation"}
        routine = {
            "id": "observe",
            "name": "Observe",
            "graph": {
                "version": 1,
                "nodes": nodes,
                "result": result,
                "contracts": {
                    "observation": {"meaning": "HTTP status and trash", "schema": observed}
                },
            },
        }
        source = tmp_path / "programs"
        sha = install_program(source, "observe", yaml.safe_dump({"routine": routine}))
        harness.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        harness.app.state.global_config.program_commands = commands
        payload = {
            "routine_id": "observe",
            "repo_name": "project",
            "branch": "main",
            "agent_runner_type": "codex_server",
        }
        created = await harness.client.post("/api/runs", json=payload)
        assert created.status_code == 201, created.text
        run_id = created.json()["id"]
        assert created.json()["routine_sha"] == sha
        # Start may not silently switch to a new server binding.
        harness.app.state.global_config.program_commands = {}
        refused = await harness.client.post(f"/api/runs/{run_id}/start")
        assert refused.status_code == 422 and "approved command" in refused.text
        harness.app.state.global_config.program_commands = commands
        assert (await harness.client.post(f"/api/runs/{run_id}/start")).status_code == 202
        harness.app.state.global_config.program_commands = {}
        if retire:
            retire.rename(retire.with_suffix(".retired"))
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        events = await harness.events(run_id)
        if redeliver:
            (callback,) = [e for e in events if e.event_type == "callback_accepted"]
            (accepted,) = [
                e
                for e in events
                if e.event_type == "output_record_accepted"
                and e.payload["record_type"] == "semantic_artifact"
            ]
            raw = deepcopy(accepted.payload)
            for key in ("run_id", "created_at", "producer_port", "payload", "graph_position"):
                raw.pop(key)
            record = SemanticArtifactRecord.model_validate(raw).model_dump(
                mode="json", by_alias=True
            )
            request = {
                key: callback.payload[key]
                for key in (
                    "execution_id",
                    "lease_id",
                    "lease_generation",
                    "node_id",
                    "idempotency_key",
                )
            }
            request.update(
                base_snapshot_id="routine-snapshot",
                observed_graph_position=callback.position - 1,
                payload={"output_records": [record]},
            )
            for expected in ("callback_duplicate_returned", "callback_rejected_conflict"):
                duplicate = await harness.controllers[-1].handle_command(
                    run_id, events[-1].position, "submit_callback", request
                )
                assert [e.event_type for e in duplicate.events] == [expected], duplicate.events
                record["value"]["content"]["status"] = 200
                events = await harness.events(run_id)
            assert sum(e.event_type == "callback_accepted" for e in events) == 1
        result = await harness.client.get(f"/api/runs/{run_id}/graph/result")
        if outcome.completed:
            assert result.status_code == 200 and result.json() == program_result(
                build_projection(events)
            )
        else:
            assert result.status_code == 409, result.text
        workflow = await _workflow_events(harness.app.state.session_factory, run_id)
        assert not harness.factory.execution_contexts and not any(
            e.event_type == "runner_baseline_recorded" for e in events
        )
        assert not harness.process_registry.has_run_owners(run_id)
        assert (harness.repo / "README.md").read_text() == "# Test\n"
        assert _git(["rev-list", "--count", "HEAD"], cwd=harness.repo) == "1"
        worktree = Path((await harness.client.get(f"/api/runs/{run_id}")).json()["worktree_path"])
        assert (worktree / "README.md").read_text() == "# Test\n"
        assert not _git(["status", "--porcelain"], cwd=worktree)
        return outcome, events, workflow
    finally:
        await harness.close()


async def test_commands_publish_an_observed_product_failure_and_its_exact_lineage(tmp_path: Path):
    observer = _command(
        "import os,sys,json; assert json.load(sys.stdin)=={}; "
        "assert os.environ['SETTING']=='yes' and 'HOME' not in os.environ; "
        "print('private diagnostics', file=sys.stderr); "
        "print(json.dumps({'status':413,'trash':[]}))",
        environment={"SETTING": "yes"},
    )
    consumer = _command(
        "import sys,json; obj=json.load(sys.stdin); "
        "assert obj=={'previous':{'status':413,'trash':[]}}; "
        "print(json.dumps(obj['previous']))"
    )
    outcome, events, workflow = await _run(tmp_path, {"observe": observer, "report": consumer})
    assert outcome.completed, (
        outcome,
        [e.payload.get("reason") for e in events if "reason" in e.payload],
    )
    projection = build_projection(events)
    assert program_result(projection)["content"] == {"status": 413, "trash": []}
    facts = sorted(
        (
            r
            for r in output_record_payloads_view(projection).values()
            if r.record_type == "semantic_artifact"
        ),
        key=lambda record: record.producer_node_id,
    )
    assert len(facts) == 2 and list(facts[1].value.source_record_ids) == [facts[0].record_id]
    for record, command in zip(facts, (observer, consumer), strict=True):
        receipt = record.value.provenance
        assert receipt["source"] == "data_command"
        assert (
            receipt["command_sha256"]
            == hashlib.sha256(
                json.dumps(
                    command.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
        )
        assert receipt["exit_code"] == 0 and receipt["duration_ms"] >= 0
        assert receipt["commit_sha"] and receipt["tree_sha"]
        assert "private diagnostics" not in json.dumps(receipt)
    assert facts[0].value.provenance["stderr_ref"]["content_hash"]
    assert sum(event["event_type"] == "run_worktree_commit_completed" for event in workflow) == 1


async def test_command_condition_only_invokes_the_selected_branch(tmp_path: Path):
    for nonempty in (True, False):
        root = tmp_path / str(nonempty)
        root.mkdir()
        await _assert_command_branch(root, nonempty)


async def _assert_command_branch(tmp_path: Path, nonempty: bool):
    report = tmp_path / "report"
    contents = {"status": 413, "trash": ["document"] if nonempty else []}
    outcome, events, _ = await _run(
        tmp_path,
        {
            "observe": _command(f"print({json.dumps(contents)!r})"),
            "report": _command(
                f"from pathlib import Path; Path({str(report)!r}).touch(); "
                """print('{"status":200,"trash":[]}')"""
            ),
        },
        condition=True,
    )
    assert outcome.completed, outcome
    assert report.exists() == nonempty
    assert program_result(build_projection(events))["content"]["status"] == (
        200 if nonempty else 413
    )


async def test_no_command_observation_survives_a_process_failure(tmp_path: Path):
    command = _command("""print('{"status":413,"trash":[]}'); raise SystemExit(7)""")
    outcome, events, _ = await _run(tmp_path, {"observe": command})
    assert not outcome.completed
    assert not any(
        r.record_type == "semantic_artifact"
        for r in output_record_payloads_view(build_projection(events)).values()
    )
    failures = [e.payload["reason"] for e in events if e.event_type == "agent_died"]
    assert failures and all("exit 7" in f.lower() for f in failures), (outcome, failures)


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


async def _refusal(root: Path, command: ProgramCommand, reason: str, *, retire: Path | None = None):
    root.mkdir()
    outcome, events, _ = await _run(root, {"observe": command}, retire=retire)
    assert not outcome.completed
    assert not any(
        r.record_type == "semantic_artifact"
        for r in output_record_payloads_view(build_projection(events)).values()
    )
    failures = [e.payload["reason"] for e in events if e.event_type == "agent_died"]
    assert failures and all(reason in f.lower() for f in failures), (outcome, failures)


async def test_launch_loss_and_timeout_never_publish_command_observations(tmp_path: Path):
    retired = tmp_path / "observer"
    retired.symlink_to(sys.executable)
    await _refusal(
        tmp_path / "gone", ProgramCommand(argv=[str(retired)]), "launch failed", retire=retired
    )
    await _refusal(
        tmp_path / "timeout", _command("import time; time.sleep(15)", timeout_seconds=1), "timeout"
    )


async def test_invalid_oversized_and_wrong_shape_outputs_never_publish_observations(tmp_path: Path):
    await _refusal(tmp_path / "invalid", _command("print('invalid')"), "one valid json")
    await _refusal(
        tmp_path / "duplicate",
        _command("""print('{"status":200,"status":413,"trash":[]}')"""),
        "one valid json",
    )
    await _refusal(
        tmp_path / "oversize", _command("print('x'*1000000)", max_output_bytes=256), "output limit"
    )
    await _refusal(
        tmp_path / "wrong", _command("""print('{"status":413}')"""), "content validation failed"
    )


async def test_checkout_mutation_prevents_publication_and_leaves_no_residue(tmp_path: Path):
    await _refusal(
        tmp_path / "mutation",
        _command(
            """from pathlib import Path; Path("README.md").write_text("edited"); print('{"status":413,"trash":[]}')"""
        ),
        "differs from accepted snapshot",
    )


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


async def test_duplicate_delivery_returns_prior_receipt_and_replay_rejects_missing_authority(
    tmp_path: Path,
):
    count = tmp_path / "invocations"
    command = _command(
        f"from pathlib import Path; Path({str(count)!r}).open('a').write('1'); "
        """print('{"status":413,"trash":[]}')"""
    )
    outcome, events, _ = await _run(tmp_path, {"observe": command}, redeliver=True)
    assert outcome.completed and count.read_text() == "1"
    assert program_result(build_projection(events))["content"] == {"status": 413, "trash": []}
    records = [
        e
        for e in events
        if e.event_type == "output_record_accepted"
        and e.payload["record_type"] == "semantic_artifact"
    ]
    assert len(records) == 1
    changed = deepcopy(records[0].payload)
    del changed["value"]["provenance"]["stdout_ref"]
    damaged = [e.model_copy(update={"payload": changed}) if e is records[0] else e for e in events]
    with pytest.raises(ValueError, match="command evidence"):
        program_result(build_projection(damaged))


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
    launch = tmp_path / "launch"
    launch.mkdir()
    _, observed, _ = await _run(
        launch, {"observe": _command("""print('{"status":413,"trash":[]}')""")}
    )
    fact = program_result(build_projection(observed))
    assert fact["content"] == {"status": 413, "trash": []}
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
