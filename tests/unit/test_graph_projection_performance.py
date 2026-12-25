"""Direct deterministic performance contract for pure graph projection replay.

Limits are in CPU seconds at the speed of the machine they were set on, so they
hold beside concurrent workers and on slower cores.
"""

from datetime import UTC, datetime, timedelta
from statistics import median
from time import thread_time
from typing import Literal

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    GraphProjection,
    accepted_record_summaries_by_id_view,
    edges_view,
    initial_projection,
    node_states_view,
    projection_from_checkpoint,
    projection_to_checkpoint,
    reduce_event,
)

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


SCENARIOS = ("general", "edge-heavy", "record-heavy")
EVENT_COUNT = 10_000
# CPU seconds of _reference_loop on a performance core of an Apple M1 Max.
REFERENCE_LOOP_SECONDS = 0.057


def _performance_event(index: int, event_type: str, payload: dict[str, object]) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"performance-{event_type}-{index}",
        run_id="performance-run",
        position=index,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
        payload=payload,
    )


def _performance_event_stream(
    scenario: Literal["general", "edge-heavy", "record-heavy"], size: int
) -> tuple[EventEnvelope, ...]:
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown performance scenario: {scenario}")
    if size <= 0:
        raise ValueError("performance event stream size must be positive")

    def node_event(index: int, node_id: str) -> EventEnvelope:
        return _performance_event(
            index,
            "node_created",
            {"node_id": node_id, "kind": "worker", "state": "planned"},
        )

    def edge_event(index: int, previous_node_id: str, node_id: str) -> EventEnvelope:
        return _performance_event(
            index,
            "edge_created",
            {
                "edge_id": f"performance-edge-{index:06d}",
                "from_node_id": previous_node_id,
                "from_port": "output",
                "to_node_id": node_id,
                "to_port": "input",
                "dependency_type": "input_binding",
            },
        )

    def record_event(index: int, node_id: str) -> EventEnvelope:
        body = f"{scenario}-record-value-{index:06d}"
        return _performance_event(
            index,
            "output_record_accepted",
            {
                "record_id": f"performance-{scenario}-record-{index:06d}",
                "record_type": "fan_out_inputs",
                "record_kind": "output",
                "producer_node_id": node_id,
                "producer_port": "candidate",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {
                    "index": index,
                    "summary": body,
                    "changed_paths": [f"src/{index:06d}.py"],
                },
                "payload": {"corpus": scenario, "sequence": index},
                "provenance": {"producer": node_id, "source": "performance"},
            },
        )

    events = [node_event(0, "performance-node-000000")]
    for index in range(1, size):
        if scenario == "record-heavy":
            events.append(record_event(index, "performance-node-000000"))
        elif scenario == "edge-heavy":
            node_number = (index + 1) // 2
            node_id = f"performance-node-{node_number:06d}"
            if index % 2:
                events.append(node_event(index, node_id))
            else:
                events.append(edge_event(index, f"performance-node-{node_number - 1:06d}", node_id))
        else:
            node_number = (index + 3) // 4
            node_id = f"performance-node-{node_number:06d}"
            phase = (index - 1) % 4
            if phase == 0:
                events.append(node_event(index, node_id))
            elif phase == 1:
                events.append(edge_event(index, f"performance-node-{node_number - 1:06d}", node_id))
            elif phase == 2:
                events.append(
                    _performance_event(
                        index,
                        "node_state_changed",
                        {"node_id": node_id, "new_state": "ready", "reason": "performance"},
                    )
                )
            else:
                events.append(record_event(index, node_id))
    return tuple(events)


def _replay(events: tuple[EventEnvelope, ...]) -> GraphProjection:
    projection = initial_projection()
    for event in events:
        projection = reduce_event(projection, event)
    return projection


def _reference_loop() -> float:
    started = thread_time()
    sum(number * number % 7 for number in range(1_000_000))
    return thread_time() - started


def _timed_replay(events: tuple[EventEnvelope, ...]) -> tuple[GraphProjection, float]:
    """Replay, and scale its CPU time by the core's speed just before and after."""
    before = _reference_loop()
    started = thread_time()
    projection = _replay(events)
    seconds = thread_time() - started
    return projection, seconds * 2 * REFERENCE_LOOP_SECONDS / (before + _reference_loop())


