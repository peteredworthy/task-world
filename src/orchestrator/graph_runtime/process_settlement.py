"""Durable execution settlement and read-only exact-process observation."""

from __future__ import annotations

import asyncio
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import GraphExecutionBudget
from orchestrator.db import EventV2Model, RunModel
from orchestrator.graph import GraphProjection, execution_attempts_view, leases_view
from orchestrator.graph_runtime.process_observation import observe_reported_runner_process
from orchestrator.graph_runtime.process_ownership import RunnerProcessIdentity, RunnerProcessState
from orchestrator.workflow import GraphRunnerRuntimeObserved


async def inspect_execution_resource_settlement(
    session: AsyncSession,
    *,
    run_id: str,
    projection: GraphProjection,
) -> tuple[str, ...]:
    """Require durable post-cleanup receipts; an empty local registry proves nothing.

    Canonical facts bind each receipt to its exact measured attempt. Current
    OS observations are independently sampled without stopping any process.
    Missing or uninspectable evidence is a refusal, never guessed quiescence.
    """
    attempts = execution_attempts_view(projection)
    rows = (
        await session.scalars(
            select(EventV2Model)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_runner_runtime_observed",
            )
            .order_by(EventV2Model.position)
        )
    ).all()
    by_execution: dict[str, list[tuple[int, GraphRunnerRuntimeObserved]]] = defaultdict(list)
    finalizations = (
        await session.execute(
            select(
                EventV2Model.position,
                EventV2Model.payload,
            ).where(
                EventV2Model.aggregate_id == f"graph:{run_id}",
                EventV2Model.event_type.in_(
                    ("runner_execution_finalized", "task_builder_checkpointed")
                ),
            )
        )
    ).all()
    finalized_positions = {
        str(json.loads(payload)["payload"]["execution_id"]): int(position)
        for position, payload in finalizations
    }
    violations: list[str] = []
    if any(lease.state in {"active", "suspended"} for lease in leases_view(projection).values()):
        violations.append("active or suspended graph leases remain unsettled")
    for row in rows:
        try:
            observation = GraphRunnerRuntimeObserved.model_validate_json(row.payload)
        except ValidationError:
            violations.append("runner resource observation is invalid")
            continue
        if observation.run_id != run_id:
            violations.append("runner resource observation belongs to another run")
            continue
        by_execution[observation.execution_id].append((row.position, observation))
    for execution_id, attempt in attempts.items():
        observed_rows = by_execution.get(execution_id, [])
        observations = [observation for _, observation in observed_rows]
        if any(
            observation.node_id != attempt.node_id
            or observation.lease_id != attempt.lease_id
            or observation.lease_generation != attempt.lease_generation
            for observation in observations
        ):
            violations.append(f"resource receipt identity mismatch for {execution_id}")
            continue
        settlements = [
            (position, observation)
            for position, observation in observed_rows
            if observation.resource_settlement is not None
        ]
        if not settlements:
            violations.append(f"missing resource settlement for {execution_id}")
            continue
        settled_position, latest = settlements[-1]
        if (
            execution_id in finalized_positions
            and settled_position <= finalized_positions[execution_id]
        ):
            violations.append(
                f"resource settlement precedes finalized execution for {execution_id}"
            )
        if observed_rows[-1][0] != settled_position:
            violations.append(f"unsettled later runtime observation for {execution_id}")
        settlement = latest.resource_settlement
        assert settlement is not None
        roots = {
            RunnerProcessIdentity(
                observation.pid, observation.process_create_time, observation.command_sha256
            )
            for observation in observations
            if observation.pid is not None
            and observation.process_create_time is not None
            and observation.command_sha256 is not None
        }
        settled_roots = {
            RunnerProcessIdentity(root.pid, root.process_create_time, root.command_sha256)
            for root in settlement.reported_roots
        }
        if roots != settled_roots:
            violations.append(f"settlement omits or changes a reported root for {execution_id}")
        for identity in settled_roots:
            if not any(
                observation.state == "exact_identity_available"
                and (observation.pid, observation.process_create_time, observation.command_sha256)
                == (identity.pid, identity.create_time, identity.command_sha256)
                for observation in observations
            ):
                violations.append(f"missing durable reported-root identity for {execution_id}")
        if settlement.mode == "non_process_owning" and not any(
            observation.state == "non_process_owning" for observation in observations
        ):
            violations.append(f"missing supported non-process declaration for {execution_id}")
        for identity in sorted(
            roots | settled_roots, key=lambda value: (value.pid, value.create_time)
        ):
            state = await asyncio.to_thread(observe_reported_runner_process, identity)
            if state is not RunnerProcessState.GONE:
                violations.append(
                    f"reported root is {state.value}, not confirmed gone for {execution_id}"
                )
    if not attempts:
        violations.append("no measured execution resource settlements")
    return tuple(violations)


