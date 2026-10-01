"""Current work owns action-state failure readback; history remains inspectable."""

from pathlib import Path
import pytest
from httpx import AsyncClient, ASGITransport
from orchestrator.graph import task_region_id
from orchestrator.api import create_app
from orchestrator.db import create_engine, init_db, RunModel
from orchestrator.graph_runtime import GraphEventStore, GraphController
from tests.integration.test_graph_api import (
    FakeClock,
    _RunSeedIdGenerator,
    _save_manual_graph_run,
    _event,
    _verification_report_accepted,
    _routine,
)


async def _assert_current_execution_owns_failure(
    tmp_path: Path,
    case: str,
    current_exhaustion: bool,
    old_report: str | None = None,
    old_node: str = "z-old-verifier",
    late_output_kind: str | None = None,
) -> None:
    root = tmp_path
    engine = create_engine(str(root / "test.db"))
    await init_db(engine)
    app = create_app(
        db_path=str(root / "test.db"),
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=root,
        routine_dirs=[],
    )
    run = "failure-owner-" + case + str(current_exhaustion)
    await _save_manual_graph_run(app, run)
    async with app.state.session_factory() as metadata_session:
        row = await metadata_session.get(RunModel, run)
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        await metadata_session.commit()
    region = task_region_id("step-1", "task-1")
    candidate = "candidate-" + case
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {
                "node_id": "worker",
                "kind": "worker",
                "role": "builder",
                "state": "running" if case == "active" else "completed",
                "task_region_id": region,
                "step_id": "step-1",
                "task_id": "task-1",
                "attempt_number": 2,
                "max_attempts": 3,
            },
        ),
    ]
    if case == "active":
        events.append(
            _event(
                "lease_granted",
                {
                    "node_id": "worker",
                    "lease_id": "lease-active",
                    "generation": 1,
                    "execution_id": "exec-active",
                },
            )
        )
    elif case == "exhausted":
        events.append(
            _event(
                "node_state_changed",
                {
                    "node_id": "worker",
                    "new_state": "failed",
                    "reason": "max_attempts_exhausted",
                    "attempt_number": 3,
                },
            )
        )
    else:
        events.append(
            _event(
                "output_record_accepted",
                {
                    "record_id": candidate,
                    "record_kind": "output",
                    "record_type": "candidate",
                    "producer_node_id": "worker",
                    "port": "candidate",
                    "schema": "ImplementationCandidate",
                    "candidate_id": candidate,
                    "task_region_id": region,
                    "attempt_number": 2,
                    "value": {"summary": "canonical historical candidate"},
                },
            )
        )
        if case == "needs_revision":
            events.extend(
                [
                    _event(
                        "node_created",
                        {
                            "node_id": "verifier",
                            "kind": "verifier",
                            "role": "verifier",
                            "state": "completed",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": 2,
                        },
                    ),
                    _verification_report_accepted(
                        node_id="verifier",
                        candidate_id=candidate,
                        record_id="report",
                        outcome="failed",
                        value={
                            "outcome": "failed",
                            "reason": "Independent verifier requires revision",
                            "grades": [
                                {
                                    "requirement_id": "req-1",
                                    "grade": "C",
                                    "reason": "Independent requirement remains unmet",
                                }
                            ],
                        },
                    ),
                    _event(
                        "verification_failed",
                        {
                            "verifier_node_id": "verifier",
                            "candidate_id": candidate,
                            "task_region_id": region,
                            "record_id": "report",
                            "value": {
                                "outcome": "failed",
                                "reason": "Independent verifier requires revision",
                                "grades": [
                                    {
                                        "requirement_id": "req-1",
                                        "grade": "C",
                                        "reason": "Independent requirement remains unmet",
                                    }
                                ],
                            },
                        },
                    ),
                ]
            )
        elif case == "blocked_invalid_test":
            events.append(
                _event(
                    "oversight_decision_recorded",
                    {
                        "node_id": "oversight",
                        "decision": "invalid_test_accepted",
                        "task_region_id": region,
                        "candidate_id": candidate,
                        "appeal_type": "invalid_test",
                    },
                )
            )
        else:
            events.extend(
                [
                    _event(
                        "node_created",
                        {
                            "node_id": "check",
                            "kind": "check",
                            "role": "invariant_gate",
                            "state": "completed",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                        },
                    ),
                    _event(
                        "output_record_accepted",
                        {
                            "record_id": "check-result",
                            "record_kind": "output",
                            "record_type": "check_result",
                            "producer_node_id": "check",
                            "port": "check_result",
                            "schema": "CheckResult",
                            "task_region_id": region,
                            "candidate_id": candidate,
                            "attempt_number": 2,
                            "value": {
                                "status": "failed",
                                "classification": "tool_unavailable",
                                "command_id": "check",
                                "command_text": "check",
                                "command": {"cmd": "check"},
                                "worktree_path": ".",
                                "base_snapshot_id": "S0",
                                "execution_id": "exec-check",
                                "exit_code": 127,
                                "duration_ms": 1,
                                "stdout_tail": "",
                                "stderr_tail": "not found",
                                "stdout_truncated": False,
                                "stderr_truncated": False,
                                "timeout_seconds": 60,
                                "environment_policy": {},
                            },
                        },
                    ),
                ]
            )
    async with app.state.session_factory() as s:
        store = GraphEventStore(s)
        await store.append_events(
            run,
            0,
            [
                _event("run_lifecycle_changed", {"to_state": "active"}),
                _event(
                    "node_created",
                    {
                        "node_id": "old-exhausted",
                        "kind": "worker",
                        "role": "builder",
                        "state": "running",
                        "task_region_id": region,
                        "attempt_number": 1,
                        "max_attempts": 1,
                        "step_id": "step-1",
                        "task_id": "task-1",
                    },
                ),
                _event(
                    "lease_granted",
                    {
                        "node_id": "old-exhausted",
                        "lease_id": "old-lease",
                        "generation": 1,
                        "execution_id": "old-exec",
                    },
                ),
            ],
        )
        await s.commit()
        pos = await store.current_position(run)
    controller = GraphController(
        app.state.session_factory, FakeClock(), _RunSeedIdGenerator(run), auto_dispatch=False
    )
    produced = await controller.handle_command(
        run,
        pos,
        "agent_died",
        {
            "lease_id": "old-lease",
            "execution_id": "old-exec",
            "reason": "historical infrastructure failure",
        },
    )
    assert not any(e.event_type == "command_rejected" for e in produced.events)
    async with app.state.session_factory() as s:
        store = GraphEventStore(s)
        if old_report is not None:
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "node_created",
                        {
                            "node_id": "old-worker",
                            "kind": "worker",
                            "state": "completed",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": 1,
                            "max_attempts": 3,
                        },
                    ),
                    _event(
                        "output_record_accepted",
                        {
                            "record_id": "old-candidate",
                            "record_kind": "output",
                            "record_type": "candidate",
                            "producer_node_id": "old-worker",
                            "port": "candidate",
                            "schema": "ImplementationCandidate",
                            "candidate_id": "old-candidate",
                            "task_region_id": region,
                            "attempt_number": 1,
                            "value": {"summary": "previous candidate"},
                        },
                    ),
                    _event(
                        "node_created",
                        {
                            "node_id": old_node,
                            "kind": "verifier",
                            "state": "completed",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": 2,
                        },
                    ),
                    _verification_report_accepted(
                        node_id=old_node,
                        candidate_id="old-candidate",
                        record_id="old-report",
                        outcome=old_report,
                        value={
                            "outcome": old_report,
                            "reason": "obsolete report reason",
                            "grades": [
                                {
                                    "requirement_id": "req-1",
                                    "grade": "A" if old_report == "passed" else "F",
                                    "reason": "obsolete requirement reason",
                                }
                            ],
                        },
                    ),
                    _event(
                        "verification_" + old_report,
                        {
                            "verifier_node_id": old_node,
                            "candidate_id": "old-candidate",
                            "task_region_id": region,
                            "record_id": "old-report",
                            "value": {"outcome": old_report},
                        },
                    ),
                ],
            )
        await store.append_events(run, await store.current_position(run), events[1:])
        await s.commit()
    if current_exhaustion:
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "node_created",
                        {
                            "node_id": "current-retry",
                            "kind": "worker",
                            "state": "running",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": 3,
                            "max_attempts": 3,
                        },
                    ),
                    _event(
                        "lease_granted",
                        {
                            "node_id": "current-retry",
                            "lease_id": "current-lease",
                            "generation": 1,
                            "execution_id": "current-exec",
                        },
                    ),
                    _event(
                        "node_created",
                        {
                            "node_id": "planned-verifier",
                            "kind": "verifier",
                            "state": "planned",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": 3,
                        },
                    ),
                ],
            )
            await s.commit()
            pos = await store.current_position(run)
        exhausted = await controller.handle_command(
            run,
            pos,
            "agent_died",
            {
                "lease_id": "current-lease",
                "execution_id": "current-exec",
                "reason": "current infrastructure failure",
            },
        )
        assert any(e.payload.get("trigger") == "max_attempts_exhausted" for e in exhausted.events)
    # Late unrelated activity does not turn the historical work into current work.
    async with app.state.session_factory() as s:
        store = GraphEventStore(s)
        if late_output_kind is not None:
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "output_record_accepted",
                        {
                            "record_id": "late-old-record",
                            "record_kind": "output",
                            "record_type": late_output_kind,
                            "producer_node_id": "old-exhausted",
                            "port": "diagnostic"
                            if late_output_kind == "fan_out_inputs"
                            else "analysis_summary",
                            "schema": "Diagnostic"
                            if late_output_kind == "fan_out_inputs"
                            else "AnalysisSummary",
                            **(
                                {"task_region_id": region, "attempt_number": 1}
                                if late_output_kind == "fan_out_inputs"
                                else {}
                            ),
                            "value": {"summary": "late old execution evidence"}
                            if late_output_kind == "fan_out_inputs"
                            else {
                                "summary": "late old execution evidence",
                                "source_record_ids": [],
                                "lossy": False,
                                "omitted_details": [],
                            },
                        },
                    )
                ],
            )
        await store.append_events(
            run,
            await store.current_position(run),
            [
                _event(
                    "node_usage_recorded",
                    {
                        "node_id": "old-exhausted",
                        "node_kind": "worker",
                        "execution_id": "old-exec",
                        "usage_count": 1,
                        "usage_key": "old-exec:0",
                        "model": "scripted",
                        "usage_index": 0,
                        "num_actions": 1,
                        "latency_ms": 1,
                    },
                )
            ],
        )
        await s.commit()
    async with app.state.session_factory() as s:
        store = GraphEventStore(s)
        await store.rebuild_read_models(run)
        await store.rebuild_archival_views(run)
        await s.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/runs/" + run)
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.rebuild_read_models(run)
            await store.rebuild_archival_views(run)
            await s.commit()
        replay = await client.get("/api/runs/" + run)
        equal = response.json()["steps"] == replay.json()["steps"]
        assert response.status_code == 200
        assert equal
        task = response.json()["steps"][0]["tasks"][0]
        assert task["graph_progress_available"] is True
        assert task["graph_state"] == ("in_progress" if case == "active" else case)
        assert task["graph_disposition"] == ("retry_exhausted" if current_exhaustion else None)
        assert "historical infrastructure failure" not in task["graph_blockers"]
        assert task["graph_node_states"]["old-exhausted"] == "failed"
        if current_exhaustion:
            assert "current infrastructure failure" in task["graph_blockers"]
            assert (task["current_attempt"], task["max_attempts"]) == (3, 3)
            assert task["graph_node_states"]["planned-verifier"] == "planned"
        else:
            assert (task["current_attempt"], task["max_attempts"]) == (2, 3)
        if old_report is not None:
            assert "obsolete report reason" not in task["graph_blockers"]
            assert "obsolete requirement reason" not in task["graph_blockers"]
            if case == "needs_revision":
                assert task["grade_summary"][0]["grade"] == "C"
                assert task["attempts_summary"][1]["outcome"] == "failed"
            else:
                assert task["grade_summary"][0]["grade"] is None
                assert task["attempts_summary"][1]["outcome"] is None
            detail = await client.get(f"/api/runs/{run}/graph/nodes/{old_node}")
            assert detail.status_code == 200
            assert "old-report" in detail.text
        if case == "needs_revision":
            assert task["attempts_summary"][1]["outcome"] == "failed"
            assert task["graph_blockers"] or current_exhaustion
    await engine.dispose()


