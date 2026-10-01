import pytest
from pathlib import Path
from httpx import AsyncClient, ASGITransport
from orchestrator.graph import task_region_id
from orchestrator.api import create_app
from orchestrator.db import create_engine, init_db, RunModel, GraphNodeDetailSummaryModel
from orchestrator.graph_runtime import GraphEventStore, GraphController
from orchestrator.graph import task_verification_authority_view
from tests.integration.test_graph_api import FakeClock, _RunSeedIdGenerator
from tests.integration.test_graph_api import (
    _save_manual_graph_run,
    _event,
    _verification_report_accepted,
    _routine,
    _seed_worker_verifier_cycle,
)


async def _assert_current_callback_retry_metadata(
    tmp_path: Path, old_attempt: int, current_attempt: int, late_candidate_kind: str | None = None
) -> None:
    root = tmp_path
    await init_db(create_engine(str(root / "test.db")))
    app = create_app(
        db_path=str(root / "test.db"),
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=root,
        routine_dirs=[],
    )
    results = []
    for case in ["needs_revision"]:
        run = "matrix-" + case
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
                    "state": "completed",
                    "task_region_id": region,
                    "step_id": "step-1",
                    "task_id": "task-1",
                    "attempt_number": 2,
                    "max_attempts": 5,
                },
            ),
        ]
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
        assert not any((e.event_type == "command_rejected" for e in produced.events))
        report_event = events[4]
        events = events[:4]
        events[3] = _event(
            "node_created",
            {
                "node_id": "verifier",
                "kind": "verifier",
                "role": "verifier",
                "state": "running",
                "task_region_id": region,
                "step_id": "step-1",
                "task_id": "task-1",
                "attempt_number": current_attempt,
            },
        )
        events.extend(
            [
                _event(
                    "requirement_revision_recorded",
                    {
                        "requirement_id": "req-1",
                        "version_id": "req-1.v1",
                        "classification": "initial",
                    },
                ),
                _event(
                    "edge_created",
                    {
                        "edge_id": "current-candidate-edge",
                        "from_node_id": "worker",
                        "from_port": "candidate",
                        "to_node_id": "verifier",
                        "to_port": "candidate_under_test",
                        "edge_type": "data",
                        "binding_mode": "all",
                    },
                ),
                _event(
                    "input_bound",
                    {
                        "edge_id": "current-candidate-edge",
                        "to_node_id": "verifier",
                        "to_port": "candidate_under_test",
                        "record_ids": [candidate],
                        "bound_at_position": 0,
                    },
                ),
                _event(
                    "lease_granted",
                    {
                        "node_id": "verifier",
                        "lease_id": "verifier-lease",
                        "generation": 1,
                        "execution_id": "verifier-exec",
                        "base_snapshot_id": "S0",
                    },
                ),
            ]
        )
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "node_created",
                        {
                            "node_id": "old-verified-worker",
                            "kind": "worker",
                            "role": "builder",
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
                            "producer_node_id": "old-verified-worker",
                            "port": "candidate",
                            "schema": "ImplementationCandidate",
                            "candidate_id": "old-candidate",
                            "task_region_id": region,
                            "attempt_number": 1,
                            "value": {"summary": "old candidate"},
                        },
                    ),
                    _event(
                        "node_created",
                        {
                            "node_id": "z-old-verifier",
                            "kind": "verifier",
                            "role": "verifier",
                            "state": "completed",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": old_attempt,
                        },
                    ),
                    _verification_report_accepted(
                        node_id="z-old-verifier",
                        candidate_id="old-candidate",
                        record_id="old-report",
                        outcome="passed",
                        value={
                            "outcome": "passed",
                            "reason": "Prior candidate was accepted",
                            "grades": [
                                {
                                    "requirement_id": "req-1",
                                    "grade": "A",
                                    "reason": "Prior candidate met the requirement",
                                }
                            ],
                        },
                    ),
                    _event(
                        "verification_passed",
                        {
                            "verifier_node_id": "z-old-verifier",
                            "candidate_id": "old-candidate",
                            "task_region_id": region,
                            "record_id": "old-report",
                            "value": {
                                "outcome": "passed",
                                "reason": "Prior candidate was accepted",
                                "grades": [
                                    {
                                        "requirement_id": "req-1",
                                        "grade": "A",
                                        "reason": "Prior candidate met the requirement",
                                    }
                                ],
                            },
                        },
                    ),
                    *events[1:],
                ],
            )
            await s.commit()
        callback = await controller.handle_command(
            run,
            await controller.current_position(run),
            "submit_callback",
            {
                "node_id": "verifier",
                "execution_id": "verifier-exec",
                "lease_id": "verifier-lease",
                "lease_generation": 1,
                "base_snapshot_id": "S0",
                "observed_graph_position": await controller.current_position(run),
                "idempotency_key": "independent-current-report",
                "payload_hash": "unused-identity",
                "payload": {"output_records": [report_event.payload]},
            },
        )
        assert any((e.event_type == "callback_accepted" for e in callback.events)), [
            e.model_dump(mode="json") for e in callback.events
        ]
        assert any((e.event_type == "verification_failed" for e in callback.events)), [
            e.model_dump(mode="json") for e in callback.events
        ]
        if late_candidate_kind is not None:
            async with app.state.session_factory() as s:
                store = GraphEventStore(s)
                await store.rebuild_read_models(run)
                await store.rebuild_archival_views(run)
                await s.commit()
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as control_client:
                before = (await control_client.get(f"/api/runs/{run}")).json()["steps"][0]["tasks"][
                    0
                ]
                assert before["grade_summary"][0]["grade"] == "C"
            async with app.state.session_factory() as s:
                store = GraphEventStore(s)
                await store.append_events(
                    run,
                    await store.current_position(run),
                    [
                        _event(
                            "output_record_accepted",
                            {
                                "record_id": "late-old-candidate",
                                "record_kind": "output",
                                "record_type": late_candidate_kind,
                                "producer_node_id": "old-exhausted",
                                "port": "candidate"
                                if late_candidate_kind == "candidate"
                                else "reader_output",
                                "schema": "ImplementationCandidate"
                                if late_candidate_kind == "candidate"
                                else "FanOutInputs",
                                "candidate_id": "late-old-candidate",
                                "task_region_id": region,
                                "attempt_number": 1,
                                "value": {"summary": "old producing incarnation, later receipt"},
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
            details = {}
            for node_id in ["z-old-verifier", "verifier"]:
                node_response = await client.get(
                    "/api/runs/" + run + "/graph/nodes/" + node_id + "?payload_mode=full"
                )
                details[node_id] = {
                    "status": node_response.status_code,
                    "body": node_response.json(),
                }
            async with app.state.session_factory() as s:
                store = GraphEventStore(s)
                await store.rebuild_read_models(run)
                await store.rebuild_archival_views(run)
                await s.commit()
            replay = await client.get("/api/runs/" + run)
            equal = response.json()["steps"] == replay.json()["steps"]
            results.append(
                {
                    "case": case,
                    "status": response.status_code,
                    "body": response.json(),
                    "replay": replay.json(),
                    "replay_equal": equal,
                    "full_nodes": details,
                    "callback_events": [e.model_dump(mode="json") for e in callback.events],
                    "produced_events": [e.model_dump(mode="json") for e in produced.events],
                }
            )
    for r in results:
        t = r["body"]["steps"][0]["tasks"][0]
        assert r["status"] == 200 and r["replay_equal"], t
        assert (t["current_attempt"], t["max_attempts"]) == (2, 5)
        assert t["grade_summary"][0]["grade"] == "C"
        assert (
            next((a for a in t["attempts_summary"] if a["attempt_num"] == 2))["outcome"] == "failed"
        )
        assert "old-report" in str(r["full_nodes"]["z-old-verifier"])
        assert "report" in str(r["full_nodes"]["verifier"])


@pytest.mark.graph_qualification
async def test_current_callback_retry_metadata_ignores_old_candidate_counter(
    tmp_path: Path,
) -> None:
    await _assert_current_callback_retry_metadata(tmp_path, 3, 2)


@pytest.mark.graph_qualification
async def test_current_lower_local_verifier_report_still_owns_worker_grade(tmp_path: Path) -> None:
    await _assert_current_callback_retry_metadata(tmp_path, 3, 1)


@pytest.mark.graph_qualification
async def test_accepted_task_metadata_cannot_be_replaced_by_historical_failure(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "accepted.db"))
    await init_db(engine)
    app = create_app(
        db_path=str(tmp_path / "accepted.db"),
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=tmp_path,
        routine_dirs=[],
    )
    run = "accepted-current-owner"
    await _seed_worker_verifier_cycle(app, run)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run)
        assert row is not None
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        before = (await client.get(f"/api/runs/{run}")).json()["steps"][0]["tasks"][0]
        assert before["graph_state"] == "accepted"
        async with app.state.session_factory() as session:
            store = GraphEventStore(session)
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "node_created",
                        {
                            "node_id": "retained-failed",
                            "kind": "worker",
                            "state": "failed",
                            "task_region_id": task_region_id("step-1", "task-1"),
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": 99,
                            "max_attempts": 100,
                            "reason": "max_attempts_exhausted",
                        },
                    )
                ],
            )
            await session.commit()
        for rebuild in [False, True]:
            if rebuild:
                async with app.state.session_factory() as session:
                    store = GraphEventStore(session)
                    await store.rebuild_read_models(run)
                    await store.rebuild_archival_views(run)
                    await session.commit()
            after = (await client.get(f"/api/runs/{run}")).json()["steps"][0]["tasks"][0]
            for key in ["current_attempt", "max_attempts", "grade_summary", "graph_disposition"]:
                assert after[key] == before[key]
    await engine.dispose()


