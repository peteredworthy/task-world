"""Two ordinary named launches and a fresh server over the same durable history."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest
import yaml
from orchestrator.config import ProgramCommand, RoutineSource
from tests.integration.codex_server_loopback import (
    Call,
    Conversation,
    ScriptedCodexModel,
    Shell,
    Step,
)
from tests.integration.embedded_orchestrator import running_graph_app
from tests.integration.git_helpers import _commit_file, _init_repo
from tests.integration.test_backend_program import ROUTINES, install_program

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(shutil.which("codex") is None, reason="needs local Codex"),
]


async def _cli(client: Any, *args: str) -> dict[str, Any]:
    env = {**os.environ, "ORCHESTRATOR_API_TOKEN": client.headers["Authorization"].split(" ")[1]}
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("orchestrator")),
        "--json",
        "runs",
        *args,
        "--url",
        str(client.base_url),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await process.communicate()
    assert process.returncode == 0, (out, err)
    return json.loads(out)


async def _settle(client: Any, path: str) -> dict[str, Any]:
    async with asyncio.timeout(90):
        while True:
            run = (await client.get(path)).raise_for_status().json()
            if run["status"] in {"completed", "paused", "failed", "cancelled"}:
                if run["status"] != "completed":
                    page = (
                        await client.get(path + "/graph/events?payload_mode=full&limit=100")
                    ).json()
                    for e in page:
                        if "rejected" in e["event_type"] or "recovery_requested" in e["event_type"]:
                            print(e["event_type"], str(e["payload"])[:1200])
                    pytest.fail(str((run["pause_reason"], run["last_error"])))
                return run
            await asyncio.sleep(0.15)


async def _operations(client: Any, path: str) -> dict[str, list[Any]]:
    """Only compare the generated instructions. Identities of actual executions differ."""
    cursor = "0"
    operations: dict[str, list[Any]] = {"node_created": [], "edge_created": []}
    lifecycle = []
    proposals = {}
    while cursor != "null":
        page = (
            await client.get(
                path + "/graph/events",
                params={
                    "payload_mode": "full",
                    "limit": 50,
                    "from_position": cursor,
                },
            )
        ).raise_for_status()
        for event in page.json():
            payload = event["payload"]
            kind = event["event_type"]
            if kind == "run_lifecycle_changed":
                lifecycle.append(payload["to_state"])
            if kind == "graph_patch_accepted":
                proposals[payload["patch_id"]] = payload["proposed_by_node_id"]
            if kind in operations:
                if payload.get("patch_id"):
                    payload["patch_id"] = proposals[payload["patch_id"]]
                operations[kind].append({k: v for k, v in payload.items() if k != "run_id"})
        cursor = page.headers["x-next-position"]
    assert "active" in lifecycle and lifecycle[-1] == "completed"
    assert all(operations.values())
    return operations


async def test_program_cli_and_http_reject_old_receiver_and_keep_only_corrected_result(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repos" / "fixture"
    repo.mkdir(parents=True)
    _init_repo(repo)
    _commit_file(repo, "inventory.txt", "a\nb\n", "Add inventories")
    routines = tmp_path / "programs"
    name = "read-inventory"
    sha = install_program(routines, name)
    program = yaml.safe_load((ROUTINES / name / "routine.yaml").read_text())
    schema = program["routine"]["graph"]["contracts"]["inventory"]["schema"]
    schema["properties"]["quality"] = {"type": "string", "enum": ["confirmed", "unknown"]}
    schema["required"].append("quality")
    new_sha = _commit_file(
        routines, name + ".yaml", yaml.safe_dump(program), "Require quality on receiving port"
    )
    assert new_sha != sha

    def submit(**value: Any) -> Call:
        return Call("submit", {"outputs": {"semantic_artifact": value}})

    def script(turn: Conversation) -> list[Call]:
        packet = json.JSONDecoder().raw_decode(turn.prompt.split("Program input:\n", 1)[1])[0]
        if packet["node"] == "read":
            assert packet["receiver"]["schema"] == schema
            invalid = [
                submit(names=["old"]),
                submit(names=[], quality="bad"),
                submit(names=[], quality="unknown", extra=True),
            ]
            # Exercise one correction per independent execution, within its allowance.
            return [invalid[len(requests)], submit(names=["a", "b"], quality="confirmed")]
        assert packet["inputs"] == {"inventory": {"names": ["a", "b"], "quality": "confirmed"}}
        return [submit(count=2)]

    model = ScriptedCodexModel(script)

    def install(app: Any, url: str) -> None:
        app.state.routine_dirs = [(routines, RoutineSource.LOCAL)]
        model.install(app, url)

    requests = []
    async with running_graph_app(tmp_path, install) as client:
        cli_run = await _cli(
            client,
            "create",
            name,
            "--repo",
            "fixture",
            "--branch",
            "main",
            "--agent",
            "codex_server",
            "--config",
            "acceptance_command_timeout_seconds=180",
            "--config",
            "label=001",
            "--agent-config-json",
            json.dumps(model.runner_config()),
        )
        created = await client.post(
            "/api/runs",
            json=dict(
                routine_id=name,
                repo_name="fixture",
                branch="main",
                agent_runner_type="codex_server",
                agent_runner_config=model.runner_config(),
                config={"label": "001", "acceptance_command_timeout_seconds": 180},
            ),
        )
        assert created.status_code == 201, created.text
        http_run = created.json()
        for key in ("routine_sha", "routine_embedded", "agent_runner_type", "config"):
            assert cli_run[key] == http_run[key], key
        assert cli_run["routine_sha"] == new_sha
        third = (
            (
                await client.post(
                    "/api/runs",
                    json=dict(
                        routine_id=name,
                        repo_name="fixture",
                        branch="main",
                        agent_runner_type="codex_server",
                        agent_runner_config=model.runner_config(),
                        config={"label": "001"},
                    ),
                )
            )
            .raise_for_status()
            .json()
        )
        for run in [cli_run, http_run, third]:
            path = "/api/runs/" + run["id"]
            if run is cli_run:
                await _cli(client, "start", run["id"])
            else:
                assert (await client.post(path + "/start")).status_code == 202
            await _settle(client, path)
            result = (await client.get(path + "/graph/result")).raise_for_status().json()
            assert result["content"] == {"count": 2}
            requests.append((path, result))
        assert len(model.conversations) == 6
        for turn in model.conversations[::2]:
            assert "quality" in json.dumps(turn.tool_schemas["submit"])
            assert "rejected" in str(turn.tool_outputs), turn.tool_outputs
        assert requests[0][1]["definition_sha256"] == requests[1][1]["definition_sha256"]
        assert await _operations(client, requests[0][0]) == await _operations(
            client, requests[1][0]
        )
    async with running_graph_app(tmp_path, install) as client:
        for path, result in requests:
            assert (await client.get(path + "/graph/result")).json() == result
    print(
        json.dumps(
            {
                "launch_sha": new_sha,
                "runs": requests,
                "prompt_sha256": [
                    hashlib.sha256(c.prompt.encode()).hexdigest() for c in model.conversations
                ],
            }
        )
    )


async def test_coding_cli_and_http_produce_the_same_operations_from_separate_grants(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repos" / "fixture"
    repo.mkdir(parents=True)
    _init_repo(repo)
    _commit_file(repo, "SPEC.md", "Add answer.txt containing the line 42.", "Goal")
    routines = tmp_path / "programs"
    name = "feature-delivery"
    sha = install_program(routines, name)

    def submit(**value: Any) -> Call:
        return Call("submit", {"outputs": {"semantic_artifact": value}})

    def script(turn: Conversation) -> list[Step]:
        if "Program input:\n" in turn.prompt:
            packet = json.JSONDecoder().raw_decode(turn.prompt.split("Program input:\n", 1)[1])[0]
            if packet["node"] == "inventory":
                return [
                    Shell("cat SPEC.md"),
                    submit(observations=["The requested answer is missing."]),
                ]
            sources = list(packet["sources"])
            if packet["node"] == "plan-1":
                assert "answer.txt" in packet["specification"]
                return [
                    submit(
                        because="The missing file is the only requested change.",
                        evidence=sources,
                        work=dict(
                            key="answer",
                            objective="Add the requested answer.",
                            scope=["answer.txt"],
                            covers=["specification"],
                        ),
                        finish=True,
                    )
                ]
            assert packet["node"] == "audit"
            return [
                Shell("cat answer.txt"),
                submit(
                    verdict="passed",
                    reason="The line equals 42.",
                    evidence=sources,
                    coverage=packet["coverage"],
                ),
            ]
        if turn.role == "verifier":
            return [
                Shell("cat answer.txt"),
                Call(
                    "grade",
                    {
                        "req_id": "specification",
                        "grade": "A",
                        "grade_reason": "42 on its own line.",
                    },
                ),
                Call("submit"),
            ]
        return [Shell("echo 42 > answer.txt"), Call("submit")]

    model = ScriptedCodexModel(script)
    check = ProgramCommand(
        argv=[
            sys.executable,
            "-B",
            "-c",
            "from pathlib import Path; assert Path('answer.txt').read_text() == '42\\n'",
        ]
    )

    def install(app: Any, url: str) -> None:
        app.state.routine_dirs = [(routines, RoutineSource.LOCAL)]
        app.state.global_config.program_commands = {"acceptance": check}
        model.install(app, url)

    async with running_graph_app(tmp_path, install) as client:
        config = {"feature_spec_path": "SPEC.md", "acceptance_command_timeout_seconds": 180}
        cli_run = await _cli(
            client,
            "create",
            name,
            "--repo",
            "fixture",
            "--branch",
            "main",
            "--agent",
            "codex_server",
            "--qualify",
            "--config-json",
            json.dumps(config),
            "--agent-config-json",
            json.dumps(model.runner_config()),
        )
        payload = dict(
            routine_id=name,
            repo_name="fixture",
            branch="main",
            agent_runner_type="codex_server",
            config=config,
            agent_runner_config=model.runner_config(),
        )
        grant = await client.post(
            "/api/runs/reliable-plan-qualification",
            json={"interaction_contract": "coding-v1", "launch": payload},
        )
        assert grant.status_code == 201, grant.text
        created = await client.post(
            "/api/runs",
            json={**payload, "reliable_plan_qualification_reference": grant.json()["reference"]},
        )
        assert created.status_code == 201, created.text
        http_run = created.json()
        assert cli_run["routine_sha"] == sha
        for key in ("routine_sha", "agent_runner_type", "routine_embedded", "agent_runner_config"):
            assert cli_run[key] == http_run[key]
        assert cli_run["agent_runner_type"] == "codex_server"
        assert {k: v for k, v in cli_run["config"].items() if k != "_coding_grant"} == {
            k: v for k, v in http_run["config"].items() if k != "_coding_grant"
        }
        operations = []
        results = []
        for run in [cli_run, http_run]:
            path = "/api/runs/" + run["id"]
            if run is cli_run:
                await _cli(client, "start", run["id"])
            else:
                assert (await client.post(path + "/start")).status_code == 202
            await _settle(client, path)
            result = (await client.get(path + "/graph/result")).raise_for_status().json()
            assert result["content"]["verdict"] == "passed"
            results.append(result["definition_sha256"])
            operations.append(await _operations(client, path))
        assert len(model.conversations) == 10
        assert results[0] == results[1]
        assert operations[0] == operations[1]
        print(
            json.dumps(
                dict(
                    sha=sha,
                    runs=[cli_run["id"], http_run["id"]],
                    definition=results[0],
                    nodes=[node["node_id"] for node in operations[0]["node_created"]],
                    edges=len(operations[0]["edge_created"]),
                )
            )
        )
