"""Frozen model-evaluation preflight and independent result readback."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import secrets
from typing import Annotated, Any, Literal, Self, cast

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.deps import (
    ReliablePlanQualifier,
    get_codex_models_fn,
    get_global_config,
    get_reliable_plan_qualifier,
    get_session,
)
from orchestrator.config import GlobalConfig
from orchestrator.db import EventV2Model, GraphOutboxModel, RunModel, commit_with_event_outbox
from orchestrator.graph import (
    CandidateRecord,
    FileStateRecord,
    ReliablePlanQualificationGrant,
    file_state_records_view,
    output_record_payloads_view,
)
from orchestrator.graph import canonical_decision_v1_model_evaluation_manifest
from orchestrator.graph import canonical_decision_v1_reliable_plan_scenario_manifest
from orchestrator.graph_runtime import (
    EvaluationAdmissionError,
    EvaluationCaseId,
    EvaluationCaseSource,
    GraphEventStore,
    evaluation_case_config,
    evaluation_hash,
    frozen_evaluation_card,
    frozen_evaluation_fixture,
    issue_evaluation_batch,
    read_graph_lifecycle_view,
    read_bound_evaluation_run,
    read_recorded_evaluation_verdict,
    inspect_frozen_evaluation_source,
    issue_reliable_plan_qualification,
    inspect_execution_resource_settlement,
    inspect_execution_settlement_limits,
)
from orchestrator.graph_runtime import (
    EvaluationOracleVerdict,
    evaluate_evaluation_records,
    inspect_evaluation_tree_async,
)


router = APIRouter(prefix="/api/runs/reliable-plan-evaluation", tags=["model-evaluation"])


def get_evaluation_clock() -> Callable[[], datetime]:
    """Composition-root default; tests inject a clock without patching time."""
    return lambda: datetime.now(UTC)


class EvaluationPreflightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    card_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    selected_runner_type: Literal["codex_server"]
    cases: tuple[EvaluationCaseSource, ...] = Field(min_length=5, max_length=5)

    @model_validator(mode="after")
    def _unique_cases(self) -> Self:
        if len({case.case_id for case in self.cases}) != 5:
            raise ValueError("preflight requires all five distinct cases")
        return self


@router.get("/manifest")
async def model_evaluation_manifest() -> dict[str, Any]:
    card = frozen_evaluation_card()
    return {**card, "card_sha256": evaluation_hash(card)}


@router.post("/preflight", status_code=201)
async def model_evaluation_preflight(
    request: EvaluationPreflightRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    clock: Annotated[Callable[[], datetime], Depends(get_evaluation_clock)],
    codex_models_fn: Annotated[Callable[[], list[str]], Depends(get_codex_models_fn)],
    qualifier: Annotated[ReliablePlanQualifier, Depends(get_reliable_plan_qualifier)],
) -> dict[str, Any]:
    if request.card_sha256 != evaluation_hash(frozen_evaluation_card()):
        raise HTTPException(status_code=422, detail="frozen evaluation card identity mismatch")
    card = canonical_decision_v1_model_evaluation_manifest()
    available = set(await asyncio.to_thread(codex_models_fn))
    required = {
        assignment.model
        for assignment in (
            card.arm.planner,
            card.arm.discovery_worker,
            card.arm.implementation_worker,
            card.arm.correction_worker,
            card.arm.verifier,
            card.arm.successor_planner,
        )
    }
    if not required.issubset(available):
        raise HTTPException(
            status_code=422,
            detail="frozen evaluation arm unavailable; missing models: "
            + ", ".join(sorted(required - available)),
        )
    try:
        repos_root = config.paths.get_repos_path().resolve()
        for source in request.cases:
            source_path = repos_root / source.repo_name
            if source_path.resolve().parent != repos_root or source_path.is_symlink():
                raise EvaluationAdmissionError(
                    "evaluation repository escapes configured repository root"
                )
            await asyncio.to_thread(
                inspect_frozen_evaluation_source,
                source_path,
                source.case_id,
                source.branch,
            )
        manifest = canonical_decision_v1_reliable_plan_scenario_manifest()
        with TemporaryDirectory(prefix="orchestrator-model-evaluation-qualification-") as temporary:
            qualified = await qualifier(manifest, root=Path(temporary).resolve())
        batch = await issue_evaluation_batch(
            session,
            sources=request.cases,
            repos_root=config.paths.get_repos_path(),
            now=clock(),
        )
        regular_grants: dict[EvaluationCaseId, ReliablePlanQualificationGrant] = {}
        for case in batch.cases:
            regular_grants[case.case_id] = await issue_reliable_plan_qualification(
                session,
                manifest,
                qualified.projection,
                qualified.accepted_receipt_record_id,
                reference_factory=lambda: secrets.token_urlsafe(32),
            )
    except (EvaluationAdmissionError, OSError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await commit_with_event_outbox(session)
    requests: list[dict[str, Any]] = []
    for case in batch.cases:
        fixture = frozen_evaluation_fixture(case.case_id)
        requests.append(
            {
                "case_id": case.case_id,
                "create_request": {
                    "repo_name": case.repo_name,
                    "branch": case.branch,
                    "routine_embedded": fixture.routine,
                    "config": evaluation_case_config(case.case_id),
                    "agent_runner_type": request.selected_runner_type,
                    "agent_runner_config": {},
                    "reliable_plan_evaluation_reference": case.reference,
                    "reliable_plan_qualification_reference": regular_grants[case.case_id].reference,
                },
            }
        )
    return {
        "batch": batch.model_dump(mode="json"),
        "case_requests": requests,
        "requires_reliable_plan_qualification_reference": False,
        "model_execution_started": False,
    }


@router.get("/results/{run_id}", response_model=EvaluationOracleVerdict)
async def read_model_evaluation_result(
    run_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> EvaluationOracleVerdict:
    try:
        receipt = await read_recorded_evaluation_verdict(session, run_id=run_id)
    except EvaluationAdmissionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if receipt is None:
        raise HTTPException(status_code=409, detail="evaluation verdict not yet recorded")
    return receipt.verdict


async def compute_model_evaluation_result(
    run_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_evaluation_clock)],
) -> EvaluationOracleVerdict:
    try:
        admission = await read_bound_evaluation_run(session, run_id=run_id, now=clock())
    except EvaluationAdmissionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if admission is None:
        raise HTTPException(status_code=422, detail="run is not bound to a frozen evaluation case")
    run = await session.get(RunModel, run_id)
    assert run is not None
    if not run.worktree_path:
        raise HTTPException(status_code=409, detail="evaluation has no prepared worktree")
    store = GraphEventStore(session)
    projection, _, _ = await store.load_projection_with_tail(run_id)
    events = await store.read_run(run_id)
    lifecycle = await read_graph_lifecycle_view(session, run_id)
    receipt_rows = (
        await session.scalars(
            select(EventV2Model)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "run_worktree_commit_completed",
            )
            .order_by(EventV2Model.position)
        )
    ).all()
    accepted_tree: str | None = None
    for row in receipt_rows:
        value = cast(dict[str, Any], json.loads(row.payload))
        if value.get("commit_type") == "graph_run_finalization":
            tree = value.get("accepted_tree_sha")
            accepted_tree = tree if isinstance(tree, str) else None
    verdict = evaluate_evaluation_records(
        admission.case_id,
        projection,
        events,
        public_status=lifecycle.status,
        accepted_tree_sha=accepted_tree,
    )
    violations = list(verdict.violations)
    violations.extend(
        await inspect_execution_settlement_limits(
            session,
            run_id=run_id,
            projection=projection,
            batch_deadline_at=admission.batch_deadline_at,
        )
    )
    violations.extend(
        await inspect_execution_resource_settlement(
            session,
            run_id=run_id,
            projection=projection,
        )
    )
    if admission.batch_runner_starts > 80 or admission.batch_rejected_answers > 160:
        violations.append("batch canonical usage exceeded the frozen card")
    if any(
        event.timestamp > admission.batch_deadline_at
        for event in events
        if event.event_type
        in {"runner_baseline_recorded", "decision_answer_rejected", "runner_execution_finalized"}
    ):
        violations.append("measured execution evidence exceeds the batch deadline")
    tree = accepted_tree
    if admission.case_id in {"verifier-negative", "correction"}:
        records = output_record_payloads_view(projection)
        file_states = file_state_records_view(projection)
        trees = {
            state.git.tree_sha
            for candidate in records.values()
            if isinstance(candidate, CandidateRecord)
            and candidate.record_id in verdict.fault_candidate_record_ids
            for state_id in (
                *candidate.file_state_record_ids,
                *candidate.value.file_state_record_ids,
                candidate.file_state_record_id,
                candidate.value.file_state_record_id,
            )
            for state in (file_states.get(state_id) if state_id is not None else None,)
            if isinstance(state, FileStateRecord) and state.git is not None and state.git.tree_sha
        }
        if len(trees) != 1:
            violations.append(
                "failure report is not bound to one exact defective candidate Git tree"
            )
        else:
            fault_tree = next(iter(trees))
            violations.extend(
                await inspect_evaluation_tree_async(
                    Path(run.worktree_path),
                    admission.case_id,
                    fault_tree,
                    negative_candidate=True,
                )
            )
            if admission.case_id == "verifier-negative":
                tree = fault_tree
    if tree is not None:
        violations.extend(
            await inspect_evaluation_tree_async(
                Path(run.worktree_path),
                admission.case_id,
                tree,
                negative_candidate=admission.case_id == "verifier-negative",
            )
        )
    else:
        violations.append("no exact Git tree is available for independent inspection")
    pending = await session.scalar(
        select(GraphOutboxModel.outbox_id)
        .where(
            GraphOutboxModel.run_id == run_id,
            GraphOutboxModel.status.in_(("pending", "dispatching")),
        )
        .limit(1)
    )
    if pending is not None:
        violations.append("graph effects remain pending")
    return verdict.model_copy(update={"passed": not violations, "violations": tuple(violations)})
