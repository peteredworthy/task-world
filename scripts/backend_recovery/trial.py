"""Exercise the installed local transport on the public named feature launch.

Only the loopback model knows the scripted implementations. Neither the routine,
the target repository nor the acceptance check receives the protected tests.
"""

from __future__ import annotations
import argparse
import asyncio
from collections import Counter
import json
import logging
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from typing import Any

from orchestrator.config import ProgramCommand, RoutineSource
from tests.integration.codex_server_loopback import (
    Call,
    Conversation,
    ScriptedCodexModel,
    Shell,
    Step,
)
from tests.integration.embedded_orchestrator import running_graph_app
from tests.integration.git_helpers import _git
from tests.integration.test_backend_program import install_program
from tests.e2e.test_codex_server_program import _cli
from .workspace import ROOT, seed_repository, grade_commit, digest
from .report import identity, ProofError

# This public check only knows about the application and its public tests.
INSPECT = """import ast, pathlib, subprocess, sys
subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", "test_workspace"], check=True)
print(" ".join(n.name for n in ast.parse(pathlib.Path("main.py").read_text()).body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))))
"""
STAGES = {
    "history": "Implement durable version snapshots, trash and restore with regression tests.",
    "quota": "Apply live-byte quota and activity tracking across all write and restore paths.",
    "organize": "Preserve tags across transfers and implement filtered search with regression tests.",
}


def _submit(**kwargs: Any) -> Call:
    return Call("submit", {"outputs": {"semantic_artifact": kwargs}})


def _choose(packet: dict[str, Any]) -> tuple[str, str]:
    if not packet["accepted"]:
        return (
            "history",
            "The specification requires restorable state before new constraints can be tested.",
        )
    functions = set(packet["accepted"][-1]["checks"]["acceptance"]["stdout"].split())
    if {"restore", "restore_version"} <= functions and "reserve" not in functions:
        return (
            "quota",
            "Both restore paths exist but the accepted inventory lacks a reservation function. Enforce quota on both.",
        )
    if {"restore", "reserve", "activity"} <= functions and "transfer" not in functions:
        return (
            "organize",
            "The accepted inventory now includes reservation and activity but no transfer operation. Carry metadata across moves and copies.",
        )
    raise ProofError(f"No applicable work for {functions}")


def _script(turn: Conversation, result: dict[str, Any]) -> list[Step]:
    if "Program input:\n" in turn.prompt:
        packet = json.JSONDecoder().raw_decode(turn.prompt.split("Program input:\n", 1)[1])[0]
        print(packet["node"], flush=True)
        aliases = list(packet["sources"])
        if packet["node"] == "inventory":
            return [
                Shell("grep '^def ' main.py"),
                _submit(
                    observations=[
                        "main.py implements file operations without durable versions or trash."
                    ]
                ),
            ]
        if packet["node"] == "audit":
            assert [a["work"]["key"] for a in packet["accepted"]] == list(STAGES)
            assert {"search", "reserve", "transfer", "activity", "restore"} <= set(
                packet["accepted"][-1]["checks"]["acceptance"]["stdout"].split()
            )
            result["accepted"] = packet["accepted"]
            return [
                _submit(
                    verdict="passed",
                    reason="Three reviewed candidates pass the public suite and the accepted inventory contains the required operations.",
                    evidence=aliases,
                    coverage=packet["coverage"],
                )
            ]
        key, reason = _choose(packet)
        before = [a["work"]["key"] for a in packet["accepted"]]
        work = {
            "key": key,
            "objective": STAGES[key],
            "scope": ["main.py", "test_workspace.py"],
            "covers": ["specification"],
            "needs": before[-1:],
        }
        result["decisions"].append(
            dict(
                before=before,
                after=[*before, key],
                observation_ids=[s["record_id"] for s in packet["sources"].values()],
                reason=reason,
                scheduled=work,
            )
        )
        return [_submit(work=work, evidence=aliases, because=reason, finish=key == "organize")]
    print(turn.role, flush=True)
    if turn.role == "verifier":
        return [
            Shell("grep '^def ' main.py"),
            Call(
                "grade",
                {
                    "req_id": "specification",
                    "grade": "A",
                    "grade_reason": "The requested slice and its regression tests are present in the checked candidate.",
                },
            ),
            Call("submit"),
        ]
    keys = [i for i, v in enumerate(STAGES.values(), 1) if v in turn.prompt]
    if not keys:
        raise ProofError(f"Missing objective in worker request {turn.prompt[:600]}")
    directory = ROOT / "tests/fixtures/backend_recovery/solution" / str(keys[-1])
    steps: list[Step] = []
    for name in ("main.py", "test_workspace.py"):
        content = (directory / (name + ".txt")).read_text()
        steps.append(
            Shell(f"cat > {name} <<'END_SCRIPTED_FILE'\n{content.rstrip()}\nEND_SCRIPTED_FILE")
        )
    return [*steps, Call("submit")]


