"""Observe duplicate task identity at the production clarification writer.

Disposable SQLite and compiled routine, no live database or model transport.
This probes the writer boundary, not a running runner/API lifecycle.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from orchestrator.config import RoutineConfig, StepConfig, TaskConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator, compile_routine
from orchestrator.graph_runtime import GraphEventStore, request_graph_clarification
from orchestrator.workflow import (
    ClarificationConflictError,
    ClarificationQuestion,
    InMemorySignalTransport,
    SignalQueue,
)


async def main() -> None:
    routine = RoutineConfig(
        id='identity-probe', name='Identity probe',
        steps=[StepConfig(id=step, title=step, tasks=[TaskConfig(id='T-01', title=step + ' task')]) for step in ['S-01', 'S-02']],
    )
    events = compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id='identity-probe')
    workers = [event.payload for event in events if event.event_type == 'node_created' and event.payload.get('kind') == 'worker']
    assert len(workers) == 2
    assert workers[0]['task_region_id'] != workers[1]['task_region_id']
    assert workers[0]['task_id'] == workers[1]['task_id']
    report = {'boundary': 'RoutineConfig -> compile_routine -> GraphEventStore -> request_graph_clarification', 'workers': [{key: worker.get(key) for key in ['node_id', 'step_id', 'task_id', 'task_region_id', 'execution_id']} for worker in workers], 'limitations': 'Direct production writer with a compiled graph and real SQLite. No runner lease/callback, HTTP UI path, paid model or live database is exercised. Signal dependency is a real in-memory transport.'}
    engine = create_engine(':memory:')
    await init_db(engine)
    sessions = create_session_factory(engine)
    queue = SignalQueue(InMemorySignalTransport())
    try:
        async with sessions() as session:
            store = GraphEventStore(session)
            await store.append_events('identity-probe', await store.current_position('identity-probe'), events)
            await session.commit()
        for index, worker in enumerate(workers):
            async with sessions() as session:
                try:
                    await request_graph_clarification(
                        session, queue, run_id='identity-probe', node_id=worker['node_id'],
                        task_id=worker['task_id'], step_id=worker['step_id'], execution_id=worker['execution_id'],
                        attempt_num=1, request_id=f'question-{index}',
                        questions=[ClarificationQuestion(id='q', question='Question for ' + worker['step_id'], question_type='free_text')],
                        requested_at=datetime(2026, 9, 29, tzinfo=timezone.utc),
                    )
                    await session.commit()
                    report[f'request_{index + 1}'] = 'accepted'
                except ClarificationConflictError as exc:
                    report[f'request_{index + 1}'] = {'error_type': type(exc).__name__, 'message': str(exc)}
                    await session.rollback()
        assert report['request_1'] == 'accepted'
        assert isinstance(report['request_2'], dict)
        report['result'] = 'Distinct step/task regions with the same bare task ID share the pending-clarification key.'
    finally:
        await engine.dispose()
    destination = Path(__file__).resolve().parent / 'identity-probe.json'
    destination.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    asyncio.run(main())