@pytest.mark.graph_qualification
async def test_previous_owner_contract_stays_unavailable_until_maintenance_rebuild(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "contract.db"))
    await init_db(engine)
    app = create_app(
        db_path=str(tmp_path / "contract.db"),
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=tmp_path,
        routine_dirs=[],
    )
    run = "old-contract-owner"
    await _seed_worker_verifier_cycle(app, run)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run)
        assert row is not None
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        events = await GraphEventStore(session).read_run(run)
        worker = next(
            event.payload["node_id"]
            for event in events
            if event.event_type == "node_created" and event.payload.get("kind") == "worker"
        )
        summary = await session.get(GraphNodeDetailSummaryModel, {"run_id": run, "node_id": worker})
        assert summary is not None
        prompt = dict(summary.prompt_summary)
        prompt["_graph_read_contract"] = {
            **prompt["_graph_read_contract"],
            "revision": 9,
        }
        summary.prompt_summary = prompt
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        unavailable = (await client.get(f"/api/runs/{run}")).json()["steps"][0]["tasks"][0]
        assert unavailable["graph_progress_available"] is False
        async with app.state.session_factory() as session:
            summary = await session.get(
                GraphNodeDetailSummaryModel, {"run_id": run, "node_id": worker}
            )
            assert summary is not None
            assert summary.prompt_summary["_graph_read_contract"]["revision"] == 9
            store = GraphEventStore(session)
            await store.rebuild_read_models(run)
            await store.rebuild_archival_views(run)
            await session.commit()
        recovered = (await client.get(f"/api/runs/{run}")).json()["steps"][0]["tasks"][0]
        assert recovered["graph_progress_available"] is True, recovered
        assert recovered["graph_state"] == "accepted"
        assert recovered["grade_summary"][0]["grade"] == "A"
    await engine.dispose()