async def _events(client: Any, path: str) -> list[dict[str, Any]]:
    events = []
    start = "0"
    while start != "null":
        page = (
            await client.get(
                path + "/graph/events",
                params={"payload_mode": "full", "limit": 100, "from_position": start},
            )
        ).raise_for_status()
        events.extend(page.json())
        start = page.headers["x-next-position"]
    return events


def _role(turn: Conversation) -> str:
    if "Program input:\n" not in turn.prompt:
        return turn.role
    packet, _ = json.JSONDecoder().raw_decode(turn.prompt.split("Program input:\n", 1)[1])
    node = str(packet["node"])
    return "planner" if node.startswith("plan-") else node


async def _turns(client: Any, path: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turns = []
    for event in events:
        payload = event["payload"]
        if (
            event["event_type"] != "node_state_changed"
            or payload.get("trigger") != "runtime_start_acknowledged"
        ):
            continue
        summary = payload.get("prompt_summary")
        if not summary or summary.get("node_kind") == "check":
            continue
        execution = summary["lease"]["execution_id"]
        trace = (
            (await client.get(f"{path}/graph/executions/{execution}/trace"))
            .raise_for_status()
            .json()
        )
        if trace["delivery"] != "acknowledged" or not trace["turn_id"] or not trace["turn"]:
            raise ProofError(f"missing acknowledged turn for {execution}")
        turns.append(
            {
                "node": trace["node_id"],
                "execution_id": execution,
                "thread_id": trace["thread_id"],
                "turn_id": trace["turn_id"],
                "turn_sha256": trace["turn"]["content_hash"].removeprefix("sha256:"),
            }
        )
    return turns


async def trial(workspace: Path, result: dict[str, Any]) -> None:
    repo = workspace / "repos" / "fixture"
    result["baseline"] = seed_repository(repo)
    routines = workspace / "programs"
    sha = install_program(routines, "feature-delivery")
    model = ScriptedCodexModel(lambda turn: _script(turn, result))
    command = ProgramCommand(argv=[sys.executable, "-B", "-c", INSPECT], timeout_seconds=90)

    def install(app: Any, url: str) -> None:
        app.state.routine_dirs = [(routines, RoutineSource.LOCAL)]
        app.state.global_config.program_commands = {"acceptance": command}
        model.install(app, url)

    args = [
        "create",
        "feature-delivery",
        "--repo",
        "fixture",
        "--branch",
        "main",
        "--agent",
        "codex_server",
        "--qualify",
        "--agent-config-json",
        json.dumps(model.runner_config()),
    ]
    result.update(routine_sha=sha, launch=args, public_check=command.model_dump(mode="json"))
    async with running_graph_app(workspace, install) as client:
        created = await _cli(client, *args)
        assert created["routine_sha"] == sha
        rid = created["id"]
        print("run", rid, flush=True)
        result.update(run_id=rid)
        path = "/api/runs/" + rid
        await _cli(client, "start", rid)
        async with asyncio.timeout(300):
            while True:
                run = (await client.get(path)).raise_for_status().json()
                result["status"] = run["status"]
                if run["status"] in {
                    "completed",
                    "paused",
                    "failed",
                    "cancelled",
                    "finalization_failed",
                }:
                    break
                await asyncio.sleep(0.4)
        events = await _events(client, path)
        result["events"] = dict(Counter(e["event_type"] for e in events))
        result["rejections"] = [
            str(e["payload"])[:800]
            for e in events
            if "rejected" in e["event_type"] or "recovery_requested" in e["event_type"]
        ]
        result["transport"] = {
            "mode": "scripted",
            "model": model.model,
            "scripted": True,
            "prompt_sha256": [digest(c.prompt.encode()) for c in model.conversations],
            "starts": dict(Counter(_role(c) for c in model.conversations)),
        }
        if run["status"] != "completed":
            print(str([list(c.tool_outputs.values())[-1:] for c in model.conversations])[-1600:])
            raise ProofError(
                str(
                    (
                        run["status"],
                        run["last_error"],
                        run["pause_reason"],
                        result["rejections"][-2:],
                    )
                )
            )
        turns = await _turns(client, path, events)
        result["transport"]["turns"] = turns
        result["transport"]["turn_ids"] = [t["turn_id"] for t in turns]
        if len(set(result["transport"]["turn_ids"])) != len(model.conversations) or Counter(
            t["turn_sha256"] for t in turns
        ) != Counter(result["transport"]["prompt_sha256"]):
            raise ProofError("actual turn acknowledgements differ from the loopback conversations")
        branch = (await client.get(path + "/branch-status")).raise_for_status().json()
        result["branch_status"] = branch
        counts = (await client.get(path + "/graph/health")).raise_for_status().json()["counts"]
        runtime = (await client.get(path + "/graph/runtime-health")).raise_for_status().json()
        result["counts"] = counts
        result["leases"] = runtime["lease_counts"]
        owners = runtime["lease_counts"]
        result["owners"] = [k for k in ("active", "suspended", "expired") if owners[k] != 0]
        if runtime["gate_cleanup_issue"] or runtime["semantic_workspace_issues"]:
            result["owners"].append("cleanup")
        scheduler = (await client.get(path + "/graph/scheduler")).raise_for_status().json()
        result["result"] = (await client.get(path + "/graph/result")).raise_for_status().json()
        summary = (await client.get(path + "/evidence-digest")).raise_for_status().json()
        result["metrics"] = summary["metrics"]
        result["command_ms"] = sum(
            c["duration_ms"] for a in result["accepted"] for c in a["checks"].values()
        )
        result["scheduler"] = scheduler["scheduler"]
        result["queued"] = [k for k, v in scheduler["scheduler"].items() if v]
        result["queued"].extend(summary["pending_control_signals"])
        result["outstanding"] = summary["blockers"]
        if (
            counts["failed_nodes"] != 0
            or result["result"]["outstanding_count"] != 0
            or scheduler["truncated"]
        ):
            result["outstanding"].append("failed node or incomplete readback")
        assert result["result"]["content"]["verdict"] == "passed"
        assert branch["merge_disposition"]["status"] == "ready"
        receipt = dict(
            branch=branch["run_branch"], commit=branch["final_commit"], tree=branch["accepted_tree"]
        )
        result["finalization"] = receipt
        assert receipt["tree"] == result["accepted"][-1]["chain"][-1]["tree_sha"]
        assert [d["scheduled"]["key"] for d in result["decisions"]] == [
            a["work"]["key"] for a in result["accepted"]
        ]
        result["files"] = _git(
            ["diff", "--name-only", "main", receipt["commit"]], repo
        ).splitlines()
        if result["owners"] or result["queued"] or result["outstanding"]:
            raise ProofError("unfinished work")
    async with running_graph_app(workspace, install) as client:
        assert (await client.get(path + "/graph/result")).raise_for_status().json() == result[
            "result"
        ]
        result["cold_result"] = True
    result["grade"] = grade_commit(repo, **receipt)


def main() -> None:
    logging.disable(logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result: dict[str, Any] = {
        "mode": "scripted",
        "routine": "feature-delivery",
        "interventions": 0,
        "decisions": [],
        "identity": identity().model_dump(mode="json"),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with args.output.open("x") as out:
        try:
            with TemporaryDirectory(prefix="workspace-delivery-") as folder:
                asyncio.run(trial(Path(folder), result))
        except BaseException as exc:
            result["failure"] = str(exc)[:2048]
            raise
        finally:
            result["wall_seconds"] = round(time.monotonic() - start, 2)
            json.dump(result, out, indent=2)
            print(args.output, result.get("status"), result.get("finalization"))


if __name__ == "__main__":
    main()
