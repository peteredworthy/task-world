"""Read bounded local REST evidence; never open the live SQLite database."""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx


async def main() -> None:
    report: dict = {'captured_at': datetime.now(timezone.utc).isoformat(), 'method': 'Read-only GET /health and GET /api/runs?limit=300 via local API. No mutations, no database access, no model calls.'}
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8000', timeout=30.0) as client:
        for key, url in [('health', '/health'), ('runs', '/api/runs?limit=300')]:
            try:
                response = await client.get(url)
                report[key + '_http_status'] = response.status_code
                response.raise_for_status()
                value = response.json()
                if key == 'runs':
                    rows = value if isinstance(value, list) else value.get('runs', value.get('items', []))
                    report['run_count_in_bounded_response'] = len(rows)
                    report['status_counts'] = dict(Counter(row.get('status', 'absent') for row in rows))
                    report['step_summary_counts'] = dict(Counter('unavailable' if row.get('graph_step_summary_available') is False else 'available' if row.get('graph_step_summary_available') is True else 'absent' for row in rows))
                    report['execution_mode_counts'] = dict(Counter(row.get('execution_mode', 'absent') for row in rows))
                    report['limit'] = 300
                else:
                    report['health'] = value
            except (httpx.HTTPError, ValueError) as exc:
                report[key + '_error'] = str(exc)
    destination = Path(__file__).resolve().parent / 'runtime-snapshot.json'
    destination.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    asyncio.run(main())
