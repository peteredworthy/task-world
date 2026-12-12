"""Named coding programs keep the exact failed and accepted mechanical proof."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import (
    build_projection,
    node_payload_view,
    output_record_payloads_view,
    program_result,
    program_task_packet,
)
from orchestrator.runners import ExecutionResult
from tests.integration.git_helpers import _commit_file
from tests.integration.test_backend_program import ROUTINES, install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]

_COMMAND = """import sys
from pathlib import Path
print(sys.argv[1])
if sys.argv[1] == 'require-final':
    assert Path('dependent.txt').read_text() == 'dependent-ok\\n'
"""


async def launch(
    h: Any,
    root: Path,
    name: str,
    routine: dict[str, Any],
    commands: dict[str, ProgramCommand],
) -> str:
    source = root / "programs"
    sha = install_program(source, name, yaml.safe_dump(routine, sort_keys=False))
    h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
    h.app.state.global_config.program_commands = commands
    body = dict(
        repo_name="project",
        branch="main",
        routine_id=name,
        agent_runner_type="codex_server",
        agent_runner_config={"model": "gpt-5.6-luna"},
    )
    grant = await h.client.post(
        "/api/runs/reliable-plan-qualification",
        json={"interaction_contract": "coding-v1", "launch": body},
    )
    assert grant.status_code == 201, grant.text
    body["reliable_plan_qualification_reference"] = grant.json()["reference"]
    created = await h.client.post("/api/runs", json=body)
    assert created.status_code == 201, created.text
    assert created.json()["routine_sha"] == sha
    rid = created.json()["id"]
    path = f"/api/runs/{rid}"
    assert (await h.client.post(path + "/start")).status_code == 202
    await h.drain_start(rid)
    await h.wait_driver(rid)
    return rid


class _Dependent(PresetRunner):
    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        checkout = Path(context.working_dir)
        if context.node_kind == "worker":
            if "dependent" in context.node_id:
                assert (checkout / "base.txt").read_text() == "base-ok\n"
                self.attempts += 1
                value = ("wrong", "almost", "dependent-ok")[self.attempts - 1]
                (checkout / "dependent.txt").write_text(value + "\n")
            else:
                (checkout / "base.txt").write_text("base-ok\n")
        else:
            for req in reversed(context.requirements):
                key = req.partition(":")[0]
                if key == "dependent" and self.attempts == 1:
                    await grade(key, "F", "REV-1 fails the dependent requirement")
                elif key == "style" and self.attempts in {1, 3}:
                    await grade(key, "B", "STYLE-PASSED the expected threshold")
                else:
                    await grade(key, "A", "Accepted")
        await submit()
        return ExecutionResult(success=True)


async def test_dependent_repair_keeps_check_only_failure_for_both_roles_and_every_link(
    tmp_path: Path,
) -> None:
    name = "feature-delivery-fixed"
    routine = yaml.safe_load((ROUTINES / name / "routine.yaml").read_text())
    graph = routine["routine"]["graph"]
    graph["requirements"]["other"] = graph["requirements"]["dependent"]
    graph["requirements"]["style"] = "The dependent file is legible."
    graph["expected"] = ["style"]
    graph["work"][1]["covers"].extend(["other", "style"])
    graph["checks"] = ["smoke", "acceptance"]
    runner = _Dependent()
    h = await _make_joined_harness(tmp_path, None, scenario="coding", factory_override=runner)
    try:
        commands = {
            key: ProgramCommand(argv=[sys.executable, "-c", _COMMAND, mode])
            for key, mode in (
                ("base-check", "base"),
                ("smoke", "probe"),
                ("acceptance", "require-final"),
            )
        }
        rid = await launch(h, tmp_path, name, routine, commands)
        path = f"/api/runs/{rid}"
        run = (await h.client.get(path)).json()
        events = await h.events(rid)
        projection = build_projection(events)
        records = output_record_payloads_view(projection)
        failed = sorted(
            [
                v
                for v in records.values()
                if v.record_type == "check_result" and v.value.status == "failed"
            ],
            key=lambda r: r.graph_position or 0,
        )
        print(
            rid,
            run["status"],
            run.get("last_error"),
            [c.node_id for c in runner.execution_contexts],
            [r.record_id for r in failed],
        )
        assert run["status"] == "completed", (run.get("last_error"), run.get("pause_reason"))
        assert len(failed) == 2
        for role in ("worker", "verifier"):
            _, repair, checked = [
                c
                for c in runner.execution_contexts
                if c.node_kind == role and "dependent" in c.node_id
            ]
            assert "REV-1" in repair.prompt
            assert "STYLE-PASSED" not in repair.prompt
            assert failed[0].record_id in repair.prompt, role
            assert failed[1].record_id in checked.prompt, role
            assert "REV-1" not in checked.prompt
            assert failed[0].record_id not in checked.prompt
        audit = runner.packets[-1]
        first, second = audit["accepted"]
        assert set(second["checks"]) == {"smoke", "acceptance"}
        assert len(first["chain"]) == 1 and len(second["chain"]) == 3
        last = first["chain"][0]
        openings = [e for e in events if e.event_type == "task_revision_opened"]
        for i, link in enumerate(second["chain"]):
            assert link["base_snapshot_id"] == last["snapshot_id"]
            if i:
                assert link["revision_opened_position"] == openings[i - 1].position
                assert (
                    link["revision_source_record_ids"]
                    == openings[i - 1].payload["source_record_ids"]
                )
            last = link
        assert program_result(projection) == (await h.client.get(path + "/graph/result")).json()
        # Retain the original port and replay a different check over the same
        # candidate. The verifier must not start with that input.
        verifier = "verifier-delivery-dependent"
        substituted = second["checks"]["smoke"]["record_id"]
        bound = next(
            e
            for e in reversed(events)
            if e.event_type == "input_bound"
            and e.payload["to_node_id"] == verifier
            and e.payload["to_port"] == "check_result_1"
        )
        mismatch = bound.model_copy(
            update={
                "payload": {
                    **bound.payload,
                    "record_ids": [substituted],
                    "record_bound_positions": {substituted: records[substituted].graph_position},
                }
            }
        )
        broken = build_projection([mismatch if e is bound else e for e in events])
        with pytest.raises(ValueError, match="check_result_1"):
            program_task_packet(broken, verifier)
        with pytest.raises(ValueError, match="check_result_1"):
            program_result(broken)
        for event in [
            *openings,
            *(
                e
                for e in events
                if e.event_type == "lease_granted"
                and e.payload["node_id"] == "worker-delivery-dependent"
            ),
        ]:
            replaced = event.model_copy(
                update={"payload": {**event.payload, "base_snapshot_id": "foreign"}}
            )
            with pytest.raises(ValueError, match="handoff"):
                program_result(build_projection([replaced if e is event else e for e in events]))
        missing = second["chain"][1]["file_state_record_id"]
        with pytest.raises(ValueError, match="handoff"):
            program_result(
                build_projection([e for e in events if e.payload.get("record_id") != missing])
            )
        print(json.dumps({"id": rid, "chain": second["chain"], "coverage": audit["coverage"]}))
    finally:
        await h.close()


_SPEC = ROUTINES.parent / "docs/graph-approach/complete/big-comparison/spec.md"
_GOOD = b"#" * 5000 + b"\nquota = 1024\n"
_BAD = b"#" * 5000 + b"\nquota = -1\n"


class _Amend(PresetRunner):
    async def answer(self, context: Any) -> dict[str, Any]:
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        self.packets.append(packet)
        if packet["node"] == "inventory":
            return {"semantic_artifact": {"observations": ["Quota is absent."]}}
        if packet["node"] == "audit":
            assert (Path(context.working_dir) / "quota.py").read_bytes() == _GOOD
            return {
                "semantic_artifact": {
                    "verdict": "passed",
                    "reason": "The quota file passes its declared probe.",
                    "coverage": packet["coverage"],
                    "evidence": list(packet["sources"]),
                }
            }
        amend = bool(packet["accepted"])
        return {
            "semantic_artifact": {
                "because": "The accepted base needs quota enforcement."
                if amend
                else "Create base.",
                "evidence": list(packet["sources"]),
                "finish": amend,
                "work": {
                    "key": "quota" if amend else "base",
                    "objective": "Set a nonnegative quota." if amend else "Write the base file.",
                    "scope": ["quota.py" if amend else "base.txt"],
                    "covers": packet["remaining"] if amend else ["base"],
                    "needs": ["base"] if amend else [],
                },
            }
        }

    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        root = Path(context.working_dir)
        if "quota" not in context.node_id:
            if context.node_kind == "worker":
                (root / "base.txt").write_text("base\n")
            else:
                await grade("base", "A", "Base exists.")
        elif context.node_kind == "worker":
            self.attempts += 1
            if self.attempts > 1:
                assert "quota.py offset 5001" in context.prompt
            (root / "quota.py").write_bytes(_BAD if self.attempts == 1 else _GOOD)
        else:
            data = (root / "quota.py").read_bytes()
            assert hashlib.sha256(data).hexdigest() in context.prompt
            assert data == (_BAD if self.attempts == 1 else _GOOD)
            for req in reversed(context.requirements):
                key = req.partition(":")[0]
                if key == "quota" and data[5001:] == b"quota = -1\n":
                    await grade(key, "F", "quota.py offset 5001 has a negative quota")
                else:
                    await grade(key, "A", "Confirmed.")
        await submit()
        return ExecutionResult(success=True)


def _routine() -> dict[str, Any]:
    return yaml.safe_load((ROUTINES / "feature-delivery/routine.yaml").read_text())


async def test_changed_approved_argument_and_amended_grade_count_reach_audit(
    tmp_path: Path,
) -> None:
    before = await _amend(tmp_path / "before", key="old-check")
    after = await _amend(tmp_path / "after", key="new-check")
    assert before["argv"][:-1] == after["argv"][:-1]
    assert before["argv"][-1] != after["argv"][-1]
    assert before["record_id"] != after["record_id"]


async def test_separate_same_text_duty_adds_exactly_one_amendment_grade(tmp_path: Path) -> None:
    await _amend(tmp_path / "authored", key="new-check", extra=True)


async def _amend(tmp_path: Path, *, key: str, extra: bool = False) -> dict[str, Any]:
    tmp_path.mkdir()
    routine = _routine()
    graph = routine["routine"]["graph"]
    duties = {
        "quota": "Set a nonnegative quota.",
        "file": "Use quota.py.",
        "base_stable": "Preserve the base.",
    }
    if extra:
        duties["separate"] = duties["quota"]
    graph["requirements"] = {"base": "Write the base.", **duties}
    graph["checks"] = [key]
    commands = {
        name: ProgramCommand(argv=[sys.executable, "-c", _COMMAND, mode])
        for name, mode in (("old-check", "first"), ("new-check", "second"))
    }
    invocation = commands[key].argv
    runner = _Amend(grow=True)
    h = await _make_joined_harness(tmp_path, None, scenario="coding", factory_override=runner)
    try:
        _commit_file(h.repo, "SPEC.md", _SPEC.read_text(), "Full spec")
        (h.repo / "quota.py").write_bytes(_GOOD)
        rid = await launch(h, tmp_path, "feature-delivery", routine, commands)
        path = f"/api/runs/{rid}"
        run = (await h.client.get(path)).json()
        events = await h.events(rid)
        print(rid, run["status"], run["last_error"], [c.node_id for c in runner.execution_contexts])
        assert run["status"] == "completed", (run["last_error"], run["pause_reason"])
        assert (h.repo / "quota.py").read_bytes() == _GOOD
        replay = build_projection(events)
        records = output_record_payloads_view(replay)
        checks = [r for r in records.values() if r.record_type == "check_result"]
        assert len(checks) == 3
        for check in checks:
            node = node_payload_view(replay, check.producer_node_id)
            assert node and node["command_definition"]["argv"] == invocation
            assert check.value.command["argv"] == invocation
            assert check.value.stdout_tail.strip() == invocation[-1]
        for c in runner.execution_contexts:
            if c.node_kind != "verifier" or "quota" not in c.node_id:
                continue
            packet = json.JSONDecoder().raw_decode(
                c.prompt.split("Assigned work and mandatory evidence:\n", 1)[1]
            )[0]
            assert packet["specification"] == _SPEC.read_text()
            assert packet["checks"] == {key: invocation}
            assert packet["current_checks"][key]["stdout"].strip() == invocation[-1]
            assert len(c.requirements) == len(duties)
        reviews = sorted(
            [
                r
                for r in records.values()
                if r.record_type == "verification_report" and "quota" in r.producer_node_id
            ],
            key=lambda r: r.graph_position or 0,
        )
        assert [r.outcome for r in reviews] == ["failed", "passed"]
        for report in reviews:
            assert sorted(g.requirement_id for g in report.value.grades) == sorted(duties)
        audit = runner.packets[-1]
        proof = audit["accepted"][-1]["checks"][key]
        assert proof["argv"] == invocation
        assert proof["stdout"].strip() == invocation[-1]
        result = (await h.client.get(path + "/graph/result")).json()
        assert result == program_result(replay)
        assert result["outstanding_count"] == 0
        # An old command result cannot establish coverage. Keep the command
        # name in the text so a prose-only comparison would still accept it.
        receipt = next(e for e in events if e.payload.get("record_id") == proof["record_id"])
        payload = json.loads(json.dumps(receipt.payload))
        payload["value"]["command"]["argv"][-1] = "stale"
        changed = receipt.model_copy(update={"payload": payload})
        with pytest.raises(ValueError, match="check|invocation"):
            program_result(build_projection([changed if e is receipt else e for e in events]))
        print(
            json.dumps(
                {"id": rid, "grades": list(duties), "check": proof, "coverage": audit["coverage"]}
            )
        )
        return proof
    finally:
        await h.close()


async def test_unrenderable_mandatory_program_input_spends_no_start(tmp_path: Path) -> None:
    runner = _Amend(grow=True)
    h = await _make_joined_harness(tmp_path, None, scenario="coding", factory_override=runner)
    try:
        # 6,500 UTF-8 bytes, but 39,000 characters as a required JSON section.
        _commit_file(h.repo, "SPEC.md", "\x7f" * 6500, "Over-limit rendered evidence")
        rid = await launch(
            h,
            tmp_path,
            "feature-delivery",
            _routine(),
            {"acceptance": ProgramCommand(argv=["/usr/bin/true"])},
        )
        run = (await h.client.get(f"/api/runs/{rid}")).json()
        events = await h.events(rid)
        print(rid, run["status"], run["last_error"], run["pause_reason"])
        assert not runner.execution_contexts
        assert not [e for e in events if e.payload.get("trigger") == "runtime_start_acknowledged"]
        assert "required program input" in str(run["last_error"])
    finally:
        await h.close()
