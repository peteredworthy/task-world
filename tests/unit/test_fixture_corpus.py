"""Executable coverage checks for graph scenario fixtures."""

from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import EventV2Model, create_engine, create_session_factory, init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph import GraphCommandContext, PatchCommandContext
from orchestrator.graph import EventEnvelope
from orchestrator.graph import (
    build_projection,
    projection_from_checkpoint,
    projection_to_checkpoint,
    reduce_event,
)
from orchestrator.graph import run_scenario
from orchestrator.graph import InMemoryEventStore
from orchestrator.graph_runtime.store import GraphEventStore, graph_aggregate_id

FIXTURE_DIR = Path(__file__).parent.parent / "fixtures" / "graph"


def _fixture_paths() -> list[Path]:
    return sorted(FIXTURE_DIR.glob("*.yaml"))


@cache
def _load_scenarios(path: Path) -> list[dict[str, Any]]:
    raw = yaml.safe_load(path.read_text())
    assert isinstance(raw, list), f"{path.name} must contain a list of scenarios"
    for scenario in raw:
        assert isinstance(scenario, dict), f"{path.name} contains a non-mapping scenario"
    return raw


def _all_scenarios() -> list[tuple[Path, dict[str, Any]]]:
    scenarios: list[tuple[Path, dict[str, Any]]] = []
    for path in _fixture_paths():
        scenarios.extend((path, scenario) for scenario in deepcopy(_load_scenarios(path)))
    return scenarios


def _command_context(scenario: dict[str, Any]) -> GraphCommandContext:
    run_id = str(scenario.get("run_id", "run-1"))
    position = len(scenario.get("given_events", [])) if scenario.get("when_command") else -1
    when_command = scenario.get("when_command")
    if isinstance(when_command, dict) and "submit_patch" in when_command:
        return PatchCommandContext.model_validate(
            {
                "run_id": run_id,
                "current_graph_position": position,
                **scenario["command_context"],
            }
        )
    return GraphCommandContext(run_id=run_id, current_graph_position=position)


def test_all_fixtures_parse() -> None:
    assert len(_fixture_paths()) >= 8
    for path, scenario in _all_scenarios():
        assert scenario.get("name"), f"{path.name} has a scenario without name"
        assert "given_events" in scenario, f"{scenario.get('name')} lacks given_events"
        assert isinstance(scenario["given_events"], list)


def test_all_fixtures_run_through_harness() -> None:
    for path, scenario in _all_scenarios():
        result = run_scenario(
            scenario,
            _command_context(scenario),
            InMemoryEventStore(),
            FakeClock(),
            SequentialIdGenerator(),
        )
        assert result.scenario_name == scenario["name"], path.name
        assert result.passed, f"{path.name}::{scenario['name']}: {result.failures}"


def test_coverage_index_complete() -> None:
    rows = [
        line
        for line in (FIXTURE_DIR / "COVERAGE.md").read_text().splitlines()
        if line.startswith("| §")
    ]
    assert len(rows) >= 40


def test_fixture_names_unique() -> None:
    names = [scenario["name"] for _, scenario in _all_scenarios()]
    assert len(names) >= 40
    assert len(names) == len(set(names))


def test_all_fixtures_assert_nonempty_projection() -> None:
    for path, scenario in _all_scenarios():
        then_projection = scenario.get("then_projection")
        assert isinstance(then_projection, dict), f"{path.name}::{scenario['name']}"
        assert then_projection, f"{path.name}::{scenario['name']} has empty then_projection"


def test_pure_projection_fixtures_do_not_echo_events() -> None:
    for path, scenario in _all_scenarios():
        if scenario.get("when_command") is not None:
            continue
        assert not scenario.get("then_events"), (
            f"{path.name}::{scenario['name']} has echo-style then_events"
        )


def test_every_fixture_stream_matches_incremental_and_checkpointed_replay_at_every_split() -> None:
    for path, scenario in _all_scenarios():
        result = run_scenario(
            scenario,
            _command_context(scenario),
            InMemoryEventStore(),
            FakeClock(),
            SequentialIdGenerator(),
        )
        assert result.passed, f"{path.name}::{scenario['name']}: {result.failures}"
        events = result.events_produced
        full = build_projection(events)
        for split in range(len(events) + 1):
            prefix = build_projection(events[:split])
            incremental = prefix
            checkpointed = projection_from_checkpoint(projection_to_checkpoint(prefix))
            for event in events[split:]:
                incremental = reduce_event(incremental, event)
                checkpointed = reduce_event(checkpointed, event)
            assert incremental == full, f"{path.name}::{scenario['name']} split {split}"
            assert checkpointed == full, f"{path.name}::{scenario['name']} split {split}"


@pytest.mark.asyncio
@pytest.mark.slow
async def test_fixture_corpus_replay_matches_checkpoint_and_compact_projection() -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            await _assert_fixture_corpus_replay_parity(session)
    finally:
        await engine.dispose()


async def _assert_fixture_corpus_replay_parity(session: AsyncSession) -> None:
    store = GraphEventStore(session)
    for index, (path, scenario) in enumerate(_all_scenarios(), start=1):
        result = run_scenario(
            scenario,
            _command_context(scenario),
            InMemoryEventStore(),
            FakeClock(),
            SequentialIdGenerator(),
        )
        assert result.passed, f"{path.name}::{scenario['name']}: {result.failures}"

        run_id = f"fixture-corpus-{index}"
        stored_events = _stored_events(run_id, result.events_produced)
        session.add_all(
            EventV2Model(
                aggregate_id=graph_aggregate_id(run_id),
                version=event.position,
                event_type=event.event_type,
                payload=event.model_dump_json(),
                timestamp=event.timestamp.isoformat(),
            )
            for event in stored_events
        )
        await session.flush()

        full_projection_checkpoint = projection_to_checkpoint(build_projection(stored_events))

        try:
            await store.rebuild_read_models(run_id)
        except ValueError as error:
            raise AssertionError(
                f"{path.name}::{scenario['name']} checkpoint rebuild failed"
            ) from error
        checkpoint = await store.read_projection_checkpoint(run_id)
        assert checkpoint is not None, f"{path.name}::{scenario['name']} lacks checkpoint"
        assert projection_to_checkpoint(checkpoint.projection) == full_projection_checkpoint, (
            f"{path.name}::{scenario['name']} checkpoint replay diverged"
        )

        compact_events = await store.read_run_projection(run_id)
        try:
            compact_projection_checkpoint = projection_to_checkpoint(
                build_projection(compact_events)
            )
        except ValueError as error:
            raise AssertionError(
                f"{path.name}::{scenario['name']} compact projection replay failed"
            ) from error
        assert compact_projection_checkpoint == full_projection_checkpoint, (
            f"{path.name}::{scenario['name']} compact projection replay diverged"
        )


def _stored_events(run_id: str, events: list[EventEnvelope]) -> list[EventEnvelope]:
    stored: list[EventEnvelope] = []
    for position, event in enumerate(events, start=1):
        payload = dict(event.payload)
        if event.event_type in {"output_record_accepted", "file_state_accepted"}:
            # GraphEventStore assigns these record-envelope fields when it
            # accepts an event. This fixture writes SQL rows directly, so it
            # must reproduce that writer step before comparing replay modes.
            payload.update(graph_position=position, run_id=run_id)
        stored.append(
            event.model_copy(update={"run_id": run_id, "position": position, "payload": payload})
        )
    return stored
