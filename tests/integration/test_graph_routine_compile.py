"""Integration tests for routine compilation and graph-runtime seeding."""

from __future__ import annotations

from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from orchestrator.config import (
    RoutineConfig,
    load_routine_from_path,
)
from orchestrator.db import (
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
    GraphOutboxModel,
    UnsupportedPersistenceFormatError,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    cache_authority_binding,
    input_bindings_view,
    node_attempts_view,
    node_kinds_view,
    node_payload_view,
    node_task_regions_view,
    output_record_payloads_view,
    EventEnvelope,
    FakeClock,
    SequentialIdGenerator,
    compile_routine,
)
from orchestrator.graph_runtime import (
    GraphCommandResult,
    GraphController,
    GraphEventStore,
    seed_run,
)
from orchestrator.graph_runtime.controller import rebuild_projection
from tests.unit.graph_test_utils import node_created_event

pytestmark = pytest.mark.slow

DYNAMIC_FEATURE_ROUTINE_PATH = Path("routines/dynamic-graph-feature/routine.yaml")


@pytest.mark.asyncio
async def test_seed_run_checkpoint_retains_worker_submission_gate_contract(
    tmp_path: Path,
) -> None:
    routine = RoutineConfig.model_validate(
        {
            "id": "persisted-submission-gate-contract",
            "name": "Persisted submission gate contract",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task 1",
                            "accepted_baseline_failure_fingerprints": ["a" * 64],
                            "acceptance_command_timeout_seconds": 725,
                            "auto_verify": {
                                "items": [
                                    {
                                        "id": "required",
                                        "cmd": "uv run pytest -q",
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }
    )
    engine = create_engine(tmp_path / "persisted-gate-contract.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_id = "persisted-gate-contract"

    try:
        await seed_run(
            session_factory,
            routine,
            run_id=run_id,
            clock=FakeClock(),
            id_gen=SequentialIdGenerator(),
        )
        async with session_factory() as session:
            checkpoint = await GraphEventStore(session).read_current_projection_view(run_id)

        assert checkpoint is not None
        payload = node_payload_view(checkpoint.projection, "worker-step-1-task-1")
        assert payload is not None
        assert payload["acceptance_commands"] == ["uv run pytest -q"]
        assert payload["accepted_baseline_failure_fingerprints"] == ["a" * 64]
        assert payload["acceptance_command_timeout_seconds"] == 725
        assert payload["effect_contract"] == "effectful_write"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_run_persists_demo_graph_and_rebuilds_matching_projection(
    tmp_path: Path,
) -> None:
    routine = load_routine_from_path(Path("routines/demo-task.yaml"))
    clock = FakeClock()
    run_id = "seed-demo"
    expected_events = compile_routine(
        routine,
        clock,
        SequentialIdGenerator(),
        run_id=run_id,
        source_path="routines/demo-task.yaml",
        source_ref="test-ref",
    )
    engine = create_engine(tmp_path / "seed-demo.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)

    try:
        result = await seed_run(
            session_factory,
            routine,
            run_id=run_id,
            clock=clock,
            id_gen=SequentialIdGenerator(),
            source_path="routines/demo-task.yaml",
            source_ref="test-ref",
        )
        async with session_factory() as session:
            stored_events = await GraphEventStore(session).read_run(run_id)
            outbox_count_result = await session.execute(
                select(func.count(GraphOutboxModel.outbox_id))
            )
            outbox_count = int(outbox_count_result.scalar_one())

        assert result.projection_position == len(expected_events)
        assert stored_events == result.events
        assert rebuild_projection(stored_events) == rebuild_projection(result.events)
        snapshot = node_created_event(stored_events, "routine-snapshot").payload["snapshot"]
        assert snapshot["source_path"] == "routines/demo-task.yaml"
        assert snapshot["source_ref"] == "test-ref"
        assert outbox_count == 0
    finally:
        await engine.dispose()


async def _create_pre_semantic_node_detail_tables(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE graph_node_detail_summaries ("
                "run_id VARCHAR NOT NULL, node_id VARCHAR NOT NULL, position INTEGER NOT NULL, "
                "kind VARCHAR, role VARCHAR, state VARCHAR, task_region_id VARCHAR, "
                "input_ports JSON NOT NULL, output_records JSON NOT NULL, "
                "file_state_records JSON NOT NULL, leases JSON NOT NULL, active_lease JSON, "
                "callback_history JSON NOT NULL, events JSON NOT NULL, prompt_summary JSON, "
                "PRIMARY KEY (run_id, node_id))"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE graph_node_detail_summary_checkpoints ("
                "run_id VARCHAR NOT NULL PRIMARY KEY, position INTEGER NOT NULL)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO graph_node_detail_summaries "
                "(run_id, node_id, position, kind, role, state, task_region_id, "
                "input_ports, output_records, file_state_records, leases, active_lease, "
                "callback_history, events, prompt_summary) VALUES "
                "('legacy-run', 'legacy-node', 17, 'worker', 'builder', 'completed', "
                "'legacy-region', '{}', '[]', '[]', '[]', NULL, '[]', '[]', "
                "'{\"sentinel\": true}')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO graph_node_detail_summary_checkpoints "
                "(run_id, position) VALUES ('legacy-run', 17)"
            )
        )


@pytest.mark.asyncio
async def test_pre_semantic_node_detail_database_is_refused_without_mutation(
    tmp_path: Path,
) -> None:
    """Graph-only format 1 refuses an unmarked pre-semantic database untouched."""
    engine = create_engine(tmp_path / "pre-bd92-node-detail.db")
    try:
        await _create_pre_semantic_node_detail_tables(engine)

        with pytest.raises(UnsupportedPersistenceFormatError, match="format 0"):
            await init_db(engine)

        async with engine.connect() as conn:
            tables = set(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))
            legacy_summary = (
                await conn.execute(
                    text(
                        "SELECT position, prompt_summary FROM graph_node_detail_summaries "
                        "WHERE run_id = 'legacy-run' AND node_id = 'legacy-node'"
                    )
                )
            ).one()
            legacy_checkpoint = (
                await conn.execute(
                    text(
                        "SELECT position FROM graph_node_detail_summary_checkpoints "
                        "WHERE run_id = 'legacy-run'"
                    )
                )
            ).scalar_one()
            user_version = (await conn.execute(text("PRAGMA user_version"))).scalar_one()

        assert tables == {
            "graph_node_detail_summaries",
            "graph_node_detail_summary_checkpoints",
        }
        assert tuple(legacy_summary) == (17, '{"sentinel": true}')
        assert legacy_checkpoint == 17
        assert user_version == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_run_writes_semantic_node_detail_summaries(tmp_path: Path) -> None:
    """Current seeding owns the v2 node-detail summaries and their checkpoint."""
    engine = create_engine(tmp_path / "node-detail.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    try:
        async with engine.connect() as conn:
            schema = await conn.run_sync(
                lambda sync_conn: {
                    "tables": set(inspect(sync_conn).get_table_names()),
                    "v2_columns": {
                        column["name"]
                        for column in inspect(sync_conn).get_columns(
                            "graph_node_detail_summaries_v2"
                        )
                    },
                    "v2_indexes": {
                        index["name"]
                        for index in inspect(sync_conn).get_indexes(
                            "graph_node_detail_summaries_v2"
                        )
                    },
                }
            )
        assert {
            "graph_node_detail_summaries_v2",
            "graph_node_detail_summary_checkpoints_v2",
        } <= schema["tables"]
        assert (
            not {
                "graph_node_detail_summaries",
                "graph_node_detail_summary_checkpoints",
            }
            & schema["tables"]
        )
        assert {
            "semantic_contract",
            "readiness_reason",
            "usage_summary",
            "snapshot_authority",
        } <= schema["v2_columns"]
        assert schema["v2_indexes"] == {
            "idx_graph_node_detail_summaries_v2_run",
            "idx_graph_node_detail_summaries_v2_run_position",
        }

        run_id = "current-seed"
        result = await seed_run(
            session_factory,
            load_routine_from_path(Path("routines/demo-task.yaml")),
            run_id=run_id,
            clock=FakeClock(),
            id_gen=SequentialIdGenerator(),
        )
        async with session_factory() as session:
            stored_events = await GraphEventStore(session).read_run(run_id)
            rows = list(
                (
                    await session.execute(
                        select(GraphNodeDetailSummaryModel)
                        .where(GraphNodeDetailSummaryModel.run_id == run_id)
                        .order_by(GraphNodeDetailSummaryModel.node_id)
                    )
                ).scalars()
            )
            checkpoint = await session.get(GraphNodeDetailSummaryCheckpointModel, run_id)

        assert stored_events == result.events
        assert rows
        task_row = next(row for row in rows if row.kind == "worker")
        assert task_row.semantic_contract["work_mode"] == "implementation"
        assert task_row.semantic_contract["inputs"]
        assert task_row.semantic_contract["outputs"]
        assert task_row.readiness_reason == "planned"
        assert task_row.usage_summary == {}
        assert checkpoint is not None
        assert checkpoint.position == len(stored_events)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_dynamic_graph_feature_persists_run_inputs(tmp_path: Path) -> None:
    routine = load_routine_from_path(DYNAMIC_FEATURE_ROUTINE_PATH)
    engine = create_engine(tmp_path / "seed-dynamic-feature.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_config = {
        "feature_spec_path": "docs/graph-approach/dynamic-smoke-feature-spec.md",
        "feature_spec_content": "Build the dynamic-smoke artifact.",
        "acceptance_command": "uv run python -c 'print(\"dynamic-smoke\")'",
        "acceptance_command_timeout_seconds": 725,
        "hidden_oracle_command": "uv run python -c 'print(\"validation-strengthened\")'",
        "patch_budget": 4,
        "gap_policy_profile": "standard",
        "max_rejected_plan_proposals_per_planner": 2,
        "max_planner_executions_per_node": 1,
        "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
        "reliable_plan_selected_runner_type": "codex_server",
        "reliable_plan_model_assignments": {
            "arm_id": "bounded-runtime",
            **{
                role: {
                    "runner_type": "codex_server",
                    "model": "selected-model",
                    "profile": profile,
                }
                for role, profile in {
                    "planner": "architect",
                    "discovery_worker": "summarizer",
                    "implementation_worker": "coder",
                    "correction_worker": "coder",
                    "verifier": "coder",
                    "successor_planner": "architect",
                }.items()
            },
        },
    }

    try:
        await seed_run(
            session_factory,
            routine,
            run_id="seed-dynamic-feature",
            clock=FakeClock(),
            id_gen=SequentialIdGenerator(),
            source_path=str(DYNAMIC_FEATURE_ROUTINE_PATH),
            run_config=run_config,
        )
        async with session_factory() as session:
            stored_events = await GraphEventStore(session).read_run("seed-dynamic-feature")

        planner = node_created_event(stored_events, "planner-s-01").payload
        expected_dynamic_feature = {
            key: value for key, value in run_config.items() if not key.startswith("reliable_plan_")
        }
        assert planner["dynamic_feature"] == expected_dynamic_feature
        assert planner["max_attempts"] == 1
        assert "docs/graph-approach/dynamic-smoke-feature-spec.md" in planner["task_context"]
        assert "validation-strengthened" not in planner["task_context"]
        assert "hidden_oracle_binding: dynamic_feature_hidden_oracle" in planner["task_context"]
        snapshot = node_created_event(stored_events, "routine-snapshot").payload["snapshot"]
        assert snapshot["dynamic_feature"] == expected_dynamic_feature
        seeded_authority = cache_authority_binding(rebuild_projection(stored_events))
        assert seeded_authority.policy.scan_budget.max_entries == 50_000
        assert seeded_authority.policy.scan_budget.max_bytes == 1_073_741_824
        assert snapshot["cache_authority_hash"] == seeded_authority.hash
        assert snapshot["cache_authority_preimage"] == seeded_authority.preimage
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_controller_two_step_callback_completion_unblocks_next_step(tmp_path: Path) -> None:
    routine = RoutineConfig(
        id="two-step",
        name="Two Step",
        steps=[
            {
                "id": "S-01",
                "title": "First",
                "tasks": [{"id": "T-01", "title": "First task"}],
            },
            {
                "id": "S-02",
                "title": "Second",
                "tasks": [{"id": "T-02", "title": "Second task"}],
            },
        ],
    )
    clock = FakeClock()
    id_gen = SequentialIdGenerator()
    engine = create_engine(tmp_path / "controller-two-step.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)

    try:
        seed = await seed_run(
            session_factory, routine, run_id="two-step", clock=clock, id_gen=id_gen
        )
        accepted = await controller.handle_command(
            "two-step", seed.projection_position, "accept_run"
        )
        started = await controller.handle_command("two-step", accepted.projection_position, "start")
        first = await _schedule_ack_and_complete_next(
            controller, "two-step", started.projection_position
        )
        assert first.node_id == "worker-s-01-t-01"

        second_tick = await controller.handle_command(
            "two-step",
            first.projection_position,
            "schedule_tick",
            {"max_grants": 10, "lease_seconds": 60},
        )

        assert _leased_node_ids(second_tick.events) == ["worker-s-02-t-02"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_controller_upstream_failure_blocks_next_step(tmp_path: Path) -> None:
    routine = RoutineConfig(
        id="two-step",
        name="Two Step",
        steps=[
            {
                "id": "S-01",
                "title": "First",
                "tasks": [{"id": "T-01", "title": "First task"}],
            },
            {
                "id": "S-02",
                "title": "Second",
                "tasks": [{"id": "T-02", "title": "Second task"}],
            },
        ],
    )
    clock = FakeClock()
    id_gen = SequentialIdGenerator()
    engine = create_engine(tmp_path / "controller-two-step-failed.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)

    try:
        seed = await seed_run(
            session_factory, routine, run_id="two-step", clock=clock, id_gen=id_gen
        )
        accepted = await controller.handle_command(
            "two-step", seed.projection_position, "accept_run"
        )
        started = await controller.handle_command("two-step", accepted.projection_position, "start")
        first = await _schedule_ack_and_complete_next(
            controller,
            "two-step",
            started.projection_position,
            new_state="failed",
        )
        blocked = await controller.handle_command(
            "two-step",
            first.projection_position,
            "schedule_tick",
            {"max_grants": 10, "lease_seconds": 60},
        )

        assert _leased_node_ids(blocked.events) == []
        assert any(
            event.event_type == "node_deferred"
            and event.payload["node_id"] == "worker-s-02-t-02"
            and event.payload["reason"] == "upstream_failed:worker-s-01-t-01"
            for event in blocked.events
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_demo_task_traverses_all_workers_in_step_order(tmp_path: Path) -> None:
    routine = load_routine_from_path(Path("routines/demo-task.yaml"))
    clock = FakeClock()
    id_gen = SequentialIdGenerator()
    engine = create_engine(tmp_path / "demo-traversal.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)

    try:
        seed = await seed_run(session_factory, routine, run_id="demo", clock=clock, id_gen=id_gen)
        accepted = await controller.handle_command("demo", seed.projection_position, "accept_run")
        result = await controller.handle_command("demo", accepted.projection_position, "start")
        leased_workers: list[str] = []

        for _ in range(20):
            completed = await _schedule_ack_and_complete_next(
                controller,
                "demo",
                result.projection_position,
                output_candidate=True,
            )
            result = completed.result
            if completed.kind == "worker":
                leased_workers.append(completed.node_id)
            if completed.node_id == "worker-s-02-t-03":
                break

        assert leased_workers == [
            "worker-s-01-t-01",
            "worker-s-01-t-02",
            "worker-s-02-t-03",
        ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compile_seed_and_first_schedule_tick_overhead_is_bounded(tmp_path: Path) -> None:
    """Measured 2026-06-12 locally: prints ms/node and events/node for demo-task.yaml."""
    routine = load_routine_from_path(Path("routines/demo-task.yaml"))
    run_id = "overhead-demo"
    clock = FakeClock()
    id_gen = SequentialIdGenerator()
    engine = create_engine(tmp_path / "overhead-demo.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)

    started_at = perf_counter()
    try:
        seed_result = await seed_run(
            session_factory,
            routine,
            run_id=run_id,
            clock=clock,
            id_gen=id_gen,
        )
        seeded_at = perf_counter()
        accepted = await controller.handle_command(
            run_id,
            seed_result.projection_position,
            "accept_run",
        )
        accepted_at = perf_counter()
        started = await controller.handle_command(
            run_id,
            accepted.projection_position,
            "start",
        )
        run_started_at = perf_counter()
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"max_grants": 1, "lease_seconds": 60},
        )
        scheduled_at = perf_counter()
        elapsed_seconds = scheduled_at - started_at

        async with session_factory() as session:
            stored_events = await GraphEventStore(session).read_run(run_id)

        projection = rebuild_projection(stored_events)
        node_count = len(node_kinds_view(projection))
        events_per_node = len(stored_events) / node_count
        ms_per_node = elapsed_seconds * 1000 / node_count
        print(
            "graph_compile_seed_schedule_overhead "
            f"nodes={node_count} events={len(stored_events)} "
            f"events_per_node={events_per_node:.2f} ms_per_node={ms_per_node:.2f}"
            f" seed_ms={(seeded_at - started_at) * 1000:.2f}"
            f" accept_ms={(accepted_at - seeded_at) * 1000:.2f}"
            f" start_ms={(run_started_at - accepted_at) * 1000:.2f}"
            f" schedule_ms={(scheduled_at - run_started_at) * 1000:.2f}"
        )

        assert scheduled.events
        assert any(event.event_type == "lease_granted" for event in scheduled.events)
        # The full slow suite runs this probe alongside other SQLite/Git cases.
        # Keep a bounded regression signal while allowing scheduler contention.
        assert ms_per_node < 100
        assert events_per_node < 15
    finally:
        await engine.dispose()


class CompletedLease:
    def __init__(
        self,
        node_id: str,
        kind: str,
        projection_position: int,
        result: GraphCommandResult,
    ) -> None:
        self.node_id = node_id
        self.kind = kind
        self.projection_position = projection_position
        self.result = result


async def _schedule_ack_and_complete_next(
    controller: GraphController,
    run_id: str,
    position: int,
    *,
    new_state: str = "completed",
    output_candidate: bool = False,
) -> CompletedLease:
    scheduled = await controller.handle_command(
        run_id,
        position,
        "schedule_tick",
        {"max_grants": 1, "lease_seconds": 60},
    )
    lease = next(event for event in scheduled.events if event.event_type == "lease_granted")
    node_id = str(lease.payload["node_id"])
    acknowledged = await controller.handle_command(
        run_id,
        scheduled.projection_position,
        "acknowledge_start",
        {
            "node_id": node_id,
            "lease_id": lease.payload["lease_id"],
            "lease_generation": lease.payload["generation"],
            "execution_id": lease.payload["execution_id"],
        },
    )
    callback_payload = {
        "node_id": node_id,
        "execution_id": lease.payload["execution_id"],
        "lease_id": lease.payload["lease_id"],
        "lease_generation": lease.payload["generation"],
        "base_snapshot_id": lease.payload["base_snapshot_id"],
        "observed_graph_position": acknowledged.projection_position,
        "idempotency_key": f"callback-{node_id}-{new_state}",
        "payload_hash": f"hash-{node_id}-{new_state}",
        "new_state": new_state,
    }
    kind = _lease_kind(lease)
    projection = await controller.read_projection(run_id)
    candidate_id = projection.nodes[node_id].runtime.candidate_id
    task_region_id = node_task_regions_view(projection).get(node_id)
    attempt_number = node_attempts_view(projection).get(node_id)
    if candidate_id is None:
        records = output_record_payloads_view(projection)
        for binding in input_bindings_view(projection).get(node_id, {}).values():
            for record_id in binding.record_ids:
                record = records.get(record_id)
                if record is not None and record.record_type == "candidate":
                    candidate_id = record.candidate_id
                    break
            if candidate_id is not None:
                break
    assert candidate_id is not None, f"{node_id} ({kind}) has no candidate"
    assert task_region_id is not None, f"{node_id} ({kind}) has no task region"
    output_records: list[dict[str, object]] = []
    if new_state == "completed" and kind == "worker":
        output_records = [
            _candidate_record(node_id, candidate_id, task_region_id, attempt_number),
            _file_state_record(node_id),
        ]
    elif new_state == "completed" and kind == "check":
        output_records = [
            _check_result_record(node_id, candidate_id, task_region_id, attempt_number)
        ]
    elif new_state == "completed" and kind == "verifier":
        # Task region ids are opaque; follow the verifier's bound requirement.
        records = output_record_payloads_view(projection)
        requirement_id = next(
            record.value.id
            for binding in input_bindings_view(projection).get(node_id, {}).values()
            for record_id in binding.record_ids
            if (record := records.get(record_id)) is not None
            and record.record_type == "requirement_record"
        )
        output_records = [
            _verification_record(node_id, candidate_id, task_region_id, requirement_id)
        ]
    elif output_candidate:
        output_records = [
            _candidate_record(node_id, candidate_id, task_region_id, attempt_number),
            _file_state_record(node_id),
        ]

    if output_records:
        callback_payload["payload"] = {
            "payload_hash": callback_payload.pop("payload_hash"),
            "output_records": output_records,
        }
    completed = await controller.handle_command(
        run_id,
        acknowledged.projection_position,
        "submit_callback",
        callback_payload,
    )
    return CompletedLease(node_id, kind, completed.projection_position, completed)


def _candidate_record(
    node_id: str, candidate_id: str, task_region_id: str, attempt_number: int
) -> dict[str, object]:
    return {
        "record_id": candidate_id,
        "record_kind": "output",
        "producer_node_id": node_id,
        "port": "candidate",
        "schema": "ImplementationCandidate",
        "candidate_id": candidate_id,
        "task_region_id": task_region_id,
        "attempt_number": attempt_number,
        "value": {"summary": f"completed {node_id}"},
    }


def _file_state_record(node_id: str) -> dict[str, object]:
    return {
        "record_id": f"file-state-{node_id}",
        "record_kind": "file_state",
        "producer_node_id": node_id,
        "port": "file_state",
        "schema": "FileStateRecord",
        "snapshot_id": f"snapshot-{node_id}",
        "base_snapshot_id": "S0",
        "verdict": "captured",
    }


def _check_result_record(
    node_id: str, candidate_id: str, task_region_id: str, attempt_number: int
) -> dict[str, object]:
    return {
        "record_id": f"check-result-{node_id}",
        "record_kind": "output",
        "record_type": "check_result",
        "producer_node_id": node_id,
        "port": "check_result",
        "schema": "CheckResult",
        "candidate_id": candidate_id,
        "task_region_id": task_region_id,
        "attempt_number": attempt_number,
        "value": {
            "status": "passed",
            "classification": "passed",
            "command_id": f"check-{node_id}",
            "command_binding": None,
            "command_text": "test helper check",
            "command": {"id": f"check-{node_id}", "argv": ["true"]},
            "worktree_path": "/tmp/test-worktree",
            "base_snapshot_id": "S0",
            "execution_id": f"exec-{node_id}",
            "exit_code": 0,
            "duration_ms": 0,
            "stdout_tail": "",
            "stderr_tail": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "timeout_seconds": 60,
            "environment_policy": {
                "cwd": "/tmp/test-worktree",
                "env": "inherited",
                "shell": False,
            },
        },
    }


def _verification_record(
    node_id: str, candidate_id: str, task_region_id: str, requirement_id: str
) -> dict[str, object]:
    return {
        "record_id": f"verification-{node_id}",
        "record_kind": "verification",
        "producer_node_id": node_id,
        "port": "verification_report",
        "schema": "VerificationReport",
        "candidate_id": candidate_id,
        "task_region_id": task_region_id,
        "outcome": "passed",
        "value": {
            "outcome": "passed",
            "grades": [{"requirement_id": requirement_id, "grade": "A"}],
        },
    }


def _leased_node_ids(events: list[EventEnvelope]) -> list[str]:
    return [
        str(event.payload["node_id"]) for event in events if event.event_type == "lease_granted"
    ]


def _lease_kind(lease_granted: EventEnvelope) -> str:
    node_id = lease_granted.payload.get("node_id")
    if isinstance(node_id, str):
        return node_id.split("-", maxsplit=1)[0]
    return "worker"
