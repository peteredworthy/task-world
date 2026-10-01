"""Read-only product lifecycle projection for graph runs.

The graph event stream decides applied lifecycle. Signal events describe pending
operator intent, and worktree commit events describe finalization. A narrow
historical row read only refuses missing graph history or explains an old
reopen marker; it never advances graph lifecycle.
"""

from __future__ import annotations

import json
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from orchestrator.config import PauseKind, pause_kind_for_reason
from orchestrator.db import EventV2Model, RunModel
from orchestrator.graph import decide_graph_lifecycle
from orchestrator.graph_runtime.lifecycle_acceptance import (
    has_pending_graph_activation,
    has_pending_graph_pause,
    has_pending_graph_stop,
    latest_graph_lifecycle_blocked_error,
)
from orchestrator.graph_runtime.store import (
    GraphEventStore,
    GraphReadModelUnavailable,
    graph_aggregate_id,
)


GraphPublicStatus = Literal[
    "draft",
    "active",
    "stopping",
    "paused",
    "cancelled",
    "failed",
    "finalizing",
    "finalization_failed",
    "completed",
    "blocked",
]


class GraphRunLifecycleView(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_state: str | None
    status: GraphPublicStatus
    pause_reason: str | None = None
    pause_kind: PauseKind | None = None
    resume_warnings: tuple[str, ...] = ()
    last_error: str | None = None
    pending_stop: bool = False
    pending_activation: bool = False
    finalization_receipt: bool = False
    available_actions: tuple[str, ...] = ()


def graph_public_actions(
    state: str | None,
    status: GraphPublicStatus,
    *,
    pending_stop: bool,
    pending_pause: bool,
    pending_activation: bool,
    missing_history_after_legacy_activity: bool,
) -> tuple[str, ...]:
    """Expose operator requests admitted by the kernel and signal boundary.

    Draft start seeds and starts the graph. A completed graph with no accepted
    commit receipt can retry finalization through resume without reopening it.
    """
    if missing_history_after_legacy_activity:
        return ()
    if pending_stop and status != "stopping":
        return ()
    if status in {"completed", "cancelled"}:
        return ()
    if status in {"finalizing", "finalization_failed"}:
        return ("resume",)
    if status == "blocked" and state != "failed":
        return ()
    if pending_activation and status in {"draft", "failed"}:
        return ()

    if status == "draft":
        if state in {None, "draft"}:
            return ("start",)
        if state == "queued" and decide_graph_lifecycle(state, "start").target_state:
            return ("start",)
        return ()
    if status == "stopping":
        if not pending_pause:
            return ()
        return (
            ("cancel",)
            if decide_graph_lifecycle(
                state or "draft", "cancel", actor_role="operator"
            ).target_state
            else ()
        )
    if state in {"pausing", "resuming", "cancelling"}:
        # These second edges are driven by quiescence and activation, not by
        # an operator repeating the initial request.
        return ()

    actions: list[str] = []
    for action in ("pause", "resume", "cancel"):
        decision = decide_graph_lifecycle(state or "draft", action, actor_role="operator")
        if decision.target_state is not None:
            actions.append(action)
    if pending_activation:
        actions = [action for action in actions if action != "resume"]
    return tuple(actions)


async def _current_dispatch_failure_reason(session: AsyncSession, run_id: str) -> str | None:
    """Read one bounded causal record only while its failed node remains current."""
    node_event = aliased(EventV2Model)
    node_id = func.json_extract(EventV2Model.payload, "$.payload.payload.failed_node_id")
    latest_node_position = (
        select(func.max(node_event.position))
        .where(
            node_event.aggregate_id == graph_aggregate_id(run_id),
            node_event.event_type == "node_state_changed",
            func.json_extract(node_event.payload, "$.payload.node_id") == node_id,
        )
        .correlate(EventV2Model)
        .scalar_subquery()
    )
    # A later ready/running/success/failure fact supersedes this disposition.
    # Select SQL substr before decoding, preserving the bounded public read.
    return await session.scalar(
        select(
            func.substr(func.json_extract(EventV2Model.payload, "$.payload.payload.reason"), 1, 512)
        )
        .join(
            node_event,
            (node_event.aggregate_id == EventV2Model.aggregate_id)
            & (node_event.position == latest_node_position),
        )
        .where(
            EventV2Model.aggregate_id == graph_aggregate_id(run_id),
            EventV2Model.event_type == "output_record_accepted",
            func.json_extract(EventV2Model.payload, "$.payload.record_type") == "failure_record",
            func.json_extract(EventV2Model.payload, "$.payload.payload.phase") == "dispatch",
            func.json_extract(EventV2Model.payload, "$.payload.payload.retryable") == 0,
            func.json_extract(node_event.payload, "$.payload.trigger") == "dispatch_failed",
            func.json_extract(node_event.payload, "$.payload.new_state") == "failed",
            node_event.position == EventV2Model.position + 1,
        )
        .order_by(EventV2Model.position.desc())
        .limit(1)
    )


async def read_graph_lifecycle_view(session: AsyncSession, run_id: str) -> GraphRunLifecycleView:
    """Combine canonical graph state with pending intent and commit receipts."""
    store = GraphEventStore(session)
    health = await store.read_bounded_graph_health(run_id, detail_limit=1)
    state = health.run_state
    failure_reason = None
    if state == "failed":
        failure_reason = await session.scalar(
            select(
                func.substr(func.json_extract(EventV2Model.payload, "$.payload.trigger"), 1, 512)
            )
            .where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                EventV2Model.event_type == "run_lifecycle_changed",
                func.json_extract(EventV2Model.payload, "$.payload.to_state") == "failed",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    pause_diagnostics: tuple[str | None, str | None] = (None, None)
    pause_version: int | None = None
    if state == "paused":
        pause_row = (
            await session.execute(
                select(
                    func.json_extract(EventV2Model.payload, "$.payload.trigger"),
                    func.json_extract(EventV2Model.payload, "$.payload.error_detail"),
                    EventV2Model.version,
                )
                .where(
                    EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                    EventV2Model.event_type == "run_lifecycle_changed",
                    func.json_extract(EventV2Model.payload, "$.payload.to_state") == "paused",
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        ).one_or_none()
        if pause_row is not None:
            pause_diagnostics = (pause_row[0], pause_row[1])
            pause_version = pause_row[2]
    historical_row = None
    if health.event_count == 0 or state == "failed":
        historical_row = (
            await session.execute(
                select(RunModel.status, RunModel.pause_reason).where(RunModel.id == run_id)
            )
        ).one_or_none()
    missing_history_after_legacy_activity = (
        health.event_count == 0
        and historical_row is not None
        and (historical_row.status != "draft" or historical_row.pause_reason is not None)
    )
    historical_reopen_marker = (
        state == "failed"
        and historical_row is not None
        and historical_row.pause_reason == "graph_operator_reopen"
    )

    finalization_completed_payload = await session.scalar(
        select(EventV2Model.payload)
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "run_worktree_commit_completed",
            func.json_extract(EventV2Model.payload, "$.commit_type") == "graph_run_finalization",
        )
        .order_by(EventV2Model.position.desc())
        .limit(1)
    )
    completed_receipt: object = (
        json.loads(finalization_completed_payload)
        if finalization_completed_payload is not None
        else None
    )
    receipt_tree = (
        cast(dict[str, object], completed_receipt).get("accepted_tree_sha")
        if isinstance(completed_receipt, dict)
        else None
    )
    finalization_receipt = isinstance(receipt_tree, str) and bool(receipt_tree)
    missing_receipt_tree_unrepairable = False
    if finalization_completed_payload is not None and not finalization_receipt:
        runner_tree_row = (
            await session.execute(
                select(
                    EventV2Model.position,
                    func.json_extract(EventV2Model.payload, "$.payload.final_tree_sha"),
                )
                .where(
                    EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                    EventV2Model.event_type == "runner_execution_finalized",
                )
                .order_by(EventV2Model.version.desc())
                .limit(1)
            )
        ).one_or_none()
        if runner_tree_row is not None:
            recoverable_tree = runner_tree_row[1]
        else:
            recoverable_tree = await session.scalar(
                select(func.json_extract(EventV2Model.payload, "$.accepted_tree_sha"))
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_finalization_baseline_accepted",
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        missing_receipt_tree_unrepairable = not (
            isinstance(recoverable_tree, str) and bool(recoverable_tree)
        )
    historical_receipt_error = (
        "Historical graph finalization receipt lacks accepted-tree evidence; manual repair is required"
        if missing_receipt_tree_unrepairable
        else "Historical graph finalization receipt lacks accepted-tree evidence; operator retry is required"
        if finalization_completed_payload is not None and not finalization_receipt
        else None
    )
    failed_payload = await session.scalar(
        select(EventV2Model.payload)
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "run_worktree_commit_failed",
            func.json_extract(EventV2Model.payload, "$.commit_type") == "graph_run_finalization",
        )
        .order_by(EventV2Model.position.desc())
        .limit(1)
    )
    failed_error = None
    if failed_payload is not None:
        decoded_failed: object = json.loads(failed_payload)
        failed_error = (
            str(cast(dict[str, object], decoded_failed).get("error") or "Graph finalization failed")
            if isinstance(decoded_failed, dict)
            else "Graph finalization failed"
        )
    finalization_error = (
        (historical_receipt_error or failed_error) if not finalization_receipt else None
    )
    pending_stop = await has_pending_graph_stop(session, run_id)
    pending_activation = await has_pending_graph_activation(session, run_id)
    pending_pause = await has_pending_graph_pause(session, run_id) if pending_stop else False
    blocked_error = await latest_graph_lifecycle_blocked_error(session, run_id)
    stop_error = (
        await latest_graph_lifecycle_blocked_error(
            session, run_id, signal_types=frozenset({"pause", "cancel"})
        )
        if pending_stop
        else None
    )
    if missing_history_after_legacy_activity:
        status: GraphPublicStatus = "blocked"
    elif health.event_count > 0 and not health.summaries_complete:
        status: GraphPublicStatus = "blocked"
    elif missing_receipt_tree_unrepairable:
        status = "blocked"
    elif pending_stop or state in {"pausing", "cancelling"}:
        status: GraphPublicStatus = "stopping"
    elif pending_activation and blocked_error:
        status = "blocked"
    elif state in {None, "draft", "queued"}:
        status = "draft"
    elif state in {"active", "resuming"}:
        status = "active"
    elif state == "paused":
        status = "paused"
    elif state == "cancelled":
        status = "cancelled"
    elif state == "failed":
        status = "failed"
    elif state == "completed":
        status = (
            "completed"
            if finalization_receipt
            else "finalization_failed"
            if finalization_error
            else "finalizing"
        )
    else:
        raise ValueError(f"unknown graph run state: {state}")

    actions = graph_public_actions(
        state,
        status,
        pending_stop=pending_stop,
        pending_pause=pending_pause,
        pending_activation=pending_activation,
        missing_history_after_legacy_activity=missing_history_after_legacy_activity,
    )
    if missing_history_after_legacy_activity:
        visible_error = (
            "Canonical graph history is missing for a previously active run; "
            "operator repair is required"
        )
    elif status == "blocked" and not health.summaries_complete:
        visible_error = "graph read model unavailable"
    elif status == "paused":
        visible_error = pause_diagnostics[1]
    elif status == "stopping":
        visible_error = stop_error
    elif status in {"finalization_failed", "blocked"} and finalization_error:
        visible_error = finalization_error
    elif status == "blocked":
        visible_error = blocked_error
    elif status == "failed":
        visible_error = (
            "Historical reopen marker was not accepted; send a new operator resume request"
            if historical_reopen_marker
            else failure_reason
        )
    else:
        visible_error = None
    if (
        health.summaries_complete
        and status in {"active", "stopping", "blocked"}
        and visible_error is None
    ):
        try:
            snapshot = await store.read_current_projection_snapshot(run_id)
        except GraphReadModelUnavailable:
            # Optional budget detail cannot hide the explicit unavailable summary.
            snapshot = None
        if (
            snapshot is not None
            and snapshot.run_state == "active"
            and snapshot.ready_nodes
            and not any(lease.get("state") == "active" for lease in snapshot.leases.values())
        ):
            accounting = await store.run_effort_accounting(run_id)
            if (
                accounting.remaining_run_allowance == 0
                and accounting.runner_start_limit is not None
            ):
                visible_error = f"graph_execution_budget_exhausted: runner starts {accounting.runner_execution_count}/{accounting.runner_start_limit}"
    if (
        health.summaries_complete
        and status in {"active", "stopping", "blocked", "failed"}
        and visible_error is None
    ):
        visible_error = await _current_dispatch_failure_reason(session, run_id)
    pause_kind = pause_kind_for_reason(pause_diagnostics[0]) if status == "paused" else None
    warnings = (
        ("Nothing has changed since this run blocked; resuming may block again.",)
        if pause_kind == "blocked" and pause_version == health.event_count
        else ((visible_error,) if pause_kind == "system_fault" and visible_error else ())
    )
    return GraphRunLifecycleView(
        run_state=state,
        pause_kind=pause_kind,
        resume_warnings=warnings,
        status=status,
        pause_reason=(pause_diagnostics[0] or "graph_paused") if status == "paused" else None,
        last_error=visible_error,
        pending_stop=pending_stop,
        pending_activation=pending_activation,
        finalization_receipt=finalization_receipt,
        available_actions=actions,
    )
