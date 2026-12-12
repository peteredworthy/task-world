"""Accept a complete revision question or stop before its first charged effect."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.graph import build_projection, leases_view
from orchestrator.runners import ExecutionContext, ExecutionResult
from tests.integration import test_graph_sequential_product_path as sequential
from tests.integration.test_graph_decision_unit_product_path import (
    _SingleFindingFactory,
    _OUTPUT,
    _REASON,
)
from tests.integration.test_graph_sequential_product_path import (
    _RecordingFactory,
    _ScriptedAgent,
    _make_joined_harness,
)
from tests.unit.graph_task_unit_harness import unit_routine

canonical_qualification = sequential.canonical_qualification
pytestmark = [pytest.mark.graph_qualification, pytest.mark.slow, pytest.mark.timeout(180)]


class _ReportReview(_RecordingFactory):
    def _build_runner(self, *args: Any, **kwargs: Any) -> Any:
        return _ScriptedAgent(self.perform, self.execution_contexts)

    async def perform(self, context: ExecutionContext, submit: Any, grade: Any) -> ExecutionResult:
        path = Path(context.working_dir) / "result.txt"
        if context.node_kind == "worker":
            if path.exists():
                assert _REASON in context.prompt
            path.write_text("correct" if path.exists() else "draft")
        else:
            if path.read_text() == "draft":
                await grade("REQ-1", "F", _REASON)
            else:
                assert _REASON in context.prompt
                await grade("REQ-1", "A", "The repair was accepted.")
        await submit()
        return ExecutionResult(success=True)


def _starts(events: list[Any], factory: _RecordingFactory, run_id: str, status: str) -> None:
    physical = [ctx.execution_id for ctx in factory.execution_contexts]
    reservations = [
        e.payload["execution_id"] for e in events if e.event_type == "runner_baseline_recorded"
    ]
    assert physical == reservations
    assert physical == [ctx.execution_id for ctx in factory.contexts]
    assert not any(
        lease.state == "active" for lease in leases_view(build_projection(events)).values()
    )
    print(
        json.dumps(
            dict(
                id=run_id,
                status=status,
                starts=len(physical),
                events=len(events),
                executions=physical,
            )
        )
    )


def _refused(events: list[Any], node: str, reason: str) -> None:
    (revision,) = [e for e in events if e.event_type == "task_revision_opened"]
    after = [e for e in events if e.position > revision.position]
    (request,) = [
        e.payload
        for e in after
        if e.event_type == "agent_dispatch_requested" and e.payload["node_id"] == node
    ]
    (failure,) = [
        e.payload
        for e in after
        if e.event_type == "output_record_accepted"
        and e.payload.get("record_type") == "failure_record"
    ]
    assert failure["producer_node_id"] == node
    detail = failure["value"]
    assert detail["error_class"] == "invalid_execution_contract"
    assert detail["execution_id"] == request["execution_id"]
    assert reason in detail["reason"]
    assert not any(
        e.payload.get("node_id") == node
        and (
            e.event_type == "runner_baseline_recorded"
            or e.payload.get("trigger") == "runtime_start_acknowledged"
        )
        for e in after
    )
    print(json.dumps(dict(refused=node, execution=request["execution_id"], cause=reason)))


async def test_report_feedback_reaches_worker_then_refuses_oversized_review_before_start(
    tmp_path: Path,
) -> None:
    factory = _ReportReview()
    h = await _make_joined_harness(tmp_path, None, scenario="report", factory_override=factory)
    try:
        routine = unit_routine(steps=1, checks=())
        routine.steps[0].tasks[0].requirements[0].desc = "r" * 16_000
        created = await h.client.post(
            "/api/runs",
            json={
                "routine_embedded": routine.model_dump(mode="json", by_alias=True),
                "repo_name": "project",
                "branch": "main",
                "agent_runner_type": "codex_server",
                "agent_runner_config": {"model": "gpt-5.6-luna"},
                "config": {"task_units": True, "graph_execution_budget": {"max_runner_starts": 10}},
            },
        )
        assert created.status_code == 201, created.text
        rid = created.json()["id"]
        path = f"/api/runs/{rid}"
        started = await h.client.post(path + "/start")
        assert started.status_code == 202, started.text
        await h.drain_start(rid)
        await h.wait_driver(rid)
        await h.consumer._process_run(rid)
        events = await h.events(rid)
        run = (await h.client.get(path)).raise_for_status().json()
        _starts(events, factory, rid, run["status"])
        contexts = factory.execution_contexts
        assert len(contexts) == 3, run["last_error"]
        assert _REASON in contexts[2].prompt
        assert "r" * 16_000 in contexts[2].prompt
        (receipt,) = [
            e.payload["prompt_summary"]
            for e in events
            if e.payload.get("trigger") == "runtime_start_acknowledged"
            and e.payload["prompt_summary"]["lease"]["execution_id"] == contexts[2].execution_id
        ]
        assert (
            receipt["runner_prompt_sha256"]
            == hashlib.sha256(contexts[2].prompt.encode()).hexdigest()
        )
        assert receipt["revision_feedback"]["omitted_findings"] == 0
        assert receipt["revision_feedback"]["omitted_grades"] == 0
        assert run["status"] == "paused"
        assert "required verifier revision" in run["last_error"]
        _refused(events, "verifier-s-01-t-01", "required verifier revision")
    finally:
        await h.close()


class _LongFinding(_SingleFindingFactory):
    @staticmethod
    def review_core(prompt: str) -> dict[str, Any]:
        answer = _SingleFindingFactory.review_core(prompt)
        for finding in answer["decision"]["findings"]:
            if finding["grade"] == "F":
                finding["reason"] = _REASON.ljust(12000, "r")
        return answer


@pytest.mark.xdist_group("sequential-canonical-qualification")
async def test_oversized_typed_finding_refuses_worker_before_start(
    tmp_path: Path, canonical_qualification: Any
) -> None:
    factory = _LongFinding("unit_revision")
    h = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-unit_revision",
        factory_override=factory,
    )
    try:
        rid = await h.create_and_start(
            acceptance_command=f"grep -qx 'decision-smoke: core' {_OUTPUT}"
        )
        await h.drain_start(rid)
        await h.wait_driver(rid)
        await h.consumer._process_run(rid)
        events = await h.events(rid)
        run = (await h.client.get(f"/api/runs/{rid}")).raise_for_status().json()
        _starts(events, factory, rid, run["status"])
        assert run["status"] == "paused"
        assert "revision findings" in run["last_error"]
        (worker,) = [
            ctx
            for ctx in factory.contexts
            if ctx.node_kind == "worker" and ctx.node_payload.get("declared_batch_id") == "core"
        ]
        assert any(
            _REASON in str(e.payload) for e in events if e.event_type == "output_record_accepted"
        )
        _refused(events, worker.node_id, "revision findings")
    finally:
        await h.close()
