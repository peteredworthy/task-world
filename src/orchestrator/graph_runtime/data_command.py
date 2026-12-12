"""Run a frozen program command with the check supervisor and checkout owner."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, NoReturn, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.artifacts import ArtifactStore
from orchestrator.config import ProgramCommand, program_digest
from orchestrator.db import EventV2Model
from orchestrator.graph import ProgramCommandReceipt, program_passthrough, FileStateRecord
from orchestrator.graph_runtime.check_execution import (
    CheckWorkspaceExecutionRequest,
    WorktreeBoundary,
    execute_check_workspace,
)
from orchestrator.graph_runtime.check_ownership import CheckWorkspaceOwnership
from orchestrator.graph_runtime.errors import GraphRuntimeError
from orchestrator.workflow import GraphFinalizationBaselineAccepted


class DataCommandError(GraphRuntimeError, ValueError):
    """A command failed to establish a publishable observation."""


async def data_command_baseline(
    session: AsyncSession, run_id: str, worktree: str
) -> GraphFinalizationBaselineAccepted:
    """Load only the launch snapshot. Never infer authority from a mutable checkout."""
    rows = await session.scalars(
        select(EventV2Model.payload)
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "graph_finalization_baseline_accepted",
        )
        .limit(2)
    )
    values = list(rows)
    if len(values) != 1:
        raise DataCommandError("data command requires one accepted launch snapshot")
    baseline = GraphFinalizationBaselineAccepted.model_validate_json(values[0])
    if baseline.run_id != run_id or baseline.worktree_path != worktree:
        raise DataCommandError("data command launch snapshot belongs to a different worktree")
    return baseline


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DataCommandError("duplicate JSON property")
        result[key] = value
    return result


def _nonfinite(_value: str) -> NoReturn:
    raise DataCommandError("non-finite JSON number")


def _observation(stdout: str) -> dict[str, Any]:
    value: object = json.loads(stdout, object_pairs_hook=_unique_keys, parse_constant=_nonfinite)
    if not isinstance(value, dict):
        raise DataCommandError("expected one JSON object")
    output = cast(dict[str, Any], value)
    # Reject overflow to infinity and unpaired escaped Unicode surrogates.
    json.dumps(output, allow_nan=False, ensure_ascii=False).encode()
    return output


async def execute_program_command(
    *,
    baseline: GraphFinalizationBaselineAccepted,
    operation: dict[str, Any],
    inputs: dict[str, dict[str, Any]],
    execution_id: str,
    snapshot_id: str,
    store: ArtifactStore,
    worktree_boundary: WorktreeBoundary | None = None,
    process_group_signaler: Callable[[int, int], None] | None = None,
    ownership: CheckWorkspaceOwnership | None = None,
    candidate: FileStateRecord | None = None,
) -> tuple[dict[str, Any], ProgramCommandReceipt]:
    commit, tree, ref = baseline.head_commit, baseline.accepted_tree_sha, "HEAD"
    if operation.get("handler") != "command":
        raise DataCommandError("missing explicit command binding")
    if operation.get("accepted_candidate"):
        if (
            candidate is None
            or not candidate.git
            or not candidate.git.commit_sha
            or not candidate.git.ref
            or not candidate.git.tree_sha
            or candidate.snapshot_id != snapshot_id
        ):
            raise DataCommandError("missing exact integration checkout")
        commit, tree, ref = candidate.git.commit_sha, candidate.git.tree_sha, candidate.git.ref
    elif snapshot_id != "routine-snapshot" or candidate is not None:
        raise DataCommandError("data command requires an explicitly bound launch snapshot")
    command = ProgramCommand.model_validate(operation.get("command"))
    stdin = json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    observation = program_passthrough(operation, inputs)
    invoked = observation is None
    stdout_ref = stderr_ref = None
    duration = 0
    if observation is None:
        request = CheckWorkspaceExecutionRequest(
            source_worktree_path=baseline.worktree_path,
            invocation=command.argv,
            command_text=operation["binding"],
            shell=False,
            timeout_seconds=command.timeout_seconds,
            snapshot_id=snapshot_id,
            snapshot_ref=ref,
            expected_commit_sha=commit,
            expected_tree_sha=tree,
            data_stdin=stdin,
            max_output_bytes=command.max_output_bytes,
        )
        try:
            result = await execute_check_workspace(
                request,
                store,
                worktree_boundary=worktree_boundary,
                process_group_signaler=process_group_signaler,
                process_environment=command.environment,
                ownership=ownership,
            )
        except ValueError as exc:
            raise DataCommandError(f"data command refused: {exc}") from exc
        duration = result.duration_ms
        diagnostic = ""
        if result.stderr_output:
            stderr_ref = result.stderr_ref or await store.put(
                result.stderr_output.encode(), media_type="text/plain", encoding="utf-8"
            )
            diagnostic = f" (stderr {stderr_ref.storage_uri})"
        if result.process_launch_error is not None:
            raise DataCommandError(f"data command launch failed{diagnostic}")
        if result.status == "timeout":
            raise DataCommandError(
                f"data command timeout after {command.timeout_seconds}s{diagnostic}"
            )
        if result.status != "passed" or result.exit_code != 0:
            raise DataCommandError(f"data command exit {result.exit_code}{diagnostic}")
        try:
            observation = _observation(result.stdout_output)
        except (ValueError, RecursionError) as exc:
            raise DataCommandError(
                f"data command requires one valid JSON object{diagnostic}"
            ) from exc
        stdout_ref = await store.put(
            result.stdout_output.encode(), media_type="application/json", encoding="utf-8"
        )
    return observation, ProgramCommandReceipt(
        source="data_command" if invoked else "condition_passthrough",
        binding=operation["binding"],
        command_sha256=program_digest(command.model_dump(mode="json")),
        execution_id=execution_id,
        input_sha256=program_digest(inputs),
        output_sha256=program_digest(observation),
        snapshot_id=snapshot_id,
        commit_sha=commit,
        tree_sha=tree,
        duration_ms=duration,
        exit_code=0 if invoked else None,
        stdout_ref=stdout_ref,
        stderr_ref=stderr_ref,
    )
