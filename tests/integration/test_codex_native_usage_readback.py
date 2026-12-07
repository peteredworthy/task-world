"""Native pipe messages reach the canonical graph usage API on every exit path."""

from __future__ import annotations

from dataclasses import replace
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import RunModel
from orchestrator.graph import FakeClock, SequentialIdGenerator, boundary_manifest_hash
from orchestrator.graph_runtime import GraphController, GraphDispatchContext, GraphEventStore
from orchestrator.graph_runtime.process_ownership import ExecutionCancellation
from orchestrator.runners import (
    RunnerExecutionCloseRequest,
    SubmissionAcknowledgement,
    SubmissionRejectedError,
)
from tests.integration.test_graph_usage_persistence import FailedUsageExecutor, _context, _event
from tests.unit.test_codex_native_usage_completion import NativePeerAgent


class NativeUsageExecutor(FailedUsageExecutor):
    """Direct executor with scripted failure disposition; usage writes are real."""

    async def _agent_died(self, context: GraphDispatchContext, reason: str) -> None:
        del context, reason

    async def _invalid_execution_contract(
        self,
        context: GraphDispatchContext,
        reason: str,
        *,
        cancellation: ExecutionCancellation | None = None,
    ) -> None:
        del context, reason, cancellation


@pytest.mark.graph_qualification
async def test_native_owned_rejected_failed_zero_and_missing_usage_reach_public_api(
    _shared_app_fixture: tuple[Any, Any, Any, Any, Any],
    tmp_path: Path,
) -> None:
    client, _, _, _, app = _shared_app_fixture
    sessions = app.state.session_factory
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    modes = ("owned", "rejected", "failed", "zero", "missing")
    contexts = {
        mode: replace(
            _context(),
            execution_id=f"native-{mode}",
            node_id=f"node-{mode}",
            lease_id=f"lease-{mode}",
            worktree_path=str(tmp_path / mode),
        )
        for mode in modes
    }
    async with sessions() as session:
        async with session.begin():
            session.add(
                RunModel(
                    id="usage-run",
                    repo_name="native-usage",
                    status="active",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
            events = []
            for mode, ctx in contexts.items():
                events.extend(
                    [
                        _event(
                            f"node-{mode}",
                            "node_created",
                            {"node_id": ctx.node_id, "kind": "worker", "state": "ready"},
                        ),
                        _event(
                            f"lease-{mode}",
                            "lease_granted",
                            {
                                "node_id": ctx.node_id,
                                "lease_id": ctx.lease_id,
                                "generation": ctx.lease_generation,
                                "execution_id": ctx.execution_id,
                                "expires_at": "2026-01-01T01:00:00+00:00",
                            },
                        ),
                        _event(
                            f"baseline-{mode}",
                            "runner_baseline_recorded",
                            {
                                "execution_id": ctx.execution_id,
                                "node_id": ctx.node_id,
                                "lease_id": ctx.lease_id,
                                "lease_generation": ctx.lease_generation,
                                "baseline_snapshot_id": f"snapshot-{mode}",
                                "baseline_tree_sha": "a" * 40,
                                "entries": [],
                                "boundary_hash": boundary_manifest_hash("a" * 40, []),
                            },
                        ),
                    ]
                )
            await GraphEventStore(session).append_events("usage-run", 0, events)

    observations = []

    async def observe(ctx: GraphDispatchContext, result: Any) -> None:
        observations.append(ctx.execution_id)

    for mode, ctx in contexts.items():
        directory = Path(ctx.worktree_path)
        directory.mkdir()
        agent = NativePeerAgent(
            directory,
            terminal="interrupted"
            if mode in {"owned", "rejected"}
            else "failed"
            if mode == "failed"
            else "completed",
            zero=mode == "zero",
            report=mode != "missing",
        )
        executor = NativeUsageExecutor(
            sessions,
            controller,
            object(),
            worktree_path=directory,
            artifact_store=FilesystemArtifactStore(directory / "artifacts"),
            on_agent_usage=observe,
        )

        async def submit(
            context: GraphDispatchContext,
            grades: list[Any],
            outputs: list[dict[str, object]] | None,
        ) -> None:
            del grades, outputs
            if mode == "rejected":
                raise SubmissionRejectedError(
                    SubmissionAcknowledgement(
                        disposition="rejected",
                        message="environment blocked",
                        rejection_category="validation_environment_blocked",
                    )
                )
            await agent.request_execution_close(
                RunnerExecutionCloseRequest(
                    execution_id=context.execution_id,
                    close_request_id=f"close-{mode}",
                    remaining_seconds=5,
                )
            )

        executor._general_submission_override = submit
        executor._managed_execution_override = False
        await executor._run_agent(ctx, agent)
        assert agent.processes[0].returncode is not None

    # Callback delivery is once per physical execution, including exceptional
    # exits. Repeated cumulative messages never create additional usage facts.
    assert observations == [ctx.execution_id for ctx in contexts.values()]
    response = await client.get("/api/runs/usage-run/trace")
    assert response.status_code == 200, response.text
    by_execution = {entry["execution_id"]: entry for entry in response.json()["executions"]}
    assert by_execution["native-missing"]["usage"] is None
    zero = by_execution["native-zero"]["usage"]
    assert zero["input_tokens"] == zero["output_tokens"] == 0
    assert zero["recorded_models"] == 1
    for mode in ("owned", "rejected", "failed"):
        usage = by_execution[f"native-{mode}"]["usage"]
        assert usage["complete"] is True
        assert usage["recorded_models"] == 1
        assert usage["model"] == "resolved-native-model"
        assert usage["input_tokens"] == 100
        assert usage["output_tokens"] == 40
        assert usage["cache_read_tokens"] == 30
        assert usage["cache_write_tokens"] == 5
        assert usage["reasoning_output_tokens"] == 10
        assert usage["cost_usd"] is None
    rollup = await client.get("/api/runs/cost-rollup", params={"run_id": "usage-run"})
    assert rollup.status_code == 200, rollup.text
    rows = rollup.json()["rows"]
    assert len(rows) == 1
    assert rows[0]["execution_count"] == 4
    assert rows[0]["gen_ai_usage_input_tokens"] == 300
    assert rows[0]["gen_ai_usage_output_tokens"] == 120
    assert rows[0]["gen_ai_usage_reasoning_output_tokens"] == 30
    assert rows[0]["has_rate_missing"] is True

    (tmp_path / "native-usage-api-proof.json").write_text(
        json.dumps(
            {
                "trace_status": response.status_code,
                "trace": response.json(),
                "rollup_status": rollup.status_code,
                "rollup": rollup.json(),
                "once_only_publications": observations,
            },
            indent=2,
        )
        + "\n"
    )
