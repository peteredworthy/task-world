"""Final acceptance leases and check receipts must name the same accepted tree."""

from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    CheckCommandBindingError,
    FakeClock,
    EventEnvelope,
    file_state_records_view,
    input_bindings_view,
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.graph_runtime import GraphController, GraphDispatchContext, GraphEventStore
from orchestrator.graph_runtime.dispatch import _execute_check_command
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytest_plugins = ("tests.integration.test_graph_sequential_product_path",)


class _ReplayIds:
    def __init__(self) -> None:
        self._next = 0

    def next_id(self, prefix: str = "") -> str:
        self._next += 1
        return f"{prefix}-final-lease-proof-{self._next}"


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
@pytest.mark.timeout(180)
async def test_final_acceptance_lease_and_check_use_the_final_accepted_batch(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    harness = await _make_joined_harness(
        tmp_path, canonical_qualification, scenario="decision-unit_revision"
    )
    replay_engine = None
    try:
        run_id = await harness.create_and_start(
            acceptance_command="test -f docs/graph-approach/decision-smoke-output.txt",
            hidden_oracle_command=(
                "grep -q decision-smoke docs/graph-approach/decision-smoke-output.txt"
            ),
        )
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        events = await harness.events(run_id)
        controller = GraphController(
            harness.app.state.session_factory, FakeClock(), _ReplayIds(), auto_dispatch=False
        )
        projection = await controller.read_projection(run_id)
        final_nodes = [
            event.payload["node_id"]
            for event in events
            if event.event_type == "node_created"
            and event.payload.get("semantic_stage") == "final_acceptance"
        ]
        assert len(final_nodes) == 1
        node_id = str(final_nodes[0])
        node = node_payload_view(projection, node_id)
        assert node is not None
        declared_batches = node["declared_batch_ids"]
        assert isinstance(declared_batches, list) and len(declared_batches) == 2
        bindings = input_bindings_view(projection)[node_id]
        reports = output_record_payloads_view(projection)
        first_report_id = bindings["verification_report_batch_1"].record_ids[0]
        final_report_id = bindings["verification_report_batch_2"].record_ids[0]
        first_report = reports[first_report_id]
        final_report = reports[final_report_id]
        assert first_report.record_type == final_report.record_type == "verification_report"
        assert (
            len(first_report.file_state_record_ids) == len(final_report.file_state_record_ids) == 1
        )
        files = file_state_records_view(projection)
        first_file = files[first_report.file_state_record_ids[0]]
        final_file = files[final_report.file_state_record_ids[0]]
        assert first_file.snapshot_id != final_file.snapshot_id
        assert final_file.git is not None and final_file.git.ref is not None
        assert final_file.git.commit_sha is not None and final_file.git.tree_sha is not None
        lease = next(
            event
            for event in events
            if event.event_type == "lease_granted" and event.payload.get("node_id") == node_id
        )

        # Replay the actual accepted graph prefix into an isolated SQLite DB.
        # A fresh schedule command must derive the same final-batch lease from
        # bound accepted evidence, despite the caller's routine baseline.
        prefix = [event for event in events if event.position < lease.position]
        replay_engine = create_engine(tmp_path / "schedule-proof.db")
        await init_db(replay_engine)
        replay_sessions = create_session_factory(replay_engine)
        async with replay_sessions() as session:
            await GraphEventStore(session).append_events(run_id, 0, prefix)
            await session.commit()
        replay = GraphController(replay_sessions, FakeClock(), _ReplayIds(), auto_dispatch=False)
        scheduled = await replay.handle_command(
            run_id,
            await replay.current_position(run_id),
            "schedule_tick",
            {
                "lease_seconds": 3600,
                "max_grants": 1,
                "base_snapshot_id": "routine-snapshot",
                "priorities": {node_id: 100},
            },
        )
        replayed_lease = next(
            event
            for event in scheduled.events
            if event.event_type == "lease_granted" and event.payload.get("node_id") == node_id
        )
        assert replayed_lease.payload["base_snapshot_id"] == final_file.snapshot_id
        assert lease.payload["base_snapshot_id"] == final_file.snapshot_id

        async def schedule_variant(label: str, variant: list[EventEnvelope]) -> list[EventEnvelope]:
            variant_run_id = f"{run_id}-{label}"
            async with replay_sessions() as session:
                await GraphEventStore(session).append_events(variant_run_id, 0, variant)
                await session.commit()
            result = await replay.handle_command(
                variant_run_id,
                await replay.current_position(variant_run_id),
                "schedule_tick",
                {
                    "lease_seconds": 3600,
                    "max_grants": 1,
                    "base_snapshot_id": "routine-snapshot",
                    "priorities": {node_id: 100},
                },
            )
            return result.events

        # Explicit authority may agree with the evidence, but must never
        # silently override it when it names the unrelated routine baseline.
        authority = lease.model_copy(
            update={
                "event_id": "explicit-final-acceptance-authority",
                "event_type": "node_authority_changed",
                "payload": {"node_id": node_id, "base_snapshot_selection": "run_baseline"},
            }
        )
        conflict_events = await schedule_variant("conflict", [*prefix, authority])
        assert not any(
            event.event_type == "lease_granted" and event.payload.get("node_id") == node_id
            for event in conflict_events
        )
        assert any(
            event.event_type == "node_deferred"
            and event.payload.get("node_id") == node_id
            and event.payload.get("reason")
            == "final_acceptance_snapshot_selection_conflicts_with_evidence"
            for event in conflict_events
        )
        matching_authority = authority.model_copy(
            update={
                "payload": {
                    "node_id": node_id,
                    "base_snapshot_selection": "explicit_snapshot",
                    "base_snapshot_candidate_id": final_file.snapshot_id,
                }
            }
        )
        matching_events = await schedule_variant("matching", [*prefix, matching_authority])
        assert any(
            event.event_type == "lease_granted"
            and event.payload.get("node_id") == node_id
            and event.payload.get("base_snapshot_id") == final_file.snapshot_id
            for event in matching_events
        )

        # Scheduling can bind a logical snapshot without Git metadata; the
        # real check-dispatch boundary must refuse to execute it.
        missing_identity_prefix: list[EventEnvelope] = []
        damaged_records = 0
        for event in prefix:
            if (
                event.event_type == "file_state_accepted"
                and event.payload.get("record_id") == final_file.record_id
            ):
                git = dict(event.payload["git"])
                git["commit_sha"] = None
                event = event.model_copy(update={"payload": {**event.payload, "git": git}})
                damaged_records += 1
            missing_identity_prefix.append(event)
        assert damaged_records == 1
        missing_events = await schedule_variant("missing-commit", missing_identity_prefix)
        missing_lease = next(
            event
            for event in missing_events
            if event.event_type == "lease_granted" and event.payload.get("node_id") == node_id
        )
        assert missing_lease.payload["base_snapshot_id"] == final_file.snapshot_id
        missing_projection = await replay.read_projection(f"{run_id}-missing-commit")
        missing_context = GraphDispatchContext(
            run_id=f"{run_id}-missing-commit",
            node_id=node_id,
            node_kind="check",
            node_payload=node,
            requirements=[],
            worktree_path=str(tmp_path),
            lease_id=str(missing_lease.payload["lease_id"]),
            lease_generation=int(missing_lease.payload["generation"]),
            execution_id=str(missing_lease.payload["execution_id"]),
            base_snapshot_id=str(missing_lease.payload["base_snapshot_id"]),
            dispatch_event_id="missing-commit-proof",
            graph_projection=missing_projection,
            graph_events=missing_identity_prefix + missing_events,
        )
        with pytest.raises(CheckCommandBindingError, match="accepted commit identity"):
            await _execute_check_command(
                missing_context, FilesystemArtifactStore(tmp_path / "missing-identity-artifacts")
            )

        check = next(
            record
            for record in reports.values()
            if record.record_type == "check_result" and record.producer_node_id == node_id
        )
        assert check.value.base_snapshot_id == final_file.snapshot_id
        assert check.value.execution_snapshot_id == final_file.snapshot_id
        assert check.value.execution_snapshot_ref == final_file.git.ref
        assert {first_report_id, final_report_id} <= set(check.verification_report_record_ids)
        assert {first_file.record_id, final_file.record_id} <= set(check.file_state_record_ids)
        public = await harness.client.get(f"/api/runs/{run_id}")
        assert public.status_code == 200 and public.json()["status"] == "completed", public.text
        assert outcome is not None and outcome.completed is True
    finally:
        if replay_engine is not None:
            await replay_engine.dispose()
        await harness.close()
