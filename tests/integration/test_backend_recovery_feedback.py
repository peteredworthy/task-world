"""Accept a complete revision question or stop before its first charged effect."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from orchestrator.graph import EventEnvelope, leases_view
from orchestrator.runners import ExecutionContext, ExecutionResult
from tests.integration.git_helpers import _init_repo
from tests.integration.graph_resumed_run import ResumedRun, capture_snapshot, resumed_run
from tests.integration.test_graph_sequential_product_path import _RecordingFactory, _ScriptedAgent
from tests.unit.decision_plan_harness import DecisionRun, planned_batch
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    member_delivery_payload,
    rejections,
    unit_routine,
)

pytestmark = pytest.mark.graph_qualification

_REASON = "Probe A17 found the missing core contribution."


class _ReportReview(_RecordingFactory):
    def _build_runner(self, *args: Any, **kwargs: Any) -> Any:
        return _ScriptedAgent(self.perform, self.execution_contexts)

    async def perform(self, context: ExecutionContext, submit: Any, grade: Any) -> ExecutionResult:
        assert context.node_kind == "worker", "the oversized review must not start"
        path = Path(context.working_dir) / "result.txt"
        assert path.read_text() == "draft"
        path.write_text("correct")
        await submit()
        return ExecutionResult(success=True)


async def _assert_refused_before_start(
    resumed: ResumedRun, seeded: int, node: str, reason: str
) -> list[EventEnvelope]:
    """The node's one dispatch ended the run without a charged start."""
    events = (await resumed.events())[seeded:]
    (request,) = [
        e.payload
        for e in events
        if e.event_type == "agent_dispatch_requested" and e.payload["node_id"] == node
    ]
    (failure,) = [
        e.payload
        for e in events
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
        for e in events
    )
    assert not any(
        lease.state == "active" for lease in leases_view(await resumed.projection()).values()
    )
    public = await resumed.lifecycle()
    assert public.status == "paused"
    assert reason in (public.last_error or "")
    return events


async def test_report_feedback_reaches_worker_then_refuses_oversized_review_before_start(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    capture_snapshot(repo, "run-baseline")
    routine = unit_routine(steps=1, checks=())
    routine.steps[0].tasks[0].requirements[0].desc = "r" * 16_000
    run = UnitRun(routine).start()
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    (repo / "result.txt").write_text("draft")
    draft = capture_snapshot(repo, "draft")
    for node_id in (worker, verifier):
        assert run.tick(base_snapshot_id="run-baseline") == [node_id]
        payload = member_delivery_payload(
            run.projection,
            node_id,
            run.leases.pop(node_id),
            verdict="fail" if node_id == verifier else "pass",
            sequence=1,
            observed_graph_position=len(run.events) - 1,
        )
        records = payload["payload"]["output_records"]
        if node_id == worker:
            records[1]["snapshot_id"] = draft.id
            records[1]["git"] = {
                "ref": draft.ref,
                "commit_sha": draft.commit_sha,
                "tree_sha": draft.tree_sha,
            }
        else:
            records[0]["value"]["grades"][0]["reason"] = _REASON
        assert not rejections(run.command("submit_callback", payload))

    factory = _ReportReview()
    async with resumed_run(run, tmp_path, repo, factory) as resumed:
        assert not (await resumed.drive()).completed
        events = await _assert_refused_before_start(
            resumed, len(run.events), verifier, "required verifier revision"
        )
    (context,) = factory.execution_contexts
    assert _REASON in context.prompt
    assert "r" * 16_000 in context.prompt
    (receipt,) = [
        e.payload["prompt_summary"]
        for e in events
        if e.payload.get("trigger") == "runtime_start_acknowledged"
    ]
    assert receipt["lease"]["execution_id"] == context.execution_id
    assert receipt["runner_prompt_sha256"] == hashlib.sha256(context.prompt.encode()).hexdigest()
    assert receipt["revision_feedback"]["omitted_findings"] == 0
    assert receipt["revision_feedback"]["omitted_grades"] == 0


async def test_oversized_typed_finding_refuses_worker_before_start(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    run = DecisionRun(baseline=capture_snapshot(repo, "run-baseline")).start().plan(planned_batch())
    run.release_batch()
    worker = run.node("effectful_batch", "worker")
    (repo / "result.txt").write_text("draft")
    run.work(worker, candidate=capture_snapshot(repo, "draft"))
    run.check(run.node("effectful_batch", "check"))
    run.verify(run.node("effectful_batch", "verifier"), "F", _REASON.ljust(12000, "r"))

    factory = _RecordingFactory()
    async with resumed_run(run, tmp_path, repo, factory) as resumed:
        assert not (await resumed.drive()).completed
        await _assert_refused_before_start(resumed, len(run.events), worker, "revision findings")
    assert factory.execution_contexts == []