def _assert_median_replay_under(limit: float, events: tuple[EventEnvelope, ...]) -> GraphProjection:
    """Require the median of three replays under ``limit``, stopping once that is certain."""
    results: list[GraphProjection] = []
    samples: list[float] = []
    while sum(sample < limit for sample in samples) < 2:
        assert len(samples) < 3, samples
        projection, seconds = _timed_replay(events)
        results.append(projection)
        samples.append(seconds)
    assert all(result == results[0] for result in results)
    return results[0]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_ten_thousand_event_replay_median_is_strictly_subsecond(scenario: str) -> None:
    events = _performance_event_stream(scenario, EVENT_COUNT)
    assert len(events) == EVENT_COUNT
    assert len({event.event_id for event in events}) == EVENT_COUNT
    assert tuple(event.position for event in events) == tuple(range(EVENT_COUNT))

    projection = _assert_median_replay_under(1.0, events)

    expected_nodes = sum(event.event_type == "node_created" for event in events)
    expected_edges = sum(event.event_type == "edge_created" for event in events)
    expected_records = sum(event.event_type == "output_record_accepted" for event in events)
    assert len(node_states_view(projection)) == expected_nodes
    assert len(edges_view(projection)) == expected_edges
    assert len(accepted_record_summaries_by_id_view(projection)) == expected_records
    assert expected_nodes > 0
    if scenario != "record-heavy":
        assert expected_edges > 0
    if scenario != "edge-heavy":
        assert expected_records > 0


def test_two_hundred_distinct_task_regions_replay_under_half_second() -> None:
    events = tuple(
        _performance_event(
            index,
            "node_created",
            {
                "node_id": f"regioned-node-{index:04d}",
                "kind": "worker",
                "state": "planned",
                "task_region_id": f"region-{index:04d}",
            },
        )
        for index in range(200)
    )
    projection = _assert_median_replay_under(0.5, events)

    assert len(projection.tasks) == 200


def test_one_thousand_distinct_planned_regions_replay_subquadratically() -> None:
    events = tuple(
        _performance_event(
            index,
            "node_created",
            {
                "node_id": f"regioned-node-{index:04d}",
                "kind": "worker",
                "state": "planned",
                "task_region_id": f"region-{index:04d}",
            },
        )
        for index in range(1000)
    )
    projection, duration = _timed_replay(events)

    assert len(projection.tasks) == 1000
    assert all(task.state == "pending" for task in projection.tasks.values())
    assert duration < 0.5, duration


def _region_create_and_ready_events(size: int) -> tuple[EventEnvelope, ...]:
    events: list[EventEnvelope] = []
    for number in range(size):
        node_id = f"regioned-node-{number:04d}"
        events.append(
            _performance_event(
                2 * number,
                "node_created",
                {
                    "node_id": node_id,
                    "kind": "worker",
                    "state": "planned",
                    "task_region_id": f"region-{number:04d}",
                },
            )
        )
        events.append(
            _performance_event(
                2 * number + 1,
                "node_state_changed",
                {"node_id": node_id, "new_state": "ready", "reason": "performance"},
            )
        )
    return tuple(events)


def test_one_thousand_create_and_ready_regions_replay_subquadratically() -> None:
    events = _region_create_and_ready_events(1000)
    projection, duration = _timed_replay(events)

    assert len(projection.tasks) == 1000
    assert all(task.state == "pending" for task in projection.tasks.values())
    assert all(node.runtime.state == "ready" for node in projection.nodes.values())
    assert duration < 1.0, duration


def test_create_and_ready_region_replay_scales_better_than_quadratic() -> None:
    """A fourfold region increase must not approach quadratic replay growth."""
    small_events = _region_create_and_ready_events(250)
    large_events = _region_create_and_ready_events(1000)
    _replay(small_events)
    _replay(large_events)

    timings: list[list[float]] = [[], []]
    for index, events in enumerate((small_events, large_events)):
        for _ in range(3):
            projection, seconds = _timed_replay(events)
            timings[index].append(seconds)
            assert len(projection.tasks) == len(events) // 2
            assert all(node.runtime.state == "ready" for node in projection.nodes.values())

    small_median, large_median = (median(samples) for samples in timings)
    assert large_median < 10 * small_median, timings


def test_create_and_ready_regions_match_incremental_and_checkpoint_replay() -> None:
    events = (
        *_region_create_and_ready_events(4),
        _performance_event(
            8,
            "node_state_changed",
            {
                "node_id": "regioned-node-0000",
                "new_state": "retired",
                "reason": "performance",
            },
        ),
    )
    full = _replay(events)
    assert full.tasks["region-0000"].state == "accepted"
    assert all(full.tasks[f"region-{number:04d}"].state == "pending" for number in range(1, 4))
    for split in range(len(events) + 1):
        prefix = _replay(events[:split])
        incremental = prefix
        for event in events[split:]:
            incremental = reduce_event(incremental, event)
        assert incremental == full, split

        checkpoint_tail = projection_from_checkpoint(projection_to_checkpoint(prefix))
        for event in events[split:]:
            checkpoint_tail = reduce_event(checkpoint_tail, event)
        assert checkpoint_tail == full, split
