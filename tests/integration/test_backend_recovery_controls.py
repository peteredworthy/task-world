"""Reading more evidence grants neither another answer type nor an edit."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import sys
from typing import Any

from pydantic import ValidationError
import pytest

from orchestrator.config import RoutineConfig
from orchestrator.runners import ExecutionContext
from tests.integration.git_helpers import _git
from tests.integration.prepared_journeys import Grade, program_app
from tests.unit.graph_program_harness import ProgramRun, Turn, routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(90)]


async def test_an_escalation_reads_a_private_copy_and_only_its_plan_leaves_it(
    tmp_path: Path,
) -> None:
    routine = routine_source("feature-delivery-fixed")
    routine["graph"].update(revision_budget=2, escalation_history=True)
    commands = {name: [sys.executable, "-V"] for name in ("base-check", "acceptance")}
    planner: list[ExecutionContext] = []
    resumed: asyncio.Future[tuple[str, dict[str, str]]] = asyncio.Future()

    def reject(turn: Turn) -> Any:
        if turn.kind == "verifier":
            grade = ("F", f"END-{len(run.seen(turn.node))}")
            return {item.partition(":")[0]: grade for item in turn.context.requirements}
        turn.files["base.txt"] = f"draft-{len(run.seen(turn.node))}\n".encode()

    async def play(context: ExecutionContext, checkout: Path, _grade: Grade) -> Any:
        if context.node_role == "escalation_planner":
            planner.append(context)
            assert (checkout / "base.txt").read_text() == "draft-2\n"
            # An in-process collaborator is not subject to the Codex sandbox. Its
            # changes to the disposable checkout still cannot reach the next writer.
            (checkout / "unapproved.txt").write_text("escalation cannot publish this")
            return {
                "recovery_plan": {
                    "action": "retry",
                    "responsible_actor": "escalation_planner",
                    "graph_changes": [],
                    "reason": "FIX-BASE using the exact required line.",
                }
            }
        found = {p.name: p.read_text() for p in checkout.glob("*.txt")}
        resumed.set_result((context.prompt, found))
        await asyncio.Event().wait()

    async with program_app(tmp_path, play, routine, commands) as app:
        await app.create()
        readme = (app.harness.repo / "README.md").read_bytes()
        run = ProgramRun(
            RoutineConfig.model_validate(routine), commands, seed_files={"README.md": readme}
        )
        escalation = "escalate-worker-delivery-base"
        run.start().drive(reject, before=escalation)
        await app.adopt(run)
        prompt, found = await app.reach(resumed)
        assert "FIX-BASE" in prompt
        assert found == {"base.txt": "draft-2\n"}
        (context,) = planner
        assert context.repository_read_only and context.graph_patch_callback is None
        assert context.submission_contract
        assert [o.port for o in context.submission_contract.outputs] == ["recovery_plan"]
        worktree = Path((await app.get(""))["worktree_path"])
        assert Path(context.working_dir) != worktree
        assert not Path(context.working_dir).exists()
        assert "unapproved.txt" not in _git(["ls-files", "-co"], worktree)
        trace = await app.get(f"/graph/executions/{context.execution_id}/trace")
        digest = "sha256:" + hashlib.sha256(context.prompt.encode()).hexdigest()
        assert trace["packet"]["content_hash"] == digest
        assert [r["prompt_disposition"] for r in trace["bound_records"]["prior_reviews"]] == [
            "included"
        ]


async def test_incompatible_second_receiver_cannot_create_a_run(tmp_path: Path) -> None:
    routine = routine_source("read-inventory")
    receiver = {"from": "read.data", "contract": "count"}
    routine["graph"]["nodes"]["summarize"]["inputs"]["other"] = receiver
    with pytest.raises(ValidationError, match="incompatible receivers for read.data"):
        RoutineConfig.model_validate(routine)

    async def play(*_args: Any) -> None:
        raise AssertionError("no agent may start")

    async with program_app(tmp_path, play, routine, {}) as app:
        client = app.harness.client
        created = await client.post("/api/runs", json=app.body)
        assert created.status_code == 404 and created.json()["error"] == "routine_not_found"
        assert (await client.get("/api/runs")).json()["runs"] == []
