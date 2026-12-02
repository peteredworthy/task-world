"""Installed Codex submits work through an authenticated Orchestrator run."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
from typing import Any
from uuid import uuid4

from httpx import AsyncClient
import pytest

from tests.integration.codex_cli_loopback import LoopbackPatchModel
from tests.integration.embedded_orchestrator import running_graph_app
from tests.integration.git_helpers import _commit_file, _init_repo


async def _settled_run(client: AsyncClient, run_path: str) -> dict[str, Any]:
    async with asyncio.timeout(45):
        while True:
            response = await client.get(run_path)
            response.raise_for_status()
            run = response.json()
            if run["status"] in {"completed", "failed", "cancelled", "paused"}:
                return run
            await asyncio.sleep(0.1)


@pytest.mark.e2e
@pytest.mark.timeout(75)
@pytest.mark.skipif(shutil.which("codex") is None, reason="requires the installed Codex CLI")
async def test_installed_codex_submits_an_authorized_patch_and_observes_its_receipt(
    tmp_path: Path,
) -> None:
    nonce = uuid4().hex
    patch_id = f"patch-{nonce}"
    node_id = f"check-{nonce}"
    repo = tmp_path / "repos" / "fixture"
    repo.mkdir(parents=True)
    _init_repo(repo)
    _commit_file(repo, "expected.txt", f"{nonce}\n", "Add expected check input")
    provider = LoopbackPatchModel(
        {
            "patch_id": patch_id,
            "base_graph_position": 0,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": node_id,
                        "kind": "check",
                        "role": "auto_verify",
                        "state": "planned",
                        "command_definition": {
                            "id": node_id,
                            "argv": ["grep", "-Fxq", nonce, "expected.txt"],
                        },
                    },
                }
            ],
        }
    )
    async with running_graph_app(tmp_path, provider.install) as client:
        response = await client.post(
            "/api/runs",
            json={
                "repo_name": repo.name,
                "branch": "main",
                "routine_embedded": {
                    "id": "codex-cli-graph",
                    "name": "Codex CLI graph",
                    "steps": [
                        {
                            "id": "plan",
                            "kind": "planner",
                            "title": "Add an acceptance check",
                            "available_tools": ["submit_graph_patch"],
                        }
                    ],
                },
                "config": {"graph_execution_budget": {"max_runner_starts": 3}},
                "agent_runner_type": "cli_subprocess",
                "agent_runner_config": provider.runner_config(str(client.base_url).rstrip("/")),
            },
        )
        assert response.status_code == 201, response.text
        run_path = f"/api/runs/{response.json()['id']}"
        digest = await client.get(f"{run_path}/evidence-digest")
        digest.raise_for_status()
        assert digest.json()["runner_capability_status"] == "supported"
        response = await client.post(f"{run_path}/start")
        assert response.status_code == 202, response.text
        run = await _settled_run(client, run_path)
        assert run["status"] == "completed", (
            run["pause_reason"],
            run["last_error"],
            provider.graph_tool_lists,
            provider.tool_results,
        )
        assert provider.models_requested == [provider.model, provider.model]
        assert provider.graph_tool_lists == [["submit_graph_patch"], ["submit_graph_patch"]]
        (receipt,) = provider.tool_results
        expected = f"graph patch {patch_id} accepted; successor planner nodes: []"
        assert json.loads(receipt.split("Output:\n", 1)[1]) == {"result": expected}

        patches = await client.get(f"{run_path}/graph/patches")
        patches.raise_for_status()
        (accepted,) = patches.json()["attempts"]
        assert accepted["patch_id"] == patch_id
        assert accepted["proposed_by_node_id"] == "planner-plan"
        assert accepted["status"] == "accepted"
        assert accepted["created_node_ids"] == [node_id]
        check = await client.get(f"{run_path}/graph/nodes/{node_id}?payload_mode=full")
        check.raise_for_status()
        assert check.json()["state"] == "completed"
        (result,) = check.json()["output_records"]
        assert result["record_type"] == "check_result"
        assert result["value"]["command_id"] == node_id
        assert result["value"]["status"] == "passed"
        digest = await client.get(f"{run_path}/evidence-digest")
        digest.raise_for_status()
        assert digest.json()["runner_capability_status"] == "supported"