async def _assert_generic_candidate_callback_preserves_later_worker(
    tmp_path: Path, port: str, schema: str
) -> None:
    engine = create_engine(str(tmp_path / "fanout.db"))
    await init_db(engine)
    app = create_app(
        db_path=str(tmp_path / "fanout.db"),
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=tmp_path,
        routine_dirs=[],
    )
    run = "real-generic-candidate"
    await _save_manual_graph_run(app, run)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run)
        assert row is not None
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        await GraphEventStore(session).append_events(
            run,
            0,
            [
                _event("run_lifecycle_changed", {"to_state": "active"}),
                _event(
                    "node_created",
                    {
                        "node_id": "fanout-producer",
                        "kind": "planner",
                        "role": "fan_out_reader" if port == "reader_output" else "fan_out_join",
                        "state": "running",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 1,
                        "max_attempts": 3,
                    },
                ),
                _event(
                    "lease_granted",
                    {
                        "node_id": "fanout-producer",
                        "lease_id": "fanout-lease",
                        "generation": 1,
                        "execution_id": "fanout-exec",
                        "base_snapshot_id": "S0",
                    },
                ),
            ],
        )
        await session.commit()
    controller = GraphController(
        app.state.session_factory, FakeClock(), _RunSeedIdGenerator(run), auto_dispatch=False
    )
    output = {
        "record_id": "generic-candidate",
        "record_kind": "output",
        "record_type": "fan_out_inputs",
        "producer_node_id": "fanout-producer",
        "port": port,
        "schema": schema,
        "task_region_id": task_region_id("step-1", "task-1"),
        "attempt_number": 1,
        "value": {"inputs": ["one"]},
    }
    callback = await controller.handle_command(
        run,
        await controller.current_position(run),
        "submit_callback",
        {
            "node_id": "fanout-producer",
            "execution_id": "fanout-exec",
            "lease_id": "fanout-lease",
            "lease_generation": 1,
            "base_snapshot_id": "S0",
            "observed_graph_position": await controller.current_position(run),
            "idempotency_key": "generic-candidate-callback",
            "payload_hash": "unused-identity",
            "payload": {"output_records": [output]},
        },
    )
    assert any(event.event_type == "callback_accepted" for event in callback.events), [
        event.model_dump(mode="json") for event in callback.events
    ]
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(
            run,
            await store.current_position(run),
            [
                _event(
                    "node_created",
                    {
                        "node_id": "current-worker",
                        "kind": "worker",
                        "state": "running",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 3,
                        "max_attempts": 3,
                    },
                ),
                _event(
                    "lease_granted",
                    {
                        "node_id": "current-worker",
                        "lease_id": "current-lease",
                        "generation": 1,
                        "execution_id": "current-exec",
                    },
                ),
            ],
        )
        await session.commit()
    death = await controller.handle_command(
        run,
        await controller.current_position(run),
        "agent_died",
        {
            "lease_id": "current-lease",
            "execution_id": "current-exec",
            "reason": "current infrastructure failure",
        },
    )
    assert any(event.payload.get("trigger") == "max_attempts_exhausted" for event in death.events)
    # Retained historical acceptance proves readback causality separately from
    # current producer admission. It must not re-date the old producing work.
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(
            run,
            await store.current_position(run),
            [_event("output_record_accepted", {**output, "record_id": "late-generic-candidate"})],
        )
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for rebuild in [False, True]:
            if rebuild:
                async with app.state.session_factory() as session:
                    store = GraphEventStore(session)
                    await store.rebuild_read_models(run)
                    await store.rebuild_archival_views(run)
                    await session.commit()
            response = await client.get(f"/api/runs/{run}")
            assert response.status_code == 200
            task = response.json()["steps"][0]["tasks"][0]
            assert task["graph_progress_available"] is True
            assert (task["current_attempt"], task["max_attempts"]) == (3, 3)
            assert task["graph_disposition"] == "retry_exhausted"
            assert task["graph_blockers"] == ["current infrastructure failure"]
            detail = await client.get(
                f"/api/runs/{run}/graph/nodes/fanout-producer?payload_mode=full"
            )
            assert detail.status_code == 200
            assert "generic-candidate" in detail.text and "late-generic-candidate" in detail.text
    await engine.dispose()


