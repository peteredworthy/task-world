"""One frozen preset over CLI projects whose entry points have different shapes."""

from __future__ import annotations
from pathlib import Path
from typing import Any
import json
import csv
import hashlib
import subprocess
import sys

import pytest

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import (
    build_projection,
    input_bindings_for_node_view,
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.runners import ExecutionResult
from tests.integration.git_helpers import _git, _commit_file
from tests.integration.test_backend_program import install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]

CLI = """import json
rows = [['one,two', 'say "hi"']]
print(json.dumps(rows))
"""
EXPORT = """import csv, sys
if '--csv' in sys.argv:
    csv.writer(sys.stdout).writerows(rows)
else:
    print(json.dumps(rows))
"""


class ExportRunner(PresetRunner):
    async def answer(self, context: Any) -> dict[str, Any]:
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        self.packets.append(packet)
        root = Path(context.working_dir)
        key = packet["node"]
        if key == "inventory":
            paths = sorted(p.name for p in root.glob("export*.py"))
            return {"semantic_artifact": {"observations": paths}}
        if key.startswith("inspect-"):
            target = packet["objective"].split()[-1]
            assert "json.dumps" in (root / target).read_text()
            return {"semantic_artifact": {"observations": [target + " uses json.dumps"]}}
        assert "Export every CLI" in packet["specification"]
        if key == "audit":
            return {
                "semantic_artifact": {
                    "verdict": "passed",
                    "reason": "Each CLI preserves JSON and passes CSV checks.",
                    "coverage": packet["coverage"],
                    "evidence": list(packet["sources"]),
                }
            }
        paths = packet["inputs"]["inventory"]["observations"]
        return {
            "semantic_artifact": {
                "because": "The inventory found independent export entry points.",
                "evidence": list(packet["sources"]),
                "finish": True,
                "work": {
                    "key": "export",
                    "objective": "Add CSV alongside JSON.",
                    "scope": paths,
                    "covers": ["specification"],
                    "inspections": [f"Inspect output in {p}" for p in paths],
                },
            }
        }

    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        assert "Export every CLI" in context.prompt
        home = Path(context.working_dir)
        for path in home.glob("export*.py"):
            if context.node_kind == "worker":
                assert path.name + " uses json.dumps" in context.prompt
                path.write_text(CLI.split("print(")[0] + "#" + ("x" * 4400) + "\n" + EXPORT)
            else:
                assert "csv.writer" in path.read_text()
                assert hashlib.sha256(path.read_bytes()).hexdigest() in context.prompt
        if context.node_kind == "verifier":
            await grade("specification", "A", "Confirmed JSON and CSV paths.")
        await submit()
        return ExecutionResult(success=True)


async def test_inventory_drives_new_readers_join_and_cli_output(tmp_path: Path) -> None:
    await _export(tmp_path / "shared", ["export.py"])
    await _export(tmp_path / "separate", ["export_one.py", "export_two.py"])


async def _export(tmp_path: Path, names: list[str]) -> None:
    tmp_path.mkdir()
    runner = ExportRunner(grow=True)
    h = await _make_joined_harness(tmp_path, None, scenario="export", factory_override=runner)
    try:
        for name in names:
            _commit_file(h.repo, name, CLI, "Existing JSON CLI")
        _commit_file(
            h.repo,
            "SPEC.md",
            "Export every CLI as CSV with --csv and preserve JSON by default.",
            "Specification",
        )
        source = tmp_path / "programs"
        sha = install_program(source, "feature-delivery")
        h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        check = "import pathlib; assert all('csv.writer' in p.read_text() for p in pathlib.Path('.').glob('export*.py'))"
        h.app.state.global_config.program_commands = {
            "acceptance": ProgramCommand(argv=[sys.executable, "-B", "-c", check])
        }
        body = dict(
            repo_name="project",
            branch="main",
            routine_id="feature-delivery",
            agent_runner_type="codex_server",
            agent_runner_config={"model": "gpt-5.6-luna"},
        )
        ref = await h.client.post(
            "/api/runs/reliable-plan-qualification",
            json={"interaction_contract": "coding-v1", "launch": body},
        )
        assert ref.status_code == 201, ref.text
        body["reliable_plan_qualification_reference"] = ref.json()["reference"]
        created = await h.client.post("/api/runs", json=body)
        assert created.status_code == 201, created.text
        assert created.json()["routine_sha"] == sha
        rid = created.json()["id"]
        path = f"/api/runs/{rid}"
        assert (await h.client.post(path + "/start")).status_code == 202
        await h.drain_start(rid)
        outcome = await h.wait_driver(rid)
        run = (await h.client.get(path)).json()
        events = await h.events(rid)
        assert run["status"] == "completed", (
            run["last_error"],
            outcome,
            [p["node"] for p in runner.packets],
        )
        projection = build_projection(events)
        _compare_fixed_work(
            events,
            runner.packets[-1]["accepted"][0]["work"],
            h.app.state.global_config.program_commands,
        )
        facts = output_record_payloads_view(projection)
        bindings = input_bindings_for_node_view(projection, "worker-delivery-export")
        readers = [b.record_ids[0] for k, b in bindings.items() if k.startswith("inspection_")]
        assert len(readers) == len(names)
        for record in readers:
            node = node_payload_view(projection, facts[record].producer_node_id)
            assert node and node["access_mode"] == "read_only"
        receipt = (await h.client.get(path + "/branch-status")).raise_for_status().json()
        for name in names:
            cli = _git(["show", receipt["final_commit"] + ":" + name], h.repo)

            def execute(*args: str) -> str:
                return subprocess.check_output(
                    [sys.executable, "-I", "-c", cli, *args], cwd=tmp_path, text=True
                )

            assert (
                json.loads(execute())
                == list(csv.reader(execute("--csv").splitlines()))
                == [["one,two", 'say "hi"']]
            )
        print(
            json.dumps(
                {
                    "id": rid,
                    "cli": names,
                    "readers": readers,
                    "sha": sha,
                    "commit": receipt["final_commit"],
                }
            )
        )
    finally:
        await h.close()


