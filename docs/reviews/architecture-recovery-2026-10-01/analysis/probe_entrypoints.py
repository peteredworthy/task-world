"""Enumerate real framework registration without lifespan or live DB access."""
from __future__ import annotations

import asyncio
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile

from orchestrator.api import create_app
from orchestrator.cli.main import cli
from orchestrator.config import GlobalConfig
from orchestrator.errors import OrchestratorError


def callable_name(value):
    return getattr(value, "__module__", "") + "." + getattr(value, "__qualname__", type(value).__name__)


def dependencies(node, seen=None):
    seen = set() if seen is None else seen
    if id(node) in seen:
        return []
    seen.add(id(node))
    out = []
    for child in getattr(node, "dependencies", []):
        out.append(callable_name(child.call))
        out.extend(dependencies(child, seen))
    return sorted(set(out))


async def main():
    with tempfile.TemporaryDirectory(prefix="architecture-entrypoints-") as temp:
        app = create_app(db_path=":memory:", auth_disabled=True, spawn_agents=False,
            global_config=GlobalConfig(), artifact_project_root=Path(temp))
        try:
            routes = [{"path": getattr(r,"path", ""), "methods": sorted(getattr(r,"methods", [])),
                "kind": type(r).__name__, "endpoint": callable_name(r.endpoint) if hasattr(r,"endpoint") else None,
                "dependencies": dependencies(r.dependant) if hasattr(r,"dependant") else []} for r in app.routes]
            commands = []
            def walk(command, prefix):
                commands.append({"name": prefix, "callback": callable_name(command.callback)})
                for name, child in getattr(command,"commands",{}).items():
                    walk(child, prefix + " " + name)
            walk(cli, "orchestrator")
            result = {"method": "Fresh create_app(:memory:) with explicit config and disposable artifact root; no lifespan, DB connection, server or model. Registration proves exposure, not execution.",
                "routes": routes, "cli": commands, "error_handlers": sorted(callable_name(k) for k in app.exception_handlers if isinstance(k, type)),
                "orphan_error_is_registered": OrchestratorError in app.exception_handlers,
                "qualification_modules_loaded": sorted(m for m in sys.modules if m.startswith('orchestrator.') and any(s in m for s in ('scenario_harness','joined_reliable_plan_driver'))),
                "route_counts": dict(Counter(r['kind'] for r in routes))}
            out=Path(__file__).resolve().parent/'entrypoints.json'
            out.write_text(json.dumps(result,indent=2))
            print(json.dumps({k:v for k,v in result.items() if k not in ['routes','cli','error_handlers']},indent=2))
            print('CLI entries:',len(commands))
        finally:
            await app.state.engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
