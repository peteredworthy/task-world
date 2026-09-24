from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from orchestrator.config.enums import RunStatus
from orchestrator.db import GraphOutboxModel, create_engine, create_session_factory, init_db
from orchestrator.graph_runtime.outbox import OutboxDispatcher
from tests.integration.test_graph_runner_recovery_dispatch import (
    _event_types,
    _events,
    _witnessed_fixture,
)
from tests.integration.test_graph_run_driver import (
    GradingAgent,
    WritingSubmitAgent,
    _create_graph_run,
    _driver,
    _init_repo,
    _routine,
    _run_status,
)

pytestmark = pytest.mark.slow


class CleanupDeferredDispatcher(OutboxDispatcher):
    """Use the real dispatcher while keeping cleanup effects pending for inspection."""

    async def dispatch_pending(
        self,
        limit: int | None = None,
        *,
        run_id: str | None = None,
        allowed_kinds: frozenset[str] | None = None,
    ) -> list[Any]:
        if allowed_kinds is not None:
            return await super().dispatch_pending(limit, run_id=run_id, allowed_kinds=allowed_kinds)
        pending = await self.pending_items(run_id=run_id)
        deliverable = frozenset(item.kind for item in pending if item.kind != "snapshot_cleanup")
        return await super().dispatch_pending(limit, run_id=run_id, allowed_kinds=deliverable)


async def test_driver_does_not_complete_while_required_snapshot_cleanup_is_pending(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "cross-protocol-pending-effects.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "cross-protocol-repo"
    _init_repo(repo)
    for key, value in (("user.name", "Test User"), ("user.email", "test@example.com")):
        subprocess.run(["git", "config", key, value], cwd=repo, check=True, capture_output=True)
    run_id = "cross-protocol-pending-effects"
    try:
        await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
        driver = _driver(
            sessions,
            repo=repo,
            agents={"worker": WritingSubmitAgent(), "verifier": GradingAgent("A")},
            dispatch_order=[],
            dispatcher_factory=CleanupDeferredDispatcher,
        )

        outcome = await driver.run(run_id)

        assert outcome.completed is False
        assert await _run_status(sessions, run_id) != RunStatus.COMPLETED
        async with sessions() as session:
            pending_cleanup = list(
                await session.scalars(
                    select(GraphOutboxModel).where(
                        GraphOutboxModel.run_id == run_id,
                        GraphOutboxModel.kind == "snapshot_cleanup",
                        GraphOutboxModel.status == "pending",
                    )
                )
            )
        assert pending_cleanup
    finally:
        await engine.dispose()


async def test_staged_output_cannot_finalize_without_completion_witness(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "cross-protocol-no-witness.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        fixture = await _witnessed_fixture(sessions, tmp_path, witness=False)
        before = await _events(sessions, "recovery-finalize-race")
        assert _event_types(before).count("runner_submission_staged") == 1
        assert _event_types(before).count("runner_completion_witnessed") == 0
        assert _event_types(before).count("callback_accepted") == 0
        output_count_before = _event_types(before).count("output_record_accepted")

        with pytest.raises(
            ValueError, match="runner completion and final boundary are not durably witnessed"
        ):
            await fixture.executor._completion.finalize_runner_execution(fixture.context)

        after = await _events(sessions, "recovery-finalize-race")
        assert _event_types(after).count("callback_accepted") == 0
        assert _event_types(after).count("output_record_accepted") == output_count_before
        assert _event_types(after).count("runner_execution_finalized") == 0
    finally:
        await engine.dispose()
