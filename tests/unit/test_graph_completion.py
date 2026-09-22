"""Focused behavior tests for the completion owner."""

from __future__ import annotations

import asyncio
from typing import cast

import pytest

from orchestrator.graph import GraphProjection, initial_projection
from orchestrator.graph_runtime.completion import (
    CompletionServices,
    GraphCompletionCoordinator,
)
from orchestrator.graph_runtime.dispatch import GraphDispatchContext


class ProjectionOnlyCompletionServices:
    """Only the first completion read is reachable in these negative cases."""

    def __init__(self, projection: GraphProjection) -> None:
        self.worktree_execution_lock = asyncio.Lock()
        self._projection = projection
        self.reads: list[str] = []

    async def read_projection(self, run_id: str) -> GraphProjection:
        self.reads.append(run_id)
        return self._projection


def _context() -> GraphDispatchContext:
    return GraphDispatchContext(
        run_id="run-1",
        node_id="worker-1",
        node_kind="worker",
        node_payload={},
        requirements=[],
        worktree_path="/tmp/worktree",
        lease_id="lease-1",
        lease_generation=1,
        execution_id="execution-1",
        base_snapshot_id="snapshot-1",
        dispatch_event_id="dispatch-1",
    )


@pytest.mark.asyncio
async def test_completion_owner_rejects_witness_without_durable_staging() -> None:
    services = ProjectionOnlyCompletionServices(initial_projection())
    owner = GraphCompletionCoordinator(cast(CompletionServices, services))

    with pytest.raises(ValueError, match="no staged callback to witness"):
        await owner.witness_runner_completion(_context(), worktree_lock_held=True)

    assert services.reads == ["run-1"]


@pytest.mark.asyncio
async def test_completion_owner_rejects_payload_resolution_without_durable_staging() -> None:
    services = ProjectionOnlyCompletionServices(initial_projection())
    owner = GraphCompletionCoordinator(cast(CompletionServices, services))

    with pytest.raises(ValueError, match="no staged callback"):
        await owner.resolve_staged_payload("run-1", "execution-1")

    assert services.reads == ["run-1"]
