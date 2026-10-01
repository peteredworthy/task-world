"""Structural cache safeguards; canonical completion reachability is integration-proven."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from orchestrator.db import (
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import Actor, ActorKind, EventEnvelope
from orchestrator.graph_runtime import GraphEventStore


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    "producer,kind,port,schema,valid",
    [
        ("run_lifecycle", "output", "completion_decision", "CompletionDecision", True),
        ("run_lifecycle", "verification", "completion_decision", "CompletionDecision", False),
        ("run_lifecycle", "output", "candidate", "CompletionDecision", False),
        ("run_lifecycle", "output", "completion_decision", "Candidate", False),
        ("unknown-owner", "output", "completion_decision", "CompletionDecision", False),
    ],
)
async def test_lifecycle_pseudo_owner_is_strictly_scoped_without_manufacturing_node_rows(
    producer: str,
    kind: str,
    port: str,
    schema: str,
    valid: bool,
) -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)

    def event(position: int, event_type: str, payload: dict[str, object]) -> EventEnvelope:
        return EventEnvelope(
            event_id=f"event-{position}",
            run_id="owner-safeguard",
            position=position,
            event_type=event_type,
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            causation_id="cache-safeguard",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            payload=payload,
        )

    try:
        async with factory() as session:
            store = GraphEventStore(session)
            await store.append_node_detail_summaries(
                "owner-safeguard",
                [
                    event(
                        1,
                        "node_created",
                        {"node_id": "worker-a", "kind": "worker", "state": "completed"},
                    ),
                    event(
                        2,
                        "node_created",
                        {"node_id": "verifier-b", "kind": "verifier", "state": "completed"},
                    ),
                ],
                expected_position=0,
            )
            await store.append_node_detail_summaries(
                "owner-safeguard",
                [
                    event(
                        3,
                        "output_record_accepted",
                        {
                            "record_id": "completion",
                            "producer_node_id": producer,
                            "record_kind": kind,
                            "port": port,
                            "schema": schema,
                        },
                    )
                ],
                expected_position=2,
            )
            checkpoint = await session.get(GraphNodeDetailSummaryCheckpointModel, "owner-safeguard")
            node_ids = set(
                await session.scalars(
                    select(GraphNodeDetailSummaryModel.node_id).where(
                        GraphNodeDetailSummaryModel.run_id == "owner-safeguard"
                    )
                )
            )
            if valid:
                assert checkpoint is not None and checkpoint.position == 3
                assert node_ids == {"worker-a", "verifier-b"}
            else:
                assert checkpoint is None
                assert node_ids == set()
    finally:
        await engine.dispose()