def _compare_fixed_work(
    events: list[Any], work: dict[str, Any], commands: dict[str, ProgramCommand]
) -> None:
    import yaml
    from orchestrator.config import RoutineConfig
    from orchestrator.graph import FakeClock, SequentialIdGenerator, compile_routine
    from tests.integration.test_backend_program import ROUTINES

    data = yaml.safe_load((ROUTINES / "feature-delivery/routine.yaml").read_text())["routine"]
    data["graph"]["work"] = [work]
    fixed = compile_routine(
        RoutineConfig.model_validate(data),
        FakeClock(),
        SequentialIdGenerator(),
        run_id="fixed",
        task_units=True,
        run_config={
            "_program_commands": {k: v.model_dump(mode="json") for k, v in commands.items()},
            "acceptance_command_timeout_seconds": 180,
        },
    )

    def operations(history: list[Any]) -> list[dict[str, Any]]:
        ignored = {"root", "routine-snapshot", "program-inventory", "program-plan-1"}
        return [
            {
                k: v
                for k, v in event.payload.items()
                if k not in {"run_id", "patch_id"} and v is not None
            }
            for event in history
            if event.event_type in ("node_created", "edge_created", "task_unit_declared")
            and event.payload.get("node_id") not in ignored
            and event.payload.get("to_node_id") not in ignored
        ]

    # Compare all inputs, outputs, rights, command definitions and terminal
    # duties. Only the generating plan, run and patch provenance differ.
    targets = operations(fixed)
    assert any(x.get("node_id") == "program-audit" for x in targets)
    assert any(x.get("kind") == "check" for x in targets)
    for index, (actual, expected) in enumerate(zip(operations(events), targets, strict=True)):
        diff = {
            k: (actual.get(k), expected.get(k))
            for k in actual.keys() | expected.keys()
            if actual.get(k) != expected.get(k)
        }
        assert actual == expected, (index, diff)


def test_full_specification_fits_durable_events_or_fails_before_grant() -> None:
    import yaml
    from orchestrator.config import RoutineConfig
    from orchestrator.graph import (
        FakeClock,
        SequentialIdGenerator,
        MAX_EVENT_ENVELOPE_BYTES,
        compile_routine,
        validate_graph_routine,
    )
    from tests.integration.test_backend_program import ROUTINES

    routine = RoutineConfig.model_validate(
        yaml.safe_load((ROUTINES / "feature-delivery/routine.yaml").read_text())["routine"]
    )
    config: dict[str, Any] = {
        "_program_commands": {
            "acceptance": ProgramCommand(argv=[sys.executable, "-V"]).model_dump(mode="json")
        },
        "acceptance_command_timeout_seconds": 180,
        "feature_spec_content": (
            ROUTINES.parent / "docs/graph-approach/complete/big-comparison/spec.md"
        ).read_text(),
    }
    events = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id="workspace",
        task_units=True,
        run_config=config,
    )
    assert max(len(e.model_dump_json().encode()) for e in events) < MAX_EVENT_ENVELOPE_BYTES
    config["feature_spec_content"] = "code\x01" * 3200
    with pytest.raises(ValueError, match="event"):
        validate_graph_routine(routine, task_units=True, run_config=config)
