"""Compare live read APIs after a real graph run with scripted local runners.

Fixture helpers build a disposable Git repo and inject CompletingAgent; production
compiler/controller/dispatcher/finalizer and real SQLite/ASGI remain in the path.
This diagnoses current behavior; it is not an acceptance test for the discrepancy.
"""
from __future__ import annotations

import asyncio
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path.cwd()))

from httpx import ASGITransport, AsyncClient
from orchestrator.api import create_app
from orchestrator.config import GlobalConfig
from orchestrator.db import init_db
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.runners import OutputBatcher
from tests.integration.test_graph_default_carrier import (
    _init_repo, _single_step_routine, _create_graph_run, _driver,
)


async def main():
    with tempfile.TemporaryDirectory(prefix='architecture-readback-', dir='/private/tmp') as raw:
        root = Path(raw)
        repo = root / 'probe-repo'
        _init_repo(repo)
        app = create_app(db_path=str(root/'probe.db'), auth_disabled=True,
            global_config=GlobalConfig(), artifact_project_root=root, spawn_agents=False)
        try:
            await init_db(app.state.engine)
            factory = app.state.session_factory
            run_id = 'architecture-readback'
            await _create_graph_run(factory, _single_step_routine(), run_id=run_id, repo=repo)
            order = []
            batcher = OutputBatcher(session_factory=factory)
            async def output(context, lines):
                task_id = str(context.node_payload.get('task_id') or context.node_id)
                for line in lines:
                    await batcher.add_line(context.run_id, task_id, 1, line)
            outcome = await _driver(factory, repo=repo, dispatch_order=order, on_agent_output=output).run(run_id)
            await batcher.flush()
            async with factory() as session:
                store = GraphEventStore(session)
                await store.ensure_node_detail_summaries(run_id)
                await session.commit()
                events = await store.read_run(run_id)
            results = {}
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://probe') as client:
                for endpoint in ['', '/trace', '/evidence-digest', '/activity', '/graph']:
                    response = await client.get('/api/runs/'+run_id+endpoint)
                    results[endpoint or '/detail'] = {'status':response.status_code,'body':response.json()}
            assert outcome.completed
            assert all(r['status']==200 for r in results.values())
            detail=results['/detail']['body']
            trace=results['/trace']['body']
            digest=results['/evidence-digest']['body']
            activity=results['/activity']['body']
            record = {
                'method':__doc__, 'model_transport_used':False,
                'dispatch_order':order, 'graph_outcome_completed':outcome.completed,
                'event_counts':dict(Counter(e.event_type for e in events)),
                'detail':{'status':detail['status'],'step_count':len(detail['steps']),
                    'task_count':sum(len(s['tasks']) for s in detail['steps']),
                    'steps':detail['steps']},
                'trace':trace, 'digest':digest,
                'activity_titles': [{'event_type':e['event_type'],'task_id':e['payload'].get('task_id'),
                    'task_title':e.get('task_title'),'step_title':e.get('step_title')}
                    for e in activity['events'] if e['payload'].get('task_id')],
                'graph_task_states':results['/graph']['body']['task_states'],
            }
            dest=Path(__file__).resolve().parent/'readback-probe.json'
            dest.write_text(json.dumps(record,indent=2))
            print(json.dumps(record,indent=2))
        finally:
            await app.state.engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