async def inspect_execution_settlement_limits(
    session: AsyncSession,
    *,
    run_id: str,
    projection: GraphProjection,
    batch_deadline_at: datetime,
) -> tuple[str, ...]:
    """A safe resource shutdown may still be too late to qualify its model case."""
    run = await session.get(RunModel, run_id)
    if run is None or "graph_execution_budget" not in run.config:
        return ("measured execution budget is unavailable",)
    try:
        policy = GraphExecutionBudget.model_validate(run.config["graph_execution_budget"])
    except ValidationError:
        return ("measured execution budget is invalid",)
    attempts = execution_attempts_view(projection)
    starts = [
        attempt.execution_started_at
        for attempt in attempts.values()
        if attempt.execution_started_at is not None
    ]
    if (
        not starts
        or policy.max_run_wall_seconds is None
        or policy.max_execution_wall_seconds is None
    ):
        return ("measured execution wall-clock limits are unavailable",)
    run_deadline = min(starts) + timedelta(seconds=policy.max_run_wall_seconds)
    violations: list[str] = []
    if len(attempts) > policy.max_runner_starts:
        violations.append("case runner-start count exceeded its sealed limit")
    if (
        policy.max_executions_per_node is None
        or policy.max_rejected_answers is None
        or policy.max_execution_rejected_answers is None
    ):
        violations.append("complete measured execution count limits are unavailable")
    node_starts = Counter(attempt.node_id for attempt in attempts.values())
    if policy.max_executions_per_node is not None and any(
        count > policy.max_executions_per_node for count in node_starts.values()
    ):
        violations.append("per-node runner-start count exceeded its sealed limit")
    rejected = sum(len(attempt.decision_answer_rejections) for attempt in attempts.values())
    if policy.max_rejected_answers is not None:
        if rejected > policy.max_rejected_answers:
            violations.append("case rejected-answer count exceeded its sealed limit")
        elif rejected >= policy.max_rejected_answers and all(
            attempt.state == "finalized" for attempt in attempts.values()
        ):
            violations.append("case finalized after its rejected-answer allowance was exhausted")
    if policy.max_execution_rejected_answers is not None:
        for execution_id, attempt in attempts.items():
            count = len(attempt.decision_answer_rejections)
            if count > policy.max_execution_rejected_answers:
                violations.append(
                    f"execution rejected-answer count exceeded its sealed limit for {execution_id}"
                )
            elif count >= policy.max_execution_rejected_answers and attempt.state == "finalized":
                violations.append(
                    f"execution finalized after its rejected-answer allowance was exhausted for {execution_id}"
                )
    rows = (
        await session.scalars(
            select(EventV2Model)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_runner_runtime_observed",
            )
            .order_by(EventV2Model.position)
        )
    ).all()
    for row in rows:
        try:
            observation = GraphRunnerRuntimeObserved.model_validate_json(row.payload)
        except ValidationError:
            violations.append("invalid execution settlement timing evidence")
            continue
        if observation.resource_settlement is None:
            continue
        attempt = attempts.get(observation.execution_id)
        if attempt is None or attempt.execution_started_at is None:
            violations.append("execution settlement has no durable start timestamp")
            continue
        execution_deadline = attempt.execution_started_at + timedelta(
            seconds=policy.max_execution_wall_seconds
        )
        deadline = min(execution_deadline, run_deadline, batch_deadline_at)
        if observation.timestamp >= deadline:
            violations.append(
                f"execution resource cleanup exceeded its deadline for {observation.execution_id}"
            )
    return tuple(violations)
