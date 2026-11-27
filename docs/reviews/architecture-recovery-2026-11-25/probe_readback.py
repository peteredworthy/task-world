"""Print framework registrations and same-state comparisons on disposable data.

Run from the repository root with uv run python and PYTHONPATH=.:src.
The route calls use the normal ASGI app without starting its background workers.
"""

import asyncio
import json
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api import create_app
from orchestrator.cli.main import cli
from orchestrator.config import (
    AgentRunnerType,
    GlobalConfig,
    RoutineSource,
    RoutineValidationError,
    load_routine_from_path,
)
from orchestrator.db import RunModel, init_db
from orchestrator.runners import (
    get_graph_capable_agent_runner_types,
    get_registered_agent_runner_types,
)
from orchestrator.workflow import GraphRunDriver, WorkflowService
from tests.integration.test_graph_decisions_api import _save_run, _seed_active_human_gate_graph_run


def qualified(obj):
    return ".".join(
        (getattr(obj, "__module__", ""), getattr(obj, "__qualname__", type(obj).__name__))
    )


def dependencies(root):
    if root is None:
        return []
    return sorted(
        {
            name
            for child in root.dependencies
            for name in [qualified(child.call), *dependencies(child)]
        }
    )


def click_entries(command, name):
    yield {
        "name": name,
        "callback": qualified(command.callback),
        "group": hasattr(command, "commands"),
    }
    for key, child in getattr(command, "commands", {}).items():
        yield from click_entries(child, f"{name} {key}")


async def main():
    with tempfile.TemporaryDirectory(prefix="task-world-recovery-readback-") as directory:
        root = Path(directory)
        repo = root / "repos" / "catalogue"
        shutil.copytree(Path("routines"), repo / "routines")
        for args in (
            ["init", "-q", "-b", "main"],
            ["add", "routines"],
            [
                "-c",
                "user.name=Recovery probe",
                "-c",
                "user.email=probe@example.invalid",
                "commit",
                "-qm",
                "Capture routine discovery inputs",
            ],
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        config = GlobalConfig.model_validate(
            {"paths": {"repos_dir": str(root / "repos"), "worktrees_dir": str(root / "worktrees")}}
        )
        app = create_app(
            db_path=str(root / "probe.sqlite"),
            global_config=config,
            artifact_project_root=root,
            routine_dirs=[(repo / "routines", RoutineSource.LOCAL)],
            spawn_agents=False,
            auth_disabled=True,
        )
        try:
            routes = [
                {
                    "kind": type(route).__name__,
                    "path": route.path,
                    "methods": sorted(getattr(route, "methods", [])),
                    "handler": qualified(route.endpoint) if hasattr(route, "endpoint") else None,
                    "dependencies": dependencies(getattr(route, "dependant", None)),
                }
                for route in app.routes
            ]
            evidence = {
                "routes": routes,
                "route_counts": dict(Counter(r["kind"] for r in routes)),
                "click": list(click_entries(cli, "orchestrator")),
                "registered_factories": sorted(
                    t.value for t in get_registered_agent_runner_types()
                ),
                "graph_capable_families": sorted(
                    t.value for t in get_graph_capable_agent_runner_types()
                ),
            }
            await init_db(app.state.engine)
            gate_id, cli_id = "probe-gate", "probe-cli"
            await _seed_active_human_gate_graph_run(app, gate_id)
            await _save_run(app.state.session_factory, cli_id)
            async with app.state.session_factory() as session:
                row = await session.get(RunModel, cli_id)
                assert row is not None
                row.runner_type = AgentRunnerType.CLI_SUBPROCESS.value
                row.runner_config = {"command": "codex"}
                row.worktree_path = directory
                await session.commit()

            async def make_service(session: AsyncSession):
                return WorkflowService(session)

            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://in-process"
            ) as client:

                async def get(path, params=None):
                    response = await client.get(path, params=params)
                    response.raise_for_status()
                    return response.json()

                local_catalogue = await get("/api/routines")
                project_catalogue = await get("/api/repos/catalogue/routines")
                local_ids = sorted(item["id"] for item in local_catalogue["routines"])
                project_ids = sorted(item["id"] for item in project_catalogue["routines"])
                candidate = Path("routines/per-model-yaml/routine.yaml")
                try:
                    load_routine_from_path(candidate)
                    routine_error = None
                except RoutineValidationError as exc:
                    routine_error = str(exc)
                evidence["routine_discovery"] = {
                    "local_ids": local_ids,
                    "project_ids": project_ids,
                    "local_count": len(local_ids),
                    "project_count": len(project_ids),
                    "validation_of_per_model_yaml": routine_error,
                    "project_only": sorted(set(project_ids) - set(local_ids)),
                    "local_only": sorted(set(local_ids) - set(project_ids)),
                    "archived_directory_matches": [
                        item["path"]
                        for item in project_catalogue["routines"]
                        if "/_archived/" in item["path"]
                    ],
                }
                detail = await get(f"/api/runs/{gate_id}")
                actions = await get(f"/api/runs/{gate_id}/pending-actions")
                digest = await get(f"/api/runs/{gate_id}/evidence-digest")
                attention = await get("/api/runs/fleet", {"needs_input": "true"})
                evidence["action_readback"] = {
                    "detail_status": detail["status"],
                    "detail_action_count": detail["pending_action_count"],
                    "fleet_needing_input": [r["id"] for r in attention["runs"]],
                    "pending_action_types": [a["action_type"] for a in actions],
                    "digest_status": digest["status"],
                    "digest_blockers": digest["blockers"],
                    "digest_facts_status": digest["graph_facts_status"],
                }
                params = {
                    "recent_hours": 24,
                    "repo_name": f"graph-decisions-api-repo-{gate_id}",
                    "limit": 1,
                }
                listed = await get("/api/runs", params)
                fleet = await get("/api/runs/fleet", params)
                evidence["list_filters"] = {
                    "params": params,
                    "list_ids": [r["id"] for r in listed["runs"]],
                    "fleet_ids": [r["id"] for r in fleet["runs"]],
                    "fleet_total": fleet["total_count"],
                }
                before = await get(f"/api/runs/{cli_id}/evidence-digest")
                outcome = await GraphRunDriver(app.state.session_factory, make_service).run(cli_id)
                after = await get(f"/api/runs/{cli_id}/evidence-digest")
                evidence["runner_capability"] = {
                    "family": before["agent_runner_type"],
                    "command": "codex",
                    "digest_before": before["runner_capability_status"],
                    "driver_completed": outcome.completed,
                    "driver_reason": outcome.blocked_reason,
                    "digest_after": after["runner_capability_status"],
                    "public_status_after": after["status"],
                }
            print(json.dumps(evidence, indent=2))
        finally:
            await app.state.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
