"""A local pass is insufficient when a public cross-feature observation fails."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import build_projection, program_result, task_units_view
from orchestrator.runners import ExecutionResult
from tests.integration.git_helpers import _commit_file, _git
from tests.integration.test_backend_program import ROUTINES, install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]


class Interaction(PresetRunner):
    def __init__(self, *, parallel: bool) -> None:
        super().__init__(grow=True)
        self.parallel = parallel

    async def answer(self, context: Any) -> dict[str, Any]:
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        self.packets.append(packet)
        if packet["node"] == "inventory":
            return {
                "semantic_artifact": {"observations": ["version and trash restore are separate"]}
            }
        names = [a["work"]["key"] for a in packet["accepted"]]
        sources = list(packet["sources"])
        if packet["node"] == "audit-2":
            assert names == ["version", "trash"]
            return {
                "semantic_artifact": {
                    "verdict": "passed",
                    "reason": "Late result for old tree",
                    "coverage": packet["coverage"],
                    "evidence": sources,
                }
            }
        if packet["node"] in ("audit", "audit-3"):
            assert names == ["version", "trash", "quota"]
            if not self.parallel:
                assert packet["integration"]["passed"] is True
            return {
                "semantic_artifact": {
                    "verdict": "passed",
                    "reason": "Quota now enforced on both restores.",
                    "coverage": packet["coverage"],
                    "evidence": sources,
                }
            }
        if len(names) == 2:
            assert packet["integration"] == {
                "passed": False,
                "reason": "trash bypasses quota",
                "observation": {"status": 413, "trash_entry_preserved": False},
            }
            assert "integration" in sources
        key = ["version", "trash", "quota"][len(names)]
        return {
            "semantic_artifact": {
                "work": {
                    "key": key,
                    "objective": "Implement " + key,
                    "scope": ["version" if not names else "trash"],
                    "covers": ["specification"],
                    "needs": names[-1:],
                },
                "finish": bool(names),
                "because": packet.get("integration", {}).get("reason", "Implement restore."),
                "evidence": sources,
            }
        }

    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        repo = Path(context.working_dir)
        if context.node_kind == "worker":
            if context.node_id.endswith("version"):
                (repo / "version").write_text("quota")
            elif context.node_id.endswith("trash"):
                (repo / "trash").write_text("restore")
            else:
                assert (repo / "version").read_text() == "quota"
                assert (repo / "trash").read_text() in {"restore", "lost-entry"}
                assert "trash bypasses quota" in context.prompt
                assert "trash_entry_preserved" in context.prompt
                failed = next(
                    p["sources"]["integration"]["record_id"]
                    for p in self.packets
                    if p["node"] == "plan-3"
                )
                assert failed in context.prompt
                self.attempts += 1
                (repo / "trash").write_text(
                    "lost-entry" if not self.parallel and self.attempts == 1 else "quota"
                )
        else:
            await grade("specification", "A", "Local restore duty met.")
        await submit()
        return ExecutionResult(success=True)


async def test_public_integration_failure_opens_scoped_repair_then_fresh_audit(
    tmp_path: Path,
) -> None:
    await _integrate(tmp_path, parallel=False)


async def test_late_audit_cannot_close_over_new_work_and_completed_run_seals_growth(
    tmp_path: Path,
) -> None:
    await _integrate(tmp_path, parallel=True)


async def _integrate(tmp_path: Path, *, parallel: bool) -> None:
    runner = Interaction(parallel=parallel)
    h = await _make_joined_harness(tmp_path, None, scenario="cross", factory_override=runner)
    try:
        _commit_file(
            h.repo, "SPEC.md", "Version and trash restore must both enforce quota.", "Goal"
        )
        source = tmp_path / "programs"
        name = "feature-delivery"
        data = yaml.safe_load((ROUTINES / name / "routine.yaml").read_text())
        data["routine"]["graph"]["integration_command"] = "cross"
        if parallel:
            data["routine"]["graph"]["parallel_audit"] = True
        install_program(source, name, yaml.safe_dump(data))
        h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        h.app.state.global_config.program_commands = {
            "acceptance": ProgramCommand(
                argv=[
                    sys.executable,
                    "-B",
                    "-c",
                    "from pathlib import Path; assert Path('version').exists(); assert not Path('trash').exists() or Path('trash').read_text()!='lost-entry', 'HTTP 413 must preserve the trash entry'",
                ]
            ),
            "cross": ProgramCommand(
                argv=[
                    sys.executable,
                    "-B",
                    "-c",
                    "import json,pathlib; ok=pathlib.Path('trash').read_text()==pathlib.Path('version').read_text(); print(json.dumps(dict(passed=ok,reason='ok' if ok else 'trash bypasses quota',observation=dict(status=413,trash_entry_preserved=ok))))",
                ]
            ),
        }
        body = dict(
            repo_name="project",
            branch="main",
            routine_id=name,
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
        rid = created.json()["id"]
        path = f"/api/runs/{rid}"
        assert (await h.client.post(path + "/start")).status_code == 202
        await h.drain_start(rid)
        outcome = await h.wait_driver(rid)
        run = (await h.client.get(path)).json()
        events = await h.events(rid)
        for e in events:
            if "reject" in e.event_type or "recovery" in e.event_type:
                print(e.event_type, str(e.payload)[:450])
        assert run["status"] == "completed", (
            run["last_error"],
            outcome,
            [p["node"] for p in runner.packets],
        )
        projection = build_projection(events)
        units = task_units_view(projection)
        assert sorted(u.unit.revision for u in units.values()) == [1, 1, 1 if parallel else 2]
        result = program_result(projection)
        assert result["content"]["verdict"] == "passed"
        failed = next(p["sources"]["integration"] for p in runner.packets if p["node"] == "plan-3")
        assert result["content"]["reason"] == "Quota now enforced on both restores."
        assert result["outstanding_count"] == 0
        public = await h.client.get(path + "/graph/result")
        assert public.status_code == 200 and public.json() == result
        if parallel:
            assert result["from"] == "audit-3.data"
            assert result["content"]["coverage"] != next(
                p["coverage"] for p in runner.packets if p["node"] == "audit-2"
            )
            _race(events)
            # Use the genuine failing check on A/B and the passing check on A/B/C.
            for count in (2, 3):
                _race(events, failed_review_at=count)
        else:
            assert result["sources"]["integration"]["record_id"] != failed["record_id"]
            (opened,) = [e for e in events if e.event_type == "task_revision_opened"]
            (bad_check,) = [
                e
                for e in events
                if e.event_type == "output_record_accepted"
                and e.payload.get("record_type") == "check_result"
                and e.payload["value"]["status"] == "failed"
            ]
            assert "HTTP 413" in bad_check.payload["value"]["stderr_tail"]
            assert bad_check.payload["record_id"] in opened.payload["source_record_ids"]
            assert "quota" in bad_check.payload["producer_node_id"]
            (observation,) = [
                e
                for e in events
                if e.event_type == "output_record_accepted"
                and e.payload["record_id"] == failed["record_id"]
            ]
            assert observation.payload["value"]["provenance"]["exit_code"] == 0
            assert observation.position < bad_check.position < opened.position
            assert runner.packets[-1]["integration"]["observation"] == {
                "status": 413,
                "trash_entry_preserved": True,
            }
        commit = (await h.client.get(path + "/branch-status")).json()["final_commit"]
        assert (
            _git(["show", commit + ":trash"], h.repo)
            == _git(["show", commit + ":version"], h.repo)
            == "quota"
        )
        print(
            json.dumps(
                {"run_id": rid, "commit": commit, "sources": result["sources"], "failed": failed}
            )
        )
    finally:
        await h.close()


def _race(real: list[Any], *, failed_review_at: int | None = None) -> None:
    """Deliver accepted product observations under the alternate callback order.

    The local driver serializes ownership of one checkout. At the graph boundary
    the two read leases are independent. Replay the actual A/B prefix, start both
    reads and retain the old answer while accepting the failed check and C.
    A negative review is also tried in both orders on each actual candidate.
    """
    from orchestrator.graph import (
        FakeClock,
        SequentialIdGenerator,
        GraphCommandContext,
        apply_command,
        program_packet,
        reduce_event,
        node_states_view,
    )
    from tests.unit.graph_task_unit_harness import durable_event

    count = failed_review_at or 2
    audit = f"program-audit-{count}"
    integration = f"program-integration-{count}"
    plan = f"program-plan-{count + 1}"
    cut = next(
        i
        for i, e in enumerate(real)
        if e.event_type == "lease_granted" and e.payload["node_id"] in (audit, integration)
    )
    events = real[:cut]
    state = build_projection(events)
    ids = SequentialIdGenerator()
    clock = FakeClock()
    clock.advance((events[-1].timestamp - clock.now()).total_seconds())

    def command(name: str, payload: dict[str, Any]) -> list[Any]:
        nonlocal state
        context = GraphCommandContext(
            run_id=events[-1].run_id, current_graph_position=events[-1].position
        )
        emitted = apply_command(state, events, name, payload, context, clock, ids)
        for event in emitted:
            item = durable_event(event, events[-1].position + 1)
            state = reduce_event(state, item, enforce_relationships=True)
            events.append(item)
        return list(emitted)

    def start() -> dict[str, dict[str, Any]]:
        scheduled = command("schedule_tick", {"max_grants": 10, "lease_seconds": 600})
        requests = {}
        for e in scheduled:
            if e.event_type != "lease_granted":
                continue
            lease = e.payload
            name = lease["node_id"]
            request = dict(
                node_id=name,
                lease_id=lease["lease_id"],
                execution_id=lease["execution_id"],
                lease_generation=lease["generation"],
            )
            assert all(
                e.event_type != "command_rejected" for e in command("acknowledge_start", request)
            )
            raw = deepcopy(
                next(
                    item.payload
                    for item in real
                    if item.event_type == "output_record_accepted"
                    and item.payload.get("record_type") == "semantic_artifact"
                    and item.payload["producer_node_id"] == name
                )
            )
            for field in ("run_id", "created_at", "producer_port", "graph_position", "payload"):
                raw.pop(field, None)
            raw["record_id"] = f"semantic-artifact-{lease['execution_id']}-semantic_artifact"
            raw["value"]["provenance"]["execution_id"] = lease["execution_id"]
            raw["value"]["source_record_ids"] = [
                s["record_id"] for s in program_packet(state, name)["sources"].values()
            ]
            requests[name] = dict(
                **request,
                base_snapshot_id=lease["base_snapshot_id"],
                observed_graph_position=events[-1].position,
                idempotency_key=lease["execution_id"],
                payload={"output_records": [raw]},
            )
        return requests

    def accept(request: dict[str, Any]) -> None:
        emitted = command("submit_callback", request)
        assert any(e.event_type == "callback_accepted" for e in emitted), emitted

    pending = start()
    assert set(pending) == {audit, integration}, (pending.keys(), node_states_view(state))
    if failed_review_at:
        # Change only the judgment, preserving the real command and its provenance.
        review = pending[audit]["payload"]["output_records"][0]
        review["value"]["content"].update(
            verdict="failed", reason="Missing restore regression test."
        )
        check = pending[integration]["payload"]["output_records"][0]
        passed = check["value"]["content"]["passed"]
        assert passed is (count == 3)
        prefix = list(events)
        for first, second in ((audit, integration), (integration, audit)):
            events = list(prefix)
            state = build_projection(events)
            accept(pending[first])
            dispatched = None
            if first == integration and not passed:
                assert set(start()) == {plan}
                dispatched = program_packet(state, plan)
            else:
                assert plan not in node_states_view(state)
            accept(pending[second])
            packet = program_packet(state, plan)
            assert packet["sources"]["integration"]["record_id"] == check["record_id"]
            if passed:
                assert packet["failed_audit"]["record_id"] == review["record_id"]
                assert packet["failed_audit"]["reason"] == review["value"]["content"]["reason"]
            else:
                assert "failed_audit" not in packet and "failed_audit" not in packet["sources"]
                if dispatched is not None:
                    assert packet == dispatched
            assert sum(e.event_type == "graph_patch_accepted" for e in events[len(prefix) :]) == 1
            assert build_projection(events) == state
            with pytest.raises(ValueError):
                program_result(state)
        return
    before = program_packet(state, audit)
    accept(pending[integration])
    assert program_packet(state, audit) == before
    proposal = start()[plan]
    assert program_packet(state, plan)["integration"]["observation"] == {
        "status": 413,
        "trash_entry_preserved": False,
    }
    original = node_states_view(state)
    bad_work = [
        {"key": "version"},
        {"scope": ["../outside"]},
        {"needs": []},
        {"needs": ["quota"]},
        {"needs": ["nonexistent"]},
        {"needs": ["version", "trash"]},
        {"checks": ["other"]},
        {"covers": ["invented"]},
    ]
    for index, change in enumerate([*bad_work, {}, {}]):
        invalid = deepcopy(proposal)
        invalid["idempotency_key"] = f"reject-{index}"
        content = invalid["payload"]["output_records"][0]["value"]["content"]
        if change:
            content["work"].update(change)
        else:
            content["evidence"] = [] if index == len(bad_work) else ["invented"]
        refused = command("submit_callback", invalid)
        assert [e.event_type for e in refused] == ["callback_rejected_conflict"], refused
        assert node_states_view(state) == original
    accept(proposal)
    assert "worker-delivery-quota" in node_states_view(state)
    accept(pending[audit])
    assert node_states_view(state)[audit] == "completed"
    with pytest.raises(ValueError):
        program_result(state)
    assert build_projection(events) == state
    assert len(task_units_view(state)) == 3
    assert sum(e.event_type == "graph_patch_accepted" for e in events) == 4
    # A delayed amended answer after closure has no live authority.
    events = list(real)
    state = build_projection(events)
    stale = command("submit_callback", proposal)
    assert [e.event_type for e in stale] == ["callback_rejected_stale"], stale
    assert program_result(build_projection(events)) == program_result(build_projection(real))