@pytest.mark.graph_qualification
async def test_current_execution_owns_needs_revision_replacement(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(tmp_path, "needs_revision", False)


@pytest.mark.graph_qualification
async def test_current_execution_owns_needs_revision_exhausted(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(tmp_path, "needs_revision", True)


@pytest.mark.graph_qualification
async def test_current_execution_owns_blocked_environment_replacement(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(tmp_path, "blocked_environment", False)


@pytest.mark.graph_qualification
async def test_current_execution_owns_blocked_environment_exhausted(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(tmp_path, "blocked_environment", True)


@pytest.mark.graph_qualification
async def test_current_execution_owns_blocked_invalid_test_replacement(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(tmp_path, "blocked_invalid_test", False)


@pytest.mark.graph_qualification
async def test_current_execution_owns_blocked_invalid_test_exhausted(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(tmp_path, "blocked_invalid_test", True)


@pytest.mark.graph_qualification
async def test_current_execution_owns_active_replacement(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(tmp_path, "active", False)


@pytest.mark.graph_qualification
async def test_current_candidate_report_owns_grade_outcome_and_blockers(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(
        tmp_path, "needs_revision", False, "passed", "z-old-verifier"
    )


@pytest.mark.graph_qualification
async def test_late_generic_candidate_output_cannot_hide_current_exhaustion(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(
        tmp_path, "needs_revision", True, late_output_kind="fan_out_inputs"
    )


@pytest.mark.graph_qualification
async def test_late_analysis_evidence_cannot_hide_current_exhaustion(tmp_path: Path) -> None:
    await _assert_current_execution_owns_failure(
        tmp_path, "needs_revision", True, late_output_kind="analysis_summary"
    )
