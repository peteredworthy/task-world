"""Read the real ASGI route boundary for retained UI task requests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from orchestrator.api import create_app


async def main() -> None:
    app = create_app(db_path=':memory:')
    patterns = sorted(getattr(route, 'path', '') for route in app.routes)
    urls = ['/api/runs/probe/tasks/T-01', '/api/runs/probe/tasks/T-01/prompt']
    report = {'method': 'Real create_app ASGI router, no lifespan or live database. GET requests mirror api.getTask/getTaskPrompt URL construction. Route patterns also checked, so a missing run cannot explain the missing endpoint.', 'results': []}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://probe') as client:
            for url, pattern in zip(urls, ['/api/runs/{run_id}/tasks/{task_id}', '/api/runs/{run_id}/tasks/{task_id}/prompt'], strict=True):
                response = await client.get(url)
                report['results'].append({'url': url, 'http_status': response.status_code, 'body': response.json(), 'registered_pattern': pattern in patterns, 'pattern': pattern})
                assert response.status_code == 404
                assert pattern not in patterns
    finally:
        await app.state.engine.dispose()
    (Path(__file__).resolve().parent / 'route-probe.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    asyncio.run(main())
