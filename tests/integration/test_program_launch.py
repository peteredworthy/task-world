"""Negative launches use grants from the same public service as the operator."""

from pathlib import Path
import sys

import pytest

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.db import ReliablePlanQualificationRepository
from tests.integration.git_helpers import _commit_file
from tests.integration.test_backend_program import install_program
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]


async def test_stale_wrong_version_and_incapable_launch_never_consume_a_grant(
    tmp_path: Path,
) -> None:
    h = await _make_joined_harness(tmp_path, None, scenario="launch")
    try:
        name = "feature-delivery"
        sha = install_program(tmp_path / "programs", name)
        h.app.state.routine_dirs = [(tmp_path / "programs", RoutineSource.LOCAL)]
        source = _commit_file(h.repo, "SPEC.md", "Add an acceptance check.", "Goal")
        settings = h.app.state.global_config
        endpoint = "/api/runs/reliable-plan-qualification"
        launch = dict(
            repo_name="project",
            branch="main",
            routine_id=name,
            agent_runner_type="codex_server",
            agent_runner_config={"model": "gpt-5.6-luna"},
        )
        request = {"interaction_contract": "coding-v1", "launch": launch}
        absent = await h.client.post(endpoint, json=request)
        assert absent.status_code == 422 and "acceptance" in absent.text
        executable = tmp_path / "check"
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        command = ProgramCommand(argv=[str(executable)])
        settings.program_commands = {"acceptance": command}
        malformed = await h.client.post(
            endpoint, json={**request, "interaction_contract": "coding-v2"}
        )
        assert malformed.status_code == 422
        valid = await h.client.post(endpoint, json=request)
        assert valid.status_code == 201, valid.text
        assert valid.json()["source_sha"] == source
        authorized = {**launch, "reliable_plan_qualification_reference": valid.json()["reference"]}
        # A grant the server issued for the earlier contract, as its store holds it.
        legacy = "rpq_" + "legacy" * 6
        async with h.app.state.session_factory() as session:
            facts = {"qualification": {"interaction_contract": "legacy"}}
            await ReliablePlanQualificationRepository(session).issue(legacy, facts)
            await session.commit()
        for _ in range(2):
            invalid = await h.client.post(
                "/api/runs",
                json={**launch, "reliable_plan_qualification_reference": legacy},
            )
            assert invalid.status_code == 422 and "grant differs" in invalid.text
        incapable = await h.client.post(
            "/api/runs",
            json={
                **authorized,
                "agent_runner_type": "cli_subprocess",
                "agent_runner_config": {"command": "unsupported"},
            },
        )
        assert incapable.status_code == 422 and "graph-capable" in incapable.text
        bad = await h.client.post(
            "/api/runs",
            json={**authorized, "config": {"acceptance_command_timeout_seconds": "180"}},
        )
        assert bad.status_code == 422
        assert bad.json()["detail"][0]["loc"] == [
            "body",
            "config",
            "acceptance_command_timeout_seconds",
        ]
        for change in (
            {"merge_strategy": "merge"},
            {"config": {"_program_commands": {}}},
            {"config": {"acceptance_command_timeout_seconds": 120}},
        ):
            altered = await h.client.post("/api/runs", json={**authorized, **change})
            assert altered.status_code == 422, altered.text
        settings.program_commands = {"acceptance": ProgramCommand(argv=[sys.executable, "-V"])}
        changed = await h.client.post("/api/runs", json=authorized)
        assert changed.status_code == 422 and "grant differs" in changed.text
        settings.program_commands = {"acceptance": command}
        assert (await h.client.get("/api/runs")).json()["runs"] == []
        created = await h.client.post("/api/runs", json=authorized)
        assert created.status_code == 201, created.text
        assert created.json()["routine_sha"] == sha
        assert (await h.client.post("/api/runs", json=authorized)).status_code == 409
        stale = await h.client.post(endpoint, json=request)
        assert stale.status_code == 201
        new_source = _commit_file(h.repo, "README.md", "Source moved.", "Advance source")
        for _ in range(2):
            outdated = await h.client.post(
                "/api/runs",
                json={**launch, "reliable_plan_qualification_reference": stale.json()["reference"]},
            )
            assert outdated.status_code == 422 and "grant differs" in outdated.text
        rid = created.json()["id"]
        assert [r["id"] for r in (await h.client.get("/api/runs")).json()["runs"]] == [rid]
        executable.chmod(0o644)
        forbidden = await h.client.post(f"/api/runs/{rid}/start")
        assert forbidden.status_code == 422 and "executable" in forbidden.text
        assert (await h.client.get(f"/api/runs/{rid}")).json()["status"] == "draft"
        print(rid, sha, source, new_source, forbidden.status_code)
    finally:
        await h.close()