@pytest.mark.graph_qualification
async def test_real_fanout_input_callback_late_candidate_preserves_current_exhaustion(
    tmp_path: Path,
) -> None:
    await _assert_generic_candidate_callback_preserves_later_worker(
        tmp_path, "reader_output", "FanOutInputs"
    )


@pytest.mark.graph_qualification
async def test_real_joined_fanout_callback_late_candidate_preserves_current_exhaustion(
    tmp_path: Path,
) -> None:
    await _assert_generic_candidate_callback_preserves_later_worker(
        tmp_path, "fan_out_inputs", "FanOutJoinedInputs"
    )


@pytest.mark.graph_qualification
async def test_late_generic_old_candidate_cannot_replace_current_verification_owner(
    tmp_path: Path,
) -> None:
    await _assert_current_callback_retry_metadata(
        tmp_path, 3, 2, late_candidate_kind="fan_out_inputs"
    )


@pytest.mark.graph_qualification
async def test_late_old_implementation_candidate_cannot_replace_current_verification_owner(
    tmp_path: Path,
) -> None:
    await _assert_current_callback_retry_metadata(tmp_path, 3, 2, late_candidate_kind="candidate")


@pytest.mark.graph_qualification
async def test_new_worker_candidate_record_does_not_inherit_reused_logical_id_report(
    tmp_path: Path,
):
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
    run = "v15-modern-environment"
    region = task_region_id("step-1", "task-1")
    await _save_manual_graph_run(app, run)
    async with app.state.session_factory() as s:
        row = await s.get(RunModel, run)
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        store = GraphEventStore(s)
        await store.append_events(
            run,
            0,
            [
                _event("run_lifecycle_changed", {"to_state": "active"}),
                _event(
                    "node_created",
                    {
                        "node_id": "old-worker",
                        "kind": "worker",
                        "state": "completed",
                        "task_region_id": region,
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 3,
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
                        "attempt_number": 3,
                        "value": {"summary": "old"},
                    },
                ),
                _event(
                    "node_created",
                    {
                        "node_id": "old-verifier",
                        "kind": "verifier",
                        "state": "completed",
                        "task_region_id": region,
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 9,
                        "max_attempts": 9,
                    },
                ),
                _verification_report_accepted(
                    node_id="old-verifier",
                    candidate_id="old-candidate",
                    record_id="old-report",
                    outcome="passed",
                    value={
                        "outcome": "passed",
                        "grades": [
                            {"requirement_id": "req-1", "grade": "A", "reason": "old grade"}
                        ],
                    },
                ),
                _event(
                    "verification_passed",
                    {
                        "verifier_node_id": "old-verifier",
                        "candidate_id": "old-candidate",
                        "task_region_id": region,
                        "record_id": "old-report",
                        "value": {"outcome": "passed"},
                    },
                ),
                _event(
                    "node_created",
                    {
                        "node_id": "current-worker",
                        "kind": "worker",
                        "role": "builder",
                        "state": "running",
                        "task_region_id": region,
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 2,
                        "max_attempts": 5,
                    },
                ),
                _event(
                    "lease_granted",
                    {
                        "node_id": "current-worker",
                        "lease_id": "lease",
                        "generation": 1,
                        "execution_id": "exec",
                        "base_snapshot_id": "S0",
                    },
                ),
            ],
        )
        await s.commit()
    controller = GraphController(
        app.state.session_factory, FakeClock(), _RunSeedIdGenerator(run), auto_dispatch=False
    )
    callback = await controller.handle_command(
        run,
        await controller.current_position(run),
        "submit_callback",
        {
            "node_id": "current-worker",
            "execution_id": "exec",
            "lease_id": "lease",
            "lease_generation": 1,
            "base_snapshot_id": "S0",
            "observed_graph_position": await controller.current_position(run),
            "complete_node": False,
            "idempotency_key": "current-worker-candidate",
            "payload_hash": "typed-probe",
            "payload": {
                "output_records": [
                    {
                        "record_id": "current-candidate",
                        "record_kind": "output",
                        "record_type": "candidate",
                        "producer_node_id": "current-worker",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "candidate_id": "old-candidate",
                        "task_region_id": region,
                        "attempt_number": 2,
                        "value": {"summary": "new current candidate"},
                    }
                ]
            },
        },
    )
    assert any((e.event_type == "callback_accepted" for e in callback.events)), [
        e.model_dump(mode="json") for e in callback.events
    ]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get("/api/runs/" + run)
        t = response.json()["steps"][0]["tasks"][0]
        assert response.status_code == 200 and t["graph_state"] == "in_progress", t
        assert (t["current_attempt"], t["max_attempts"], t["grade_summary"][0]["grade"]) == (
            2,
            5,
            None,
        ), t
        assert t["graph_disposition"] is None and "old grade" not in t["graph_blockers"], t
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.rebuild_read_models(run)
            await store.rebuild_archival_views(run)
            await s.commit()
        rebuilt = await c.get("/api/runs/" + run)
        assert response.json()["steps"] == rebuilt.json()["steps"]
        assert next(a for a in t["attempts_summary"] if a["attempt_num"] == 2)["outcome"] is None
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _verification_report_accepted(
                        node_id="old-verifier",
                        candidate_id="old-candidate",
                        record_id="late-old-report",
                        outcome="passed",
                        value={
                            "outcome": "passed",
                            "grades": [
                                {
                                    "requirement_id": "req-1",
                                    "grade": "A",
                                    "reason": "late old grade",
                                }
                            ],
                        },
                    ),
                    _event(
                        "verification_passed",
                        {
                            "verifier_node_id": "old-verifier",
                            "candidate_id": "old-candidate",
                            "task_region_id": region,
                            "record_id": "late-old-report",
                            "value": {"outcome": "passed"},
                        },
                    ),
                ],
            )
            await store.rebuild_read_models(run)
            await store.rebuild_archival_views(run)
            await s.commit()
        late = (await c.get("/api/runs/" + run)).json()["steps"][0]["tasks"][0]
        assert (
            late["current_attempt"],
            late["max_attempts"],
            late["grade_summary"][0]["grade"],
        ) == (2, 5, None)
        assert next(a for a in late["attempts_summary"] if a["attempt_num"] == 2)["outcome"] is None
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "requirement_revision_recorded",
                        {
                            "requirement_id": "req-1",
                            "version_id": "req-1.v1",
                            "classification": "initial",
                        },
                    ),
                    _event(
                        "node_created",
                        {
                            "node_id": "current-verifier",
                            "kind": "verifier",
                            "role": "verifier",
                            "state": "running",
                            "task_region_id": region,
                            "step_id": "step-1",
                            "task_id": "task-1",
                            "attempt_number": 1,
                            "max_attempts": 3,
                        },
                    ),
                    _event(
                        "edge_created",
                        {
                            "edge_id": "current-verifier-edge",
                            "from_node_id": "current-worker",
                            "from_port": "candidate",
                            "to_node_id": "current-verifier",
                            "to_port": "candidate_under_test",
                            "edge_type": "data",
                            "binding_mode": "all",
                        },
                    ),
                    _event(
                        "input_bound",
                        {
                            "edge_id": "current-verifier-edge",
                            "to_node_id": "current-verifier",
                            "to_port": "candidate_under_test",
                            "record_ids": ["current-candidate"],
                            "bound_at_position": 0,
                        },
                    ),
                    _event(
                        "lease_granted",
                        {
                            "node_id": "current-verifier",
                            "lease_id": "current-verifier-lease",
                            "generation": 1,
                            "execution_id": "current-verifier-exec",
                            "base_snapshot_id": "S0",
                        },
                    ),
                ],
            )
            await s.commit()
        report = _verification_report_accepted(
            node_id="current-verifier",
            candidate_id="current-candidate",
            record_id="current-report",
            outcome="failed",
            value={
                "outcome": "failed",
                "reason": "current exact record needs revision",
                "grades": [
                    {
                        "requirement_id": "req-1",
                        "grade": "C",
                        "reason": "current exact record grade",
                    }
                ],
            },
        ).payload
        request = {
            "node_id": "current-verifier",
            "execution_id": "current-verifier-exec",
            "lease_id": "current-verifier-lease",
            "lease_generation": 1,
            "base_snapshot_id": "S0",
            "observed_graph_position": await controller.current_position(run),
            "idempotency_key": "literal-current-report",
            "payload_hash": "literal-current-report",
            "payload": {"output_records": [report]},
        }
        rejected_request = {
            **request,
            "idempotency_key": "logical-alias-report",
            "payload": {"output_records": [{**report, "candidate_id": "old-candidate"}]},
        }
        rejected = await controller.handle_command(
            run, await controller.current_position(run), "submit_callback", rejected_request
        )
        assert not any(event.event_type == "callback_accepted" for event in rejected.events)
        request["observed_graph_position"] = await controller.current_position(run)
        current = await controller.handle_command(
            run, await controller.current_position(run), "submit_callback", request
        )
        assert any(event.event_type == "callback_accepted" for event in current.events), [
            event.model_dump(mode="json") for event in current.events
        ]
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.rebuild_read_models(run)
            await store.rebuild_archival_views(run)
            await s.commit()
        current_task = (await c.get("/api/runs/" + run)).json()["steps"][0]["tasks"][0]
        assert (
            current_task["current_attempt"],
            current_task["max_attempts"],
            current_task["grade_summary"][0]["grade"],
        ) == (2, 5, "C"), (
            current_task,
            task_verification_authority_view(await controller.read_projection(run)),
        )
        assert (
            next(a for a in current_task["attempts_summary"] if a["attempt_num"] == 2)["outcome"]
            == "failed"
        )
        assert current_task["graph_state"] == "needs_revision", current_task
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "lease_granted",
                        {
                            "node_id": "current-verifier",
                            "lease_id": "current-verifier-lease2",
                            "generation": 2,
                            "execution_id": "current-verifier-exec2",
                            "base_snapshot_id": "S0",
                        },
                    ),
                    _event(
                        "node_state_changed",
                        {
                            "node_id": "current-verifier",
                            "new_state": "running",
                            "attempt_number": 1,
                        },
                    ),
                ],
            )
            await s.commit()
        passed_report = _verification_report_accepted(
            node_id="current-verifier",
            candidate_id="current-candidate",
            record_id="current-passed-report",
            outcome="passed",
            value={
                "outcome": "passed",
                "reason": "current exact record accepted",
                "grades": [
                    {"requirement_id": "req-1", "grade": "A", "reason": "current exact record A"}
                ],
            },
        ).payload
        passed = await controller.handle_command(
            run,
            await controller.current_position(run),
            "submit_callback",
            {
                "node_id": "current-verifier",
                "execution_id": "current-verifier-exec2",
                "lease_id": "current-verifier-lease2",
                "lease_generation": 2,
                "base_snapshot_id": "S0",
                "observed_graph_position": await controller.current_position(run),
                "idempotency_key": "literal-current-passed-report",
                "payload_hash": "literal-current-passed-report",
                "payload": {"output_records": [passed_report]},
            },
        )
        assert any(event.event_type == "callback_accepted" for event in passed.events), [
            event.model_dump(mode="json") for event in passed.events
        ]
        async with app.state.session_factory() as s:
            store = GraphEventStore(s)
            await store.append_events(
                run,
                await store.current_position(run),
                [
                    _event(
                        "file_state_accepted",
                        {
                            "record_id": "current-file-state",
                            "record_kind": "file_state",
                            "record_type": "file_state",
                            "snapshot_id": "current-snapshot",
                            "base_snapshot_id": "S0",
                            "producer_node_id": "current-worker",
                            "candidate_id": "old-candidate",
                            "task_region_id": region,
                            "verdict": "captured",
                            "paths": [],
                        },
                    )
                ],
            )
            await store.rebuild_read_models(run)
            await store.rebuild_archival_views(run)
            await s.commit()
        accepted = (await c.get("/api/runs/" + run)).json()["steps"][0]["tasks"][0]
        assert (
            accepted["current_attempt"],
            accepted["max_attempts"],
            accepted["grade_summary"][0]["grade"],
            accepted["graph_state"],
        ) == (2, 5, "A", "accepted"), accepted
        assert (
            next(a for a in accepted["attempts_summary"] if a["attempt_num"] == 2)["outcome"]
            == "passed"
        )
        nodes = {}
        for node in ["old-verifier", "current-worker", "current-verifier"]:
            detail = await c.get("/api/runs/" + run + "/graph/nodes/" + node + "?payload_mode=full")
            assert detail.status_code == 200
            nodes[node] = detail.json()
    await engine.dispose()
