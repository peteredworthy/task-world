"""Authoritative, bounded validation gates for mutating graph submissions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter, sleep
from typing import Protocol, Any, Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from orchestrator.git import git_command
from orchestrator.graph import (
    MAX_EVENT_ENVELOPE_BYTES,
    GraphProjection,
    classify_write_worker_semantics,
    edges_view,
)
from orchestrator.graph_runtime.errors import (
    InvalidExecutionContractError,
    ProcessQuiescenceError,
    SubmissionQualityGateError,
    WorktreeSettlementError,
)
from orchestrator.graph_runtime.gate_ownership import GateOwnership
from orchestrator.graph_runtime.owned_workspace_paths import (
    create_owned_workspace_root,
    remove_unstarted_owned_workspace,
)
from orchestrator.graph_runtime.semantic_workspace_ownership import SemanticWorkspaceOwnership
from orchestrator.graph_runtime.snapshot_checkout import (
    SnapshotCheckoutError,
    verify_checkout_tree,
)
from orchestrator.runners import parse_health_check_command

SUBMISSION_GATE_OUTPUT_BYTES = 16 * 1024
SUBMISSION_GATE_TIMEOUT_SECONDS = 180.0
PROJECT_SUBMISSION_GATE_TIMEOUT_SECONDS = 600.0
SUBMISSION_GATE_WORKSPACE_SETUP_TIMEOUT_SECONDS = 15.0
SUBMISSION_GATE_WORKSPACE_CLEANUP_TIMEOUT_SECONDS = 15.0
_WORKTREE_COMMAND_RETRY_DELAYS_SECONDS = (0.05, 0.1, 0.2, 0.4)
SUBMISSION_GATE_MAX_COMMANDS = 8
SUBMISSION_GATE_MAX_COMMAND_CHARS = 8_192
SUBMISSION_GATE_MAX_FAILED_TEST_IDS = 64
SUBMISSION_GATE_DIAGNOSTIC_CHARS = 2_048
PROJECT_HOST_VALIDATION_SOURCE = "project_host_validation_command"
SUPERVISOR_LAUNCH_ERROR_OFFSET = 1_000
_INLINE_VALIDATION_WITNESS_BYTES = MAX_EVENT_ENVELOPE_BYTES // 2
_WITNESS_COMMAND_PREVIEW_BYTES = 256

logger = logging.getLogger(__name__)


class _GateWorkspaceNotStartedError(SubmissionQualityGateError):
    """Snapshot validation failed before Git could create a worktree."""


# Keep the session leader alive after the command exits. Its unreaped PID
# reserves the process-group identity while the owner tears down descendants.
# A dedicated pipe carries the command's actual exit code, without mixing it
# into user output or relying on the supervisor's eventual SIGKILL status.
_GATE_SUPERVISOR_CODE = """\
import errno, os, subprocess, sys
status_fd = int(sys.argv[1])
control_fd = int(sys.argv[2])
# Some event loops leave duplicate subprocess transport descriptors inherited
# across exec. Keep only the command's standard streams and the two explicit
# ownership pipes, or those duplicates prevent output EOF while this process
# waits for the owner to release it. Enumerate open descriptors instead of
# iterating to RLIMIT_NOFILE, which can be extremely large.
for descriptor_directory in ("/dev/fd", "/proc/self/fd"):
    try:
        descriptors = os.listdir(descriptor_directory)
        break
    except OSError:
        continue
else:
    raise RuntimeError("cannot enumerate inherited submission gate descriptors")
for descriptor in descriptors:
    try:
        fd = int(descriptor)
    except ValueError:
        continue
    if fd < 3 or fd in (status_fd, control_fd):
        continue
    try:
        os.close(fd)
    except OSError as exc:
        if exc.errno != errno.EBADF:
            raise
if os.read(control_fd, 1) != b"S":
    os.close(control_fd)
    os.close(status_fd)
    sys.exit(125)
try:
    child = subprocess.Popen(sys.argv[3:], close_fds=True)
except OSError as exc:
    os.write(2, (f"submission gate could not start: {exc}\\n").encode())
    os.close(1)
    os.close(2)
    os.write(status_fd, f"{-1000 - (exc.errno or 5)}\\n".encode())
else:
    os.close(1)
    os.close(2)
    os.write(status_fd, f"{child.wait()}\\n".encode())
os.close(status_fd)
os.read(control_fd, 1)
os.close(control_fd)
"""


class SubmissionGateCommand(BaseModel):
    """One trusted command declared by the work or repository contract."""

    model_config = {"frozen": True}

    command: str = Field(min_length=1, max_length=SUBMISSION_GATE_MAX_COMMAND_CHARS)
    source: Literal[
        "node_acceptance_commands",
        "dynamic_feature_acceptance",
        "project_test_command",
        "project_host_validation_command",
    ]
    timeout_seconds: float = Field(default=SUBMISSION_GATE_TIMEOUT_SECONDS, gt=0, le=3600)


class SubmissionGateApplicability(BaseModel):
    """Typed immutable effect policy for one executable node."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    effect_contract: Literal["read_only_semantic", "effectful_write"]
    access_mode: Literal["read_only", "write"]
    semantic_stage: str | None = None
    execute_commands: bool
    legacy_normalized: bool = False


class _ProjectSubmissionGateConfig(BaseModel):
    """Relevant checked-in project gate fields; unrelated config stays opaque."""

    model_config = ConfigDict(extra="ignore", strict=True)

    test_command: str | None = None
    host_validation_command: str | None = None
    test_command_timeout_seconds: float = Field(
        default=PROJECT_SUBMISSION_GATE_TIMEOUT_SECONDS,
        gt=0,
        le=3600,
    )


class SubmissionGateCommandResult(BaseModel):
    """Bounded validation provenance for one executed command."""

    model_config = {"frozen": True}

    run_id: str
    node_id: str
    execution_id: str
    command: str
    command_sha256: str
    source: str
    timeout_seconds: float = Field(default=SUBMISSION_GATE_TIMEOUT_SECONDS, gt=0, le=3600)
    status: Literal["passed", "failed", "timeout"]
    exit_code: int | None
    duration_ms: int = Field(ge=0)
    process_id: int | None = Field(default=None, gt=0)
    termination_warning: str | None = Field(default=None, max_length=1_024)
    stdout_tail: str
    stderr_tail: str
    stdout_sha256: str
    stderr_sha256: str
    stdout_bytes: int = Field(ge=0)
    stderr_bytes: int = Field(ge=0)
    stdout_truncated: bool
    stderr_truncated: bool
    failure_category: (
        Literal["candidate_check_failure", "validation_environment_blockage"] | None
    ) = None
    failed_test_ids: tuple[str, ...] = ()
    failed_test_evidence: tuple[str, ...] = ()
    failed_test_ids_truncated: bool = False
    failure_identity_status: Literal["established", "unknown"] = "unknown"


class GateRejectionEvidence(BaseModel):
    """Bounded runner-facing evidence for one rejected gate command."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    category: Literal["candidate_check_failure", "validation_environment_blockage"]
    command: str
    command_source: str
    command_sha256: str
    exit_code: int | None
    timed_out: bool
    failed_test_ids: tuple[str, ...] = ()
    failed_test_ids_truncated: bool = False
    final_diagnostic: str
    stdout_sha256: str
    stderr_sha256: str
    stdout_bytes: int = Field(ge=0)
    stderr_bytes: int = Field(ge=0)
    stdout_truncated: bool
    stderr_truncated: bool
    evidence_truncated: bool
    failure_identity_status: Literal["established", "unknown"]
    semantic_failure_fingerprint: str | None = None
    durable_audit_reference: str | None = None


class SubmissionGateReport(BaseModel):
    """Complete bounded result for the pre-staging quality gate."""

    model_config = {"frozen": True}

    run_id: str
    node_id: str
    execution_id: str
    lease_id: str
    lease_generation: int = Field(ge=1)
    base_snapshot_id: str
    base_tree_sha: str
    candidate_tree_sha: str | None = None
    status: Literal["passed", "baseline_exempted", "no_configured_commands"]
    results: tuple[SubmissionGateCommandResult, ...] = ()
    baseline_failure_fingerprints: tuple[str, ...] = ()


class SubmissionGateBaseline(BaseModel):
    """Pre-run gate result bound to the exact durable baseline tree."""

    model_config = {"frozen": True}

    schema_version: Literal[1] = 1
    run_id: str
    node_id: str
    execution_id: str
    lease_id: str
    lease_generation: int = Field(ge=1)
    base_snapshot_id: str
    base_tree_sha: str
    status: Literal["passed", "failed", "no_configured_commands"]
    results: tuple[SubmissionGateCommandResult, ...] = ()
    failure_fingerprints: tuple[str, ...] = ()

    @property
    def host_validation_command(self) -> str | None:
        return next(
            (
                result.command
                for result in self.results
                if result.source == PROJECT_HOST_VALIDATION_SOURCE
            ),
            None,
        )


class SubmissionGateBoundaryIdentity(BaseModel):
    """Exact staged boundary validated after commands finish and before append."""

    model_config = {"frozen": True}

    snapshot_id: str
    snapshot_ref: str
    commit_sha: str
    tree_sha: str
    boundary_hash: str


class SubmissionGateCommandSummary(BaseModel):
    """Command identity and outcome when the available diagnostics live in the audit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command: str
    command_truncated: bool
    command_sha256: str
    source: str
    timeout_seconds: float
    status: Literal["passed", "failed", "timeout"]
    exit_code: int | None
    duration_ms: int
    stdout_sha256: str
    stderr_sha256: str
    stdout_bytes: int
    stderr_bytes: int
    stdout_truncated: bool
    stderr_truncated: bool


class _SubmissionGateBaselineSummary(BaseModel):
    """The baseline associated with the compact command receipts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_tree_sha: str
    status: Literal["passed", "failed", "no_configured_commands"]
    results: tuple[SubmissionGateCommandSummary, ...]
    failure_fingerprints: tuple[str, ...]


class SubmissionValidationWitness(BaseModel):
    """Stage-ready immutable witness tying gate results to exact graph authority."""

    model_config = {"frozen": True}

    schema_version: Literal[1] = 1
    run_id: str
    node_id: str
    execution_id: str
    lease_id: str
    lease_generation: int = Field(ge=1)
    base_snapshot_id: str
    disposition: Literal["passed", "baseline_exempted", "no_configured_commands"]
    commands: tuple[SubmissionGateCommandResult | SubmissionGateCommandSummary, ...]
    validated_boundary: SubmissionGateBoundaryIdentity
    baseline: SubmissionGateBaseline | _SubmissionGateBaselineSummary | None = None
    durable_audit_reference: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


@dataclass(frozen=True)
class ReadOnlyExecutionWorkspace:
    """A disposable exact-snapshot checkout and its isolated process state."""

    root: Path
    checkout: Path
    environment: dict[str, str]


@dataclass(frozen=True)
class _GateProcessContext:
    run_id: str
    node_id: str
    execution_id: str
    command: str
    timeout_seconds: float


async def prepare_read_only_execution_workspace(
    *,
    source_worktree: str | Path,
    snapshot_commit_sha: str,
    snapshot_tree_sha: str,
    ownership: SemanticWorkspaceOwnership | None = None,
) -> ReadOnlyExecutionWorkspace:
    """Prepare a disposable exact-baseline checkout for a semantic runner."""
    if ownership is None:
        return await _prepare_workspace_cancellation_safe(
            source_worktree=Path(source_worktree),
            commit_sha=snapshot_commit_sha,
            expected_tree_sha=snapshot_tree_sha,
            host_environment=None,
        )
    ownership_id = ownership.new_ownership_id()
    root = create_owned_workspace_root(ownership_id, kind="semantic")
    try:
        await ownership.preparing(root, ownership_id=ownership_id)
    except asyncio.CancelledError:

        async def settle_unstarted() -> None:
            await asyncio.to_thread(
                remove_unstarted_owned_workspace, root, ownership_id, kind="semantic"
            )
            await ownership.settled_without_git()

        await join_owned_task(asyncio.create_task(settle_unstarted()))
        raise
    except Exception:
        await asyncio.to_thread(
            remove_unstarted_owned_workspace, root, ownership_id, kind="semantic"
        )
        raise
    try:
        workspace = await _prepare_workspace_cancellation_safe(
            source_worktree=Path(source_worktree),
            commit_sha=snapshot_commit_sha,
            expected_tree_sha=snapshot_tree_sha,
            host_environment=None,
            workspace_root=root,
            preserve_on_cancel=True,
        )
    except _GateWorkspaceNotStartedError:

        async def settle_failed_validation() -> None:
            await asyncio.to_thread(
                remove_unstarted_owned_workspace, root, ownership_id, kind="semantic"
            )
            await ownership.settled_without_git()

        await join_owned_task(asyncio.create_task(settle_failed_validation()))
        raise
    except BaseException as exc:
        await join_owned_task(
            asyncio.create_task(
                ownership.unconfirmed(f"Preparation interrupted: {type(exc).__name__}: {exc}")
            )
        )
        raise WorktreeSettlementError(
            "semantic workspace preparation process quiescence is unconfirmed "
            f"for checkout {(root / 'snapshot').resolve()}: {type(exc).__name__}: {exc}"
        ) from exc
    try:
        await ownership.ready()
    except asyncio.CancelledError as exc:
        await join_owned_task(
            asyncio.create_task(
                ownership.unconfirmed("Cancellation followed workspace preparation.")
            )
        )
        raise WorktreeSettlementError(
            "semantic workspace preparation process quiescence is unconfirmed "
            f"for checkout {workspace.checkout.resolve()}"
        ) from exc
    return workspace


async def cleanup_read_only_execution_workspace(
    *,
    source_worktree: str | Path,
    workspace: ReadOnlyExecutionWorkspace,
    ownership: SemanticWorkspaceOwnership | None = None,
) -> None:
    """Remove a semantic runner checkout and drain cleanup under cancellation."""

    async def cleanup_and_settle() -> None:
        if ownership is not None:
            ownership.require_workspace(workspace.root, workspace.checkout)
            await ownership.cleanup()
        try:
            if ownership is not None:
                ownership.require_workspace(workspace.root, workspace.checkout)
            await _cleanup_workspace_cancellation_safe(Path(source_worktree), workspace)
        except BaseException as exc:
            if ownership is not None:
                await ownership.unconfirmed(f"Cleanup interrupted: {type(exc).__name__}: {exc}")
            raise
        if ownership is not None:
            await ownership.settled()

    try:
        task = asyncio.create_task(cleanup_and_settle())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await join_owned_task(task)
            raise
    except Exception as exc:
        raise WorktreeSettlementError(
            "semantic checkout cleanup is unconfirmed for "
            f"{workspace.checkout.resolve()}: {type(exc).__name__}: {exc}"
        ) from exc


def resolve_submission_gate_applicability(
    node_payload: Mapping[str, Any],
    *,
    node_id: str | None = None,
    graph_projection: GraphProjection | None = None,
) -> SubmissionGateApplicability:
    """Resolve a worker's gate authority from its immutable effect contract.

    The only legacy normalization is the exact contract already present in the
    live journal: a read-only semantic discovery worker. Missing or ambiguous
    legacy effect declarations remain invalid.
    """
    raw_access_mode = node_payload.get("access_mode")
    raw_stage = node_payload.get("semantic_stage")
    raw_effect_contract = node_payload.get("effect_contract")
    if raw_effect_contract is None:
        if raw_access_mode == "read_only" and raw_stage == "discovery":
            return SubmissionGateApplicability(
                effect_contract="read_only_semantic",
                access_mode="read_only",
                semantic_stage="discovery",
                execute_commands=False,
                legacy_normalized=True,
            )
        # Direct gate-library callers predating graph node contracts do not
        # carry a node identity at all. Preserve that narrow library seam;
        # every durable node_created worker contains kind and therefore cannot
        # use it to bypass the fail-closed contract.
        if "kind" not in node_payload and raw_access_mode is None and raw_stage is None:
            return SubmissionGateApplicability(
                effect_contract="effectful_write",
                access_mode="write",
                execute_commands=True,
                legacy_normalized=True,
            )
        raise InvalidExecutionContractError(
            "submission quality gate contract is invalid: worker effect_contract is missing"
        )
    try:
        applicability = SubmissionGateApplicability(
            effect_contract=raw_effect_contract,
            access_mode=cast(Any, raw_access_mode),
            semantic_stage=raw_stage,
            execute_commands=raw_effect_contract == "effectful_write",
        )
    except ValidationError as exc:
        raise InvalidExecutionContractError(
            "submission quality gate contract is invalid: malformed worker effect contract"
        ) from exc
    if applicability.effect_contract == "read_only_semantic" and (
        applicability.access_mode != "read_only"
        or applicability.semantic_stage not in {None, "discovery"}
    ):
        raise InvalidExecutionContractError(
            "submission quality gate contract is invalid: read_only_semantic requires "
            "access_mode=read_only outside effectful semantic stages"
        )
    if applicability.effect_contract == "effectful_write" and (
        applicability.access_mode != "write" or applicability.semantic_stage == "discovery"
    ):
        raise InvalidExecutionContractError(
            "submission quality gate contract is invalid: effectful_write requires "
            "access_mode=write outside semantic discovery"
        )
    if (
        graph_projection is not None
        and isinstance(node_id, str)
        and classify_write_worker_semantics(
            node_id,
            node_payload,
            graph_projection,
            edges=(edge.model_dump(mode="json") for edge in edges_view(graph_projection).values()),
        )
        == "invalid_declared_batch_write"
    ):
        raise InvalidExecutionContractError(
            "submission quality gate contract is invalid: implementation against a "
            "declared batch plan must use effectful_batch semantics"
        )
    return applicability


def resolve_submission_gate_commands(
    *,
    node_payload: Mapping[str, Any],
    dynamic_feature: Mapping[str, Any] | None,
    worktree_path: str | Path,
) -> tuple[SubmissionGateCommand, ...]:
    """Resolve authoritative commands without treating agent prose as evidence.

    Explicit node commands and the dynamic-feature acceptance command are work
    contract facts. Reliable-plan batch and correction workers defer the full
    dynamic acceptance command to the graph's final audit; their own commands
    and the checked-in project gate still apply. A checked-in
    ``.task-world/config.yaml`` contributes its configured project test and host
    validation commands.
    Missing config does not invent a gate for repositories that have not
    declared one; malformed config fails closed.
    """
    applicability = resolve_submission_gate_applicability(node_payload)
    if not applicability.execute_commands:
        return ()
    candidates: list[SubmissionGateCommand] = []
    node_timeout = _source_timeout(
        node_payload.get("acceptance_command_timeout_seconds"),
        field_name="acceptance_command_timeout_seconds",
        default=SUBMISSION_GATE_TIMEOUT_SECONDS,
    )
    raw_commands = node_payload.get("acceptance_commands")
    if raw_commands is not None:
        if not isinstance(raw_commands, (list, tuple)):
            raise SubmissionQualityGateError(
                "submission quality gate contract is invalid: acceptance_commands "
                "must be a sequence"
            )
        for raw_command in cast(list[Any] | tuple[Any, ...], raw_commands):
            candidates.append(
                SubmissionGateCommand(
                    command=_required_command(raw_command, "acceptance_commands"),
                    source="node_acceptance_commands",
                    timeout_seconds=node_timeout,
                )
            )

    deferred_dynamic_acceptance = node_payload.get("semantic_stage") in {
        "effectful_batch",
        "corrective_work",
    }
    if dynamic_feature is not None and not deferred_dynamic_acceptance:
        dynamic_timeout = _source_timeout(
            dynamic_feature.get("acceptance_command_timeout_seconds"),
            field_name="dynamic_feature.acceptance_command_timeout_seconds",
            default=SUBMISSION_GATE_TIMEOUT_SECONDS,
        )
        raw_dynamic_command = dynamic_feature.get("acceptance_command")
        if isinstance(raw_dynamic_command, str) and raw_dynamic_command.strip():
            candidates.append(
                SubmissionGateCommand(
                    command=_required_command(
                        raw_dynamic_command,
                        "dynamic_feature.acceptance_command",
                    ),
                    source="dynamic_feature_acceptance",
                    timeout_seconds=dynamic_timeout,
                )
            )
        elif raw_dynamic_command is not None and not isinstance(raw_dynamic_command, str):
            raise SubmissionQualityGateError(
                "submission quality gate contract is invalid: "
                "dynamic_feature.acceptance_command must be a string"
            )

    config_path = Path(worktree_path) / ".task-world" / "config.yaml"
    if config_path.exists():
        try:
            config_data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise SubmissionQualityGateError(
                f"submission quality gate could not read {config_path}: {exc}"
            ) from exc
        if not isinstance(config_data, dict):
            raise SubmissionQualityGateError(
                "submission quality gate contract is invalid: "
                ".task-world/config.yaml must contain a YAML object"
            )
        try:
            project_config = _ProjectSubmissionGateConfig.model_validate(config_data)
        except ValidationError as exc:
            raise SubmissionQualityGateError(
                "submission quality gate contract is invalid: project test command/timeout"
                " or host validation command"
            ) from exc
        if project_config.host_validation_command is not None:
            # Keep the dedicated authority even when another source declares the
            # same shell command. The handoff requires its named validation result.
            candidates.insert(
                0,
                SubmissionGateCommand(
                    command=_required_command(
                        project_config.host_validation_command, "host_validation_command"
                    ),
                    source=PROJECT_HOST_VALIDATION_SOURCE,
                    timeout_seconds=project_config.test_command_timeout_seconds,
                ),
            )
        project_command = parse_health_check_command(project_config.model_dump())
        if project_command is not None and project_command.strip():
            candidates.append(
                SubmissionGateCommand(
                    command=_required_command(project_command, "test_command"),
                    source="project_test_command",
                    timeout_seconds=project_config.test_command_timeout_seconds,
                )
            )

    deduplicated: list[SubmissionGateCommand] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate.command in seen:
            continue
        seen.add(candidate.command)
        deduplicated.append(candidate)
    if len(deduplicated) > SUBMISSION_GATE_MAX_COMMANDS:
        raise SubmissionQualityGateError(
            "submission quality gate contract exceeds "
            f"the {SUBMISSION_GATE_MAX_COMMANDS}-command limit"
        )
    return tuple(deduplicated)


def resolve_submission_gate_commands_at_snapshot(
    *,
    node_payload: Mapping[str, Any],
    dynamic_feature: Mapping[str, Any] | None,
    worktree_path: str | Path,
    snapshot_commit_sha: str,
) -> tuple[SubmissionGateCommand, ...]:
    """Resolve the baseline gate contract from its exact captured Git tree."""
    if not _is_git_oid(snapshot_commit_sha):
        raise SubmissionQualityGateError("gate baseline has no exact Git commit identity")
    source = Path(worktree_path)
    name = ".task-world/config.yaml"
    listing = _run_gate_git(source, ["ls-tree", "-z", snapshot_commit_sha, "--", name])
    entry = listing.stdout.rstrip("\0")
    config_text: str | None = None
    if entry:
        try:
            metadata, observed_name = entry.split("\t", 1)
            mode, kind, object_id = metadata.split(" ")
        except ValueError as exc:
            raise SubmissionQualityGateError(
                "gate baseline config tree entry is malformed"
            ) from exc
        if observed_name != name or mode not in {"100644", "100755"} or kind != "blob":
            raise SubmissionQualityGateError("gate baseline config is not a regular tracked file")
        if not _is_git_oid(object_id):
            raise SubmissionQualityGateError("gate baseline config blob identity is invalid")
        config_text = _run_gate_git(source, ["cat-file", "blob", object_id]).stdout
        if len(config_text.encode("utf-8")) > 1024 * 1024:
            raise SubmissionQualityGateError("gate baseline config exceeds its read limit")
    with tempfile.TemporaryDirectory(prefix="orchestrator-gate-contract-") as temporary:
        root = Path(temporary)
        if config_text is not None:
            config = root / name
            config.parent.mkdir()
            config.write_text(config_text, encoding="utf-8")
        return resolve_submission_gate_commands(
            node_payload=node_payload,
            dynamic_feature=dynamic_feature,
            worktree_path=root,
        )


async def enforce_submission_quality_gate(
    *,
    run_id: str,
    node_id: str,
    execution_id: str,
    lease_id: str,
    lease_generation: int,
    base_snapshot_id: str,
    base_tree_sha: str = "",
    node_payload: Mapping[str, Any],
    dynamic_feature: Mapping[str, Any] | None,
    worktree_path: str | Path,
    baseline: SubmissionGateBaseline | None = None,
    candidate_tree_sha: str | None = None,
    snapshot_commit_sha: str | None = None,
    resolved_commands: tuple[SubmissionGateCommand, ...] | None = None,
    host_environment: Mapping[str, str] | None = None,
    process_group_signaler: Callable[[int, int], None] | None = None,
    ownership: GateOwnership | None = None,
) -> SubmissionGateReport:
    """Run declared gates before staging and raise actionable failure feedback."""
    commands = resolved_commands
    if commands is None:
        commands = resolve_submission_gate_commands(
            node_payload=node_payload,
            dynamic_feature=dynamic_feature,
            worktree_path=worktree_path,
        )
    results: list[SubmissionGateCommandResult] = []
    exempted = False
    declared_exemptions = _declared_baseline_failure_exemptions(node_payload)
    baseline_fingerprints: set[str] = (
        set(baseline.failure_fingerprints).intersection(declared_exemptions)
        if baseline is not None
        and baseline.run_id == run_id
        and baseline.node_id == node_id
        and baseline.execution_id == execution_id
        and baseline.lease_id == lease_id
        and baseline.lease_generation == lease_generation
        and baseline.base_snapshot_id == base_snapshot_id
        and baseline.base_tree_sha == base_tree_sha
        else set[str]()
    )
    baseline_failure_identities = (
        {identity for identity in baseline.failure_fingerprints if identity}
        if baseline is not None
        and baseline.run_id == run_id
        and baseline.node_id == node_id
        and baseline.execution_id == execution_id
        and baseline.lease_id == lease_id
        and baseline.lease_generation == lease_generation
        and baseline.base_snapshot_id == base_snapshot_id
        and baseline.base_tree_sha == base_tree_sha
        else set[str]()
    )
    if commands:
        expected_tree_sha = candidate_tree_sha
        if snapshot_commit_sha is None or expected_tree_sha is None:
            raise SubmissionQualityGateError(
                "submission quality gate requires an exact candidate snapshot commit and tree"
            )
        workspace = await _prepare_owned_gate_workspace(
            source_worktree=Path(worktree_path),
            commit_sha=snapshot_commit_sha,
            expected_tree_sha=expected_tree_sha,
            host_environment=host_environment,
            ownership=ownership,
            first_command=commands[0],
        )
        try:
            for command in commands:
                result = await _run_command(
                    run_id=run_id,
                    node_id=node_id,
                    execution_id=execution_id,
                    gate=command,
                    worktree_path=workspace.checkout,
                    environment=workspace.environment,
                    process_group_signaler=process_group_signaler,
                    ownership=ownership,
                )
                if result.status != "passed":
                    fingerprint = submission_gate_failure_fingerprint(result)
                    if (
                        result.source in {"project_test_command", PROJECT_HOST_VALIDATION_SOURCE}
                        and fingerprint is not None
                        and fingerprint in baseline_failure_identities
                        and not any(
                            evidence.startswith("MISSING:")
                            for evidence in result.failed_test_evidence
                        )
                    ):
                        result = result.model_copy(
                            update={"failure_category": "validation_environment_blockage"}
                        )
                    results.append(result)
                    # A killed command is an incomplete observation. Partial
                    # output identity is scheduling-dependent and can never
                    # authorize a baseline exemption.
                    if (
                        result.status == "failed"
                        and result.source != PROJECT_HOST_VALIDATION_SOURCE
                        and fingerprint is not None
                        and fingerprint in baseline_fingerprints
                    ):
                        exempted = True
                        continue
                    raise SubmissionQualityGateError(_failure_message(result), report=result)
                results.append(result)
        finally:
            await _cleanup_owned_gate_workspace(Path(worktree_path), workspace, ownership)
    return SubmissionGateReport(
        run_id=run_id,
        node_id=node_id,
        execution_id=execution_id,
        lease_id=lease_id,
        lease_generation=lease_generation,
        base_snapshot_id=base_snapshot_id,
        base_tree_sha=base_tree_sha,
        candidate_tree_sha=candidate_tree_sha,
        status=(
            "baseline_exempted" if exempted else "passed" if results else "no_configured_commands"
        ),
        results=tuple(results),
        baseline_failure_fingerprints=tuple(sorted(baseline_fingerprints)),
    )


async def capture_submission_gate_baseline(
    *,
    run_id: str,
    node_id: str,
    execution_id: str,
    lease_id: str,
    lease_generation: int,
    base_snapshot_id: str,
    base_tree_sha: str,
    node_payload: Mapping[str, Any],
    dynamic_feature: Mapping[str, Any] | None,
    worktree_path: str | Path,
    snapshot_commit_sha: str | None = None,
    resolved_commands: tuple[SubmissionGateCommand, ...] | None = None,
    host_environment: Mapping[str, str] | None = None,
    process_group_signaler: Callable[[int, int], None] | None = None,
    ownership: GateOwnership | None = None,
) -> SubmissionGateBaseline:
    """Execute authoritative commands before the runner mutates the worktree."""
    commands = resolved_commands
    if commands is None:
        commands = resolve_submission_gate_commands(
            node_payload=node_payload,
            dynamic_feature=dynamic_feature,
            worktree_path=worktree_path,
        )
    results: tuple[SubmissionGateCommandResult, ...] = ()
    if commands:
        if snapshot_commit_sha is None:
            raise SubmissionQualityGateError(
                "submission quality gate requires an exact baseline snapshot commit and tree"
            )
        workspace = await _prepare_owned_gate_workspace(
            source_worktree=Path(worktree_path),
            commit_sha=snapshot_commit_sha,
            expected_tree_sha=base_tree_sha,
            host_environment=host_environment,
            ownership=ownership,
            first_command=commands[0],
        )
        try:
            results = tuple(
                [
                    await _run_command(
                        run_id=run_id,
                        node_id=node_id,
                        execution_id=execution_id,
                        gate=command,
                        worktree_path=workspace.checkout,
                        environment=workspace.environment,
                        process_group_signaler=process_group_signaler,
                        ownership=ownership,
                    )
                    for command in commands
                ]
            )
        finally:
            await _cleanup_owned_gate_workspace(Path(worktree_path), workspace, ownership)
    failures = tuple(
        fingerprint
        for result in results
        if result.status != "passed"
        if (fingerprint := submission_gate_failure_fingerprint(result)) is not None
    )
    return SubmissionGateBaseline(
        run_id=run_id,
        node_id=node_id,
        execution_id=execution_id,
        lease_id=lease_id,
        lease_generation=lease_generation,
        base_snapshot_id=base_snapshot_id,
        base_tree_sha=base_tree_sha,
        status=(
            "failed"
            if any(result.status != "passed" for result in results)
            else "passed"
            if results
            else "no_configured_commands"
        ),
        results=results,
        failure_fingerprints=failures,
    )


def submission_gate_failure_fingerprint(result: SubmissionGateCommandResult) -> str | None:
    """Return semantic failure identity, separate from output-integrity hashes.

    A timeout is incomplete evidence. Likewise, an arbitrary command failure
    without parsed test evidence has no safe unchanged-failure comparison.
    """
    if result.status != "failed" or result.failure_identity_status != "established":
        return None
    payload = {
        "command_sha256": result.command_sha256,
        "source": result.source,
        "failed_test_evidence": sorted(result.failed_test_evidence),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def gate_rejection_evidence(result: SubmissionGateCommandResult) -> GateRejectionEvidence:
    """Build compact structured feedback while retaining full audit integrity."""
    diagnostic, diagnostic_truncated = _final_diagnostic(result)
    return GateRejectionEvidence(
        category=result.failure_category or "candidate_check_failure",
        command=result.command[:512],
        command_source=result.source,
        command_sha256=result.command_sha256,
        exit_code=result.exit_code,
        timed_out=result.status == "timeout",
        failed_test_ids=result.failed_test_ids,
        failed_test_ids_truncated=result.failed_test_ids_truncated,
        final_diagnostic=diagnostic,
        stdout_sha256=result.stdout_sha256,
        stderr_sha256=result.stderr_sha256,
        stdout_bytes=result.stdout_bytes,
        stderr_bytes=result.stderr_bytes,
        stdout_truncated=result.stdout_truncated,
        stderr_truncated=result.stderr_truncated,
        evidence_truncated=(
            diagnostic_truncated
            or result.stdout_truncated
            or result.stderr_truncated
            or result.failed_test_ids_truncated
            or len(result.command) > 512
        ),
        failure_identity_status=result.failure_identity_status,
        semantic_failure_fingerprint=submission_gate_failure_fingerprint(result),
    )


def submission_gate_commands_from_baseline(
    baseline: SubmissionGateBaseline,
) -> tuple[SubmissionGateCommand, ...]:
    """Reconstitute the exact command contract captured before runner work."""
    return tuple(
        SubmissionGateCommand(
            command=result.command,
            source=cast(Any, result.source),
            timeout_seconds=result.timeout_seconds,
        )
        for result in baseline.results
    )


def bind_submission_gate_witness(
    report: SubmissionGateReport,
    *,
    snapshot_id: str,
    snapshot_ref: str,
    commit_sha: str,
    tree_sha: str,
    boundary_hash: str,
    durable_audit_reference: str,
    baseline: SubmissionGateBaseline | None = None,
) -> SubmissionValidationWitness:
    """Bind completed command provenance to the exact boundary being staged."""
    witness = SubmissionValidationWitness(
        run_id=report.run_id,
        node_id=report.node_id,
        execution_id=report.execution_id,
        lease_id=report.lease_id,
        lease_generation=report.lease_generation,
        base_snapshot_id=report.base_snapshot_id,
        disposition=report.status,
        commands=report.results,
        validated_boundary=SubmissionGateBoundaryIdentity(
            snapshot_id=snapshot_id,
            snapshot_ref=snapshot_ref,
            commit_sha=commit_sha,
            tree_sha=tree_sha,
            boundary_hash=boundary_hash,
        ),
        baseline=baseline,
        durable_audit_reference=durable_audit_reference,
    )
    # Leave room for the staged boundary, callback reference, and other event
    # fields. The canonical audits already retain the available command output.
    if len(witness.model_dump_json().encode("utf-8")) <= _INLINE_VALIDATION_WITNESS_BYTES:
        return witness
    return witness.model_copy(
        update={
            "commands": tuple(_summarize_gate_result(result) for result in report.results),
            "baseline": (
                _SubmissionGateBaselineSummary(
                    base_tree_sha=baseline.base_tree_sha,
                    status=baseline.status,
                    results=tuple(_summarize_gate_result(result) for result in baseline.results),
                    failure_fingerprints=baseline.failure_fingerprints,
                )
                if baseline is not None
                else None
            ),
        }
    )


def _summarize_gate_result(result: SubmissionGateCommandResult) -> SubmissionGateCommandSummary:
    command = result.command[:_WITNESS_COMMAND_PREVIEW_BYTES]
    while (
        len(json.dumps(command, ensure_ascii=False).encode("utf-8"))
        > _WITNESS_COMMAND_PREVIEW_BYTES
    ):
        command = command[: len(command) // 2]
    return SubmissionGateCommandSummary(
        command=command,
        command_truncated=command != result.command,
        command_sha256=result.command_sha256,
        source=result.source,
        timeout_seconds=result.timeout_seconds,
        status=result.status,
        exit_code=result.exit_code,
        duration_ms=result.duration_ms,
        stdout_sha256=result.stdout_sha256,
        stderr_sha256=result.stderr_sha256,
        stdout_bytes=result.stdout_bytes,
        stderr_bytes=result.stderr_bytes,
        stdout_truncated=result.stdout_truncated,
        stderr_truncated=result.stderr_truncated,
    )


def _source_timeout(value: object, *, field_name: str, default: float) -> float:
    raw_timeout = value
    if raw_timeout is None:
        return default
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise SubmissionQualityGateError(
            f"submission quality gate contract is invalid: {field_name} must be numeric"
        )
    timeout = float(raw_timeout)
    if timeout <= 0 or timeout > 3600:
        raise SubmissionQualityGateError(
            "submission quality gate contract is invalid: "
            f"{field_name} must be greater than 0 and at most 3600"
        )
    return timeout


def _required_command(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SubmissionQualityGateError(
            f"submission quality gate contract is invalid: {field_name} "
            "must contain non-empty command strings"
        )
    return value.strip()


def _declared_baseline_failure_exemptions(
    node_payload: Mapping[str, Any],
) -> set[str]:
    """Read explicit, durable contract exemptions; agent prose never qualifies."""
    raw = node_payload.get("accepted_baseline_failure_fingerprints")
    if raw is None:
        return set()
    if not isinstance(raw, (list, tuple)):
        raise SubmissionQualityGateError(
            "submission quality gate contract is invalid: "
            "accepted_baseline_failure_fingerprints must be a sequence"
        )
    values = cast(list[Any] | tuple[Any, ...], raw)
    if len(values) > SUBMISSION_GATE_MAX_COMMANDS:
        raise SubmissionQualityGateError(
            "submission quality gate contract is invalid: too many accepted "
            "baseline failure fingerprints"
        )
    exemptions: set[str] = set()
    for value in values:
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(character not in "0123456789abcdef" for character in value)
        ):
            raise SubmissionQualityGateError(
                "submission quality gate contract is invalid: accepted baseline "
                "failure fingerprints must be lowercase SHA-256 hex strings"
            )
        exemptions.add(value)
    return exemptions


async def _run_command(
    *,
    run_id: str,
    node_id: str,
    execution_id: str,
    gate: SubmissionGateCommand,
    worktree_path: Path,
    environment: Mapping[str, str],
    process_group_signaler: Callable[[int, int], None] | None = None,
    ownership: GateOwnership | None = None,
) -> SubmissionGateCommandResult:
    started = perf_counter()
    process_context = _GateProcessContext(
        run_id=run_id,
        node_id=node_id,
        execution_id=execution_id,
        command=gate.command,
        timeout_seconds=gate.timeout_seconds,
    )
    if ownership is not None:
        try:
            await ownership.intent(
                command=gate.command,
                source=gate.source,
                timeout_seconds=gate.timeout_seconds,
                checkout=worktree_path,
            )
        except asyncio.CancelledError:
            # No subprocess was created before the durable intent completed.
            await ownership.process_settled()
            raise
    try:
        proc, status_fd, control_fd = await start_supervised_process(
            gate.command,
            worktree_path=worktree_path,
            environment=environment,
            ownership=ownership,
        )
    except BaseException:
        # The startup helper returns an exception only after a held supervisor
        # has exited without ever receiving permission to launch the command.
        if ownership is not None:
            await ownership.process_settled()
        raise
    assert proc.stdout is not None
    assert proc.stderr is not None
    stdout_task = asyncio.create_task(_bounded_stream_tail(proc.stdout))
    stderr_task = asyncio.create_task(_bounded_stream_tail(proc.stderr))
    status_task = asyncio.create_task(read_supervised_command_status(status_fd))
    timed_out = False
    termination_warning: str | None = None
    exit_code: int | None = None
    process_settled = False
    try:
        # The command owns inherited output pipes as well as the supervisor.
        # A command may exit while a descendant still holds either pipe open.
        async with asyncio.timeout(gate.timeout_seconds):
            exit_code = await asyncio.shield(status_task)
            if exit_code is None:
                raise SubmissionQualityGateError(
                    f"submission gate supervisor exited without command status (pid={proc.pid})"
                )
            await asyncio.shield(stdout_task)
            await asyncio.shield(stderr_task)
    except TimeoutError:
        timed_out = True
        termination_warning = await terminate_supervised_process(
            proc,
            stdout_task,
            stderr_task,
            status_task,
            control_fd,
            process_group_signaler,
            process_context,
            ownership,
        )
        process_settled = True
    except asyncio.CancelledError:
        await terminate_supervised_process(
            proc,
            stdout_task,
            stderr_task,
            status_task,
            control_fd,
            process_group_signaler,
            process_context,
            ownership,
        )
        process_settled = True
        raise
    except BaseException:
        await terminate_supervised_process(
            proc,
            stdout_task,
            stderr_task,
            status_task,
            control_fd,
            process_group_signaler,
            process_context,
            ownership,
        )
        process_settled = True
        raise
    else:
        # A command can exit and close its pipes while a background process in
        # its group still mutates the checkout. Completion owns that group too.
        termination_warning = await terminate_supervised_process(
            proc,
            stdout_task,
            stderr_task,
            status_task,
            control_fd,
            process_group_signaler,
            process_context,
            ownership,
        )
        process_settled = True
    finally:
        if process_settled and ownership is not None:
            await ownership.process_settled()
    stdout_bytes, stdout_total, stdout_hash, stdout_truncated = await stdout_task
    stderr_bytes, stderr_total, stderr_hash, stderr_truncated = await stderr_task
    # A supervised launch error is encoded separately from any real child
    # exit status. Submission gates retain their existing shell-style result.
    if exit_code is not None and exit_code <= -SUPERVISOR_LAUNCH_ERROR_OFFSET:
        exit_code = 127
    if timed_out:
        status, failure_category = "timeout", "validation_environment_blockage"
    elif exit_code == 0:
        status, failure_category = "passed", None
    else:
        status, failure_category = "failed", "candidate_check_failure"
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    failed_test_ids, failed_test_evidence, failed_test_ids_truncated = _parse_failed_test_evidence(
        f"{stdout_text}\n{stderr_text}"
    )
    return SubmissionGateCommandResult(
        run_id=run_id,
        node_id=node_id,
        execution_id=execution_id,
        command=gate.command,
        command_sha256=hashlib.sha256(gate.command.encode("utf-8")).hexdigest(),
        source=gate.source,
        timeout_seconds=gate.timeout_seconds,
        status=status,
        exit_code=None if timed_out else exit_code,
        duration_ms=max(0, int((perf_counter() - started) * 1000)),
        process_id=proc.pid,
        termination_warning=termination_warning,
        stdout_tail=stdout_text,
        stderr_tail=stderr_text,
        stdout_sha256=stdout_hash,
        stderr_sha256=stderr_hash,
        stdout_bytes=stdout_total,
        stderr_bytes=stderr_total,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        failure_category=failure_category,
        failed_test_ids=failed_test_ids,
        failed_test_evidence=failed_test_evidence,
        failed_test_ids_truncated=failed_test_ids_truncated,
        failure_identity_status=(
            "established"
            if status == "failed" and failed_test_evidence and not failed_test_ids_truncated
            else "unknown"
        ),
    )


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PYTEST_SUMMARY = re.compile(r"^(FAILED|ERROR)\s+([^\s]+?)(?:\s+-|$)", re.MULTILINE)
_PYTEST_MISSING = re.compile(r"^ERROR:\s+file or directory not found:\s+(\S+)", re.MULTILINE)


def _parse_failed_test_evidence(
    output: str,
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    clean = _ANSI_ESCAPE.sub("", output)
    evidence = {f"{outcome}:{test_id}" for outcome, test_id in _PYTEST_SUMMARY.findall(clean)}
    evidence.update(f"MISSING:{path}" for path in _PYTEST_MISSING.findall(clean))
    ordered = sorted(evidence)
    bounded = tuple(ordered[:SUBMISSION_GATE_MAX_FAILED_TEST_IDS])
    identifiers = tuple(item.split(":", 1)[1] for item in bounded)
    return identifiers, bounded, len(ordered) > len(bounded)


def _final_diagnostic(result: SubmissionGateCommandResult) -> tuple[str, bool]:
    combined = "\n".join(
        value.strip() for value in (result.stdout_tail, result.stderr_tail) if value.strip()
    )
    if result.status == "timeout":
        summary = f"Validation {_timeout_outcome(result)}. Pause for operator review."
        if not combined:
            return summary, False
        available = SUBMISSION_GATE_DIAGNOSTIC_CHARS - len(summary) - 1
        return f"{summary}\n{combined[-available:]}", len(combined) > available
    if len(combined) <= SUBMISSION_GATE_DIAGNOSTIC_CHARS:
        return combined, False
    return combined[-SUBMISSION_GATE_DIAGNOSTIC_CHARS:], True


class SupervisedProcessOwnership(Protocol):
    async def started(self, pid: int) -> None: ...
    async def cleanup_denied(self, reason: str) -> None: ...


async def start_supervised_process(
    command: str,
    *,
    worktree_path: Path,
    environment: Mapping[str, str],
    ownership: SupervisedProcessOwnership | None = None,
    argv_override: list[str] | None = None,
    stdin_fd: int | None = None,
    protect_dependency_environment: bool = True,
) -> tuple[asyncio.subprocess.Process, int, int]:
    process_environment = dict(environment)
    protected_environment = (
        process_environment.pop("ORCHESTRATOR_GATE_READ_ONLY_DEPENDENCY_ENVIRONMENT", None)
        if protect_dependency_environment
        else None
    )
    argv = argv_override if argv_override is not None else ["/bin/sh", "-c", command]
    if protected_environment is not None and sys.platform == "darwin":
        profile = "\n".join(
            (
                "(version 1)",
                "(allow default)",
                f"(deny file-write* (subpath {json.dumps(protected_environment)}))",
            )
        )
        argv = ["/usr/bin/sandbox-exec", "-p", profile, *argv]
    status_read_fd, status_write_fd = os.pipe()
    control_read_fd, control_write_fd = os.pipe()
    start_task = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            # The supervisor needs only the standard library. Without `-I` it
            # would also compile that library into each new gate cache.
            "-I",
            "-S",
            "-c",
            _GATE_SUPERVISOR_CODE,
            str(status_write_fd),
            str(control_read_fd),
            *argv,
            cwd=worktree_path,
            stdin=stdin_fd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=process_environment,
            pass_fds=(status_write_fd, control_read_fd),
        )
    )
    cancelled = False
    try:
        try:
            proc = await asyncio.shield(start_task)
        except asyncio.CancelledError:
            cancelled = True
            proc = await join_owned_task(start_task)
    except BaseException:
        os.close(status_read_fd)
        os.close(control_write_fd)
        raise
    finally:
        os.close(status_write_fd)
        os.close(control_read_fd)

    async def abort_held_supervisor() -> None:
        # Closing this pipe before the start byte guarantees the supervisor
        # exits without spawning the command, even if the server disappears.
        os.close(control_write_fd)
        assert proc.stdout is not None
        assert proc.stderr is not None
        await asyncio.gather(
            proc.wait(),
            _bounded_stream_tail(proc.stdout),
            _bounded_stream_tail(proc.stderr),
            read_supervised_command_status(status_read_fd),
            return_exceptions=True,
        )

    if cancelled:
        await join_owned_task(asyncio.create_task(abort_held_supervisor()))
        raise asyncio.CancelledError
    try:
        if ownership is not None:
            await ownership.started(proc.pid)
        # The command is released only after the exact supervisor receipt is
        # durable. EOF before this byte makes the supervisor abort its launch.
        os.write(control_write_fd, b"S")
    except BaseException:
        await join_owned_task(asyncio.create_task(abort_held_supervisor()))
        raise
    return proc, status_read_fd, control_write_fd


async def read_supervised_command_status(status_fd: int) -> int | None:
    def read_status() -> int | None:
        with os.fdopen(status_fd, "rb") as stream:
            data = stream.readline(32)
        try:
            return int(data)
        except ValueError:
            return None

    return await asyncio.to_thread(read_status)


async def join_owned_task[T](task: asyncio.Task[T]) -> T:
    """Drain ownership after cancellation, including further cancel requests."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def terminate_supervised_process(
    proc: asyncio.subprocess.Process,
    stdout_task: asyncio.Task[tuple[bytes, int, str, bool]],
    stderr_task: asyncio.Task[tuple[bytes, int, str, bool]],
    status_task: asyncio.Task[int | None],
    control_fd: int,
    process_group_signaler: Callable[[int, int], None] | None = None,
    process_context: _GateProcessContext | None = None,
    ownership: SupervisedProcessOwnership | None = None,
    *,
    process_label: str = "Submission gate",
) -> str | None:
    """Retain the exact process group until its leader and pipes settle."""
    task = asyncio.create_task(
        _kill_and_drain_gate_process(
            proc,
            stdout_task,
            stderr_task,
            status_task,
            control_fd,
            process_group_signaler,
            process_context,
            ownership,
            process_label,
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await join_owned_task(task)
        raise


async def _kill_and_drain_gate_process(
    proc: asyncio.subprocess.Process,
    stdout_task: asyncio.Task[tuple[bytes, int, str, bool]],
    stderr_task: asyncio.Task[tuple[bytes, int, str, bool]],
    status_task: asyncio.Task[int | None],
    control_fd: int,
    process_group_signaler: Callable[[int, int], None] | None = None,
    process_context: _GateProcessContext | None = None,
    ownership: SupervisedProcessOwnership | None = None,
    process_label: str = "Submission gate",
) -> str | None:
    wait_task = asyncio.create_task(proc.wait())
    pending: set[asyncio.Future[Any]] = {wait_task, stdout_task, stderr_task, status_task}
    warning: str | None = None
    denial_report: asyncio.Task[None] | None = None
    signal_group = process_group_signaler or os.killpg

    def note_denial(exc: OSError) -> None:
        nonlocal warning, denial_report
        if warning is not None:
            return
        owner_name = "gate" if process_label == "Submission gate" else "check"
        warning = (
            f"unable to signal {owner_name} process group {proc.pid}: {exc}; "
            "waiting for the process group and inherited output pipes to settle"
        )[:1_024]
        if process_context is not None:
            logger.error(
                "Submission gate cleanup denied for run=%s node=%s execution=%s "
                "pid=%s timeout_seconds=%s command_sha256=%s: %s",
                process_context.run_id,
                process_context.node_id,
                process_context.execution_id,
                proc.pid,
                process_context.timeout_seconds,
                hashlib.sha256(process_context.command.encode("utf-8")).hexdigest(),
                warning,
            )
        else:
            logger.error("%s cleanup denied: %s", process_label, warning)
        if ownership is not None:
            denial_report = asyncio.create_task(ownership.cleanup_denied(warning))

    signal_sent = False
    supervisor_released = False
    control_open = True
    try:
        while True:
            denied = False
            stopped = False
            try:
                if proc.returncode is None and not signal_sent and not supervisor_released:
                    # Freeze before killing: otherwise a concurrently forking
                    # shell can create a child just after the group signal.
                    signal_group(proc.pid, signal.SIGSTOP)
                    stopped = True
                    await asyncio.sleep(0.02)
                    signal_group(proc.pid, signal.SIGSTOP)
                    signal_group(proc.pid, signal.SIGKILL)
                    signal_sent = True
                    stopped = False
            except ProcessLookupError:
                pass
            except OSError as exc:
                denied = True
                note_denial(exc)
                if stopped:
                    try:
                        signal_group(proc.pid, signal.SIGCONT)
                    except OSError:
                        pass
                    else:
                        stopped = False
                # Once the command and both pipes have completed, a denied
                # signal need not strand an otherwise empty group. Let the
                # supervisor exit, then observe the group without signalling a
                # possibly reused ID; any lingering child keeps the gate fenced.
                if (
                    not stopped
                    and control_open
                    and status_task.done()
                    and stdout_task.done()
                    and stderr_task.done()
                ):
                    try:
                        os.write(control_fd, b"x")
                    except BrokenPipeError:
                        pass
                    os.close(control_fd)
                    control_open = False
                    supervisor_released = True
            if pending:
                _, pending = await asyncio.wait(pending, timeout=0.1 if denied else 0.01)
            else:
                await asyncio.sleep(0.1 if denied else 0.01)
            try:
                signal_group(proc.pid, 0)
            except ProcessLookupError:
                group_exists = False
            except OSError as exc:
                # A denied observation is not evidence of group exit.
                note_denial(exc)
                group_exists = True
            else:
                group_exists = True
            if not pending and not group_exists:
                break
    finally:
        if control_open:
            os.close(control_fd)
    wait_task.result()
    await asyncio.gather(stdout_task, stderr_task, status_task, return_exceptions=True)
    if denial_report is not None:
        await denial_report
    return warning


async def _prepare_owned_gate_workspace(
    *,
    source_worktree: Path,
    commit_sha: str,
    expected_tree_sha: str,
    host_environment: Mapping[str, str] | None,
    ownership: GateOwnership | None,
    first_command: SubmissionGateCommand,
) -> ReadOnlyExecutionWorkspace:
    if ownership is None:
        return await _prepare_workspace_cancellation_safe(
            source_worktree=source_worktree,
            commit_sha=commit_sha,
            expected_tree_sha=expected_tree_sha,
            host_environment=host_environment,
        )
    ownership_id = ownership.new_ownership_id()
    root = create_owned_workspace_root(ownership_id, kind="gate")
    try:
        await ownership.workspace_preparing(
            command=first_command.command,
            source=first_command.source,
            timeout_seconds=first_command.timeout_seconds,
            checkout=root / "snapshot",
            ownership_id=ownership_id,
        )
    except asyncio.CancelledError:
        # The preparation receipt was joined, but no Git work was launched.
        async def settle_unstarted() -> None:
            await asyncio.to_thread(
                remove_unstarted_owned_workspace, root, ownership_id, kind="gate"
            )
            await ownership.workspace_ready()
            await ownership.workspace_cleanup()
            await ownership.workspace_settled()

        await join_owned_task(asyncio.create_task(settle_unstarted()))
        raise
    except Exception:
        await asyncio.to_thread(remove_unstarted_owned_workspace, root, ownership_id, kind="gate")
        raise
    try:
        workspace = await _prepare_workspace_cancellation_safe(
            source_worktree=source_worktree,
            commit_sha=commit_sha,
            expected_tree_sha=expected_tree_sha,
            host_environment=host_environment,
            workspace_root=root,
            preserve_on_cancel=True,
        )
    except _GateWorkspaceNotStartedError:
        # No worktree command received this path, so only the preallocated
        # empty root needs removal; no Git hook can have touched it.
        async def settle_unstarted_preparation() -> None:
            await asyncio.to_thread(
                remove_unstarted_owned_workspace, root, ownership_id, kind="gate"
            )
            await ownership.workspace_preparation_failed_cleaned()

        await join_owned_task(asyncio.create_task(settle_unstarted_preparation()))
        raise
    except BaseException as exc:
        # A Git checkout or hook can spawn a detached process before failing.
        # Joining its parent does not prove the workspace is safe to remove.
        await join_owned_task(
            asyncio.create_task(
                ownership.workspace_preparation_unconfirmed(f"{type(exc).__name__}: {exc}")
            )
        )
        if isinstance(exc, Exception):
            raise WorktreeSettlementError(
                "gate workspace preparation process quiescence is unconfirmed for checkout "
                f"{(root / 'snapshot').resolve()}: {type(exc).__name__}: {exc}"
            ) from exc
        raise
    try:
        await ownership.workspace_ready()
    except asyncio.CancelledError:
        await join_owned_task(
            asyncio.create_task(
                ownership.workspace_preparation_unconfirmed(
                    "Cancellation followed Git workspace preparation."
                )
            )
        )
        raise
    return workspace


async def _cleanup_owned_gate_workspace(
    source_worktree: Path,
    workspace: ReadOnlyExecutionWorkspace,
    ownership: GateOwnership | None,
) -> None:
    async def cleanup_and_settle() -> None:
        if ownership is not None:
            ownership.require_workspace(workspace.root, workspace.checkout)
            await ownership.workspace_cleanup()
        try:
            if ownership is not None:
                ownership.require_workspace(workspace.root, workspace.checkout)
            await _cleanup_workspace_cancellation_safe(source_worktree, workspace)
        except BaseException as exc:
            if ownership is not None:
                await ownership.workspace_cleanup_unconfirmed(f"{type(exc).__name__}: {exc}")
            raise
        if ownership is not None:
            await ownership.workspace_settled()

    try:
        task = asyncio.create_task(cleanup_and_settle())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await join_owned_task(task)
            raise
    except ProcessQuiescenceError as exc:
        raise WorktreeSettlementError(
            f"gate checkout cleanup is unconfirmed for {workspace.checkout}: {exc}"
        ) from exc


async def _prepare_workspace_cancellation_safe(
    *,
    source_worktree: Path,
    commit_sha: str,
    expected_tree_sha: str,
    host_environment: Mapping[str, str] | None,
    workspace_root: Path | None = None,
    preserve_on_cancel: bool = False,
) -> ReadOnlyExecutionWorkspace:
    task = asyncio.create_task(
        asyncio.to_thread(
            _prepare_submission_gate_workspace,
            source_worktree,
            commit_sha,
            expected_tree_sha,
            host_environment,
            workspace_root,
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancellation:
        try:
            workspace = await join_owned_task(task)
        except _GateWorkspaceNotStartedError:
            if not preserve_on_cancel:
                raise cancellation
            raise
        if not preserve_on_cancel:
            raise WorktreeSettlementError(
                "snapshot workspace preparation was cancelled; process quiescence is unconfirmed "
                f"for checkout {workspace.checkout.resolve()}"
            ) from cancellation
        raise


async def _cleanup_workspace_cancellation_safe(
    source_worktree: Path,
    workspace: ReadOnlyExecutionWorkspace,
) -> None:
    task = asyncio.create_task(
        asyncio.to_thread(_cleanup_submission_gate_workspace, source_worktree, workspace)
    )
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await join_owned_task(task)
        raise


def _prepare_submission_gate_workspace(
    source_worktree: Path,
    commit_sha: str,
    expected_tree_sha: str,
    host_environment: Mapping[str, str] | None,
    workspace_root: Path | None = None,
) -> ReadOnlyExecutionWorkspace:
    deadline = perf_counter() + SUBMISSION_GATE_WORKSPACE_SETUP_TIMEOUT_SECONDS
    if not _is_git_oid(commit_sha) or not _is_git_oid(expected_tree_sha):
        raise _GateWorkspaceNotStartedError(
            "submission quality gate snapshot commit/tree identity is invalid"
        )
    try:
        actual_tree = _run_gate_git(
            source_worktree,
            ["rev-parse", "--verify", f"{commit_sha}^{{tree}}"],
            deadline=deadline,
        ).stdout.strip()
    except SubmissionQualityGateError as exc:
        raise _GateWorkspaceNotStartedError(str(exc)) from exc
    if actual_tree != expected_tree_sha:
        raise _GateWorkspaceNotStartedError(
            "submission quality gate snapshot commit does not match the expected tree"
        )

    root = workspace_root or Path(tempfile.mkdtemp(prefix="orchestrator-submission-gate-"))
    checkout = root / "snapshot"
    runtime = root / "runtime"
    try:
        checkout.mkdir()
        result = _run_gate_worktree_command(
            source_worktree,
            ["add", "--detach", str(checkout), commit_sha],
            deadline=deadline,
            # Git deletes this directory if it fails after it began the checkout,
            # which can start repository filters. Still there and empty, nothing ran.
            may_repeat=lambda: checkout.is_dir() and not any(checkout.iterdir()),
        )
        if result.returncode != 0:
            raise SubmissionQualityGateError(
                "submission quality gate could not create its exact snapshot workspace: "
                f"{result.stderr.strip()}"
            )
        actual_head = _run_gate_git(
            checkout, ["rev-parse", "--verify", "HEAD"], deadline=deadline
        ).stdout.strip()
        if actual_head != commit_sha:
            raise SubmissionQualityGateError(
                "submission quality gate checkout does not name its accepted commit"
            )
        environment = _isolated_gate_environment(
            runtime,
            checkout=checkout,
            source_worktree=source_worktree,
            host_environment=host_environment,
        )
        try:
            verify_checkout_tree(checkout, expected_tree_sha, deadline=deadline)
        except SnapshotCheckoutError as exc:
            raise SubmissionQualityGateError(str(exc)) from exc
        if perf_counter() > deadline:
            raise SubmissionQualityGateError(
                "submission quality gate workspace setup exceeded its strict "
                f"{SUBMISSION_GATE_WORKSPACE_SETUP_TIMEOUT_SECONDS:g}-second limit"
            )
        return ReadOnlyExecutionWorkspace(
            root=root,
            checkout=checkout,
            environment=environment,
        )
    except Exception as exc:
        if workspace_root is None:
            raise WorktreeSettlementError(
                "snapshot workspace preparation failed; process quiescence is unconfirmed "
                f"for checkout {checkout.resolve()}: {type(exc).__name__}: {exc}"
            ) from exc
        raise


def _isolated_gate_environment(
    runtime: Path,
    *,
    checkout: Path,
    source_worktree: Path,
    host_environment: Mapping[str, str] | None,
) -> dict[str, str]:
    source = os.environ if host_environment is None else host_environment
    # Repository gates routinely depend on caller-supplied feature flags,
    # credentials, service endpoints, and envfile values.  Preserve those
    # inputs while taking ownership of every variable that can redirect the
    # shell, Python, Git, package managers, caches, journals, or writable
    # runtime state back into the leased runner worktree.
    environment = {
        key: value
        for key, value in source.items()
        if not _gate_environment_key_is_process_controlled(key)
    }
    reusable_environment = _reusable_active_gate_environment(checkout)
    virtual_environment = runtime / "venv"
    directories = {
        "HOME": runtime / "home",
        "TMPDIR": runtime / "tmp",
        "TMP": runtime / "tmp",
        "TEMP": runtime / "tmp",
        "XDG_CACHE_HOME": runtime / "cache",
        "XDG_CONFIG_HOME": runtime / "config",
        "XDG_DATA_HOME": runtime / "data",
        "XDG_STATE_HOME": runtime / "state",
        "UV_CACHE_DIR": runtime / "cache" / "uv",
        "UV_PROJECT_ENVIRONMENT": virtual_environment,
        "VIRTUAL_ENV": virtual_environment,
        "PIP_CACHE_DIR": runtime / "cache" / "pip",
        "NPM_CONFIG_CACHE": runtime / "cache" / "npm",
        "PRE_COMMIT_HOME": runtime / "cache" / "pre-commit",
        "RUFF_CACHE_DIR": runtime / "cache" / "ruff",
        # Gate subprocesses reuse bytecode here without writing beside source or dependencies.
        "PYTHONPYCACHEPREFIX": runtime / "cache" / "pycache",
    }
    for path in set(directories.values()) - {virtual_environment}:
        path.mkdir(parents=True, exist_ok=True)
    _create_lightweight_gate_virtual_environment(virtual_environment)
    if reusable_environment is not None:
        _attach_read_only_gate_dependencies(virtual_environment, reusable_environment, checkout)
    environment.update({key: str(value) for key, value in directories.items()})
    environment.update(
        {
            "COVERAGE_FILE": str(runtime / "state" / ".coverage"),
            "PATH": _safe_gate_path(
                virtual_environment / "bin",
                source_worktree=source_worktree,
                checkout=checkout,
                tools=runtime / "tools",
                host_path=source.get("PATH"),
            ),
            "PYTHONPATH": os.pathsep.join((str(checkout / "src"), str(checkout))),
            "PYTHONNOUSERSITE": "1",
            "PYTEST_ADDOPTS": "",
            "PIP_CONFIG_FILE": os.devnull,
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
            "NPM_CONFIG_USERCONFIG": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
    )
    if reusable_environment is not None:
        environment.update(
            {
                "ORCHESTRATOR_GATE_READ_ONLY_DEPENDENCY_ENVIRONMENT": str(reusable_environment),
                "UV_NO_SYNC": "1",
            }
        )
    return environment


def _gate_environment_key_is_process_controlled(key: str) -> bool:
    upper = key.upper()
    if upper in {
        "BASH_ENV",
        "CDPATH",
        "ENV",
        "HOME",
        "PATH",
        "SHELL",
        "TMP",
        "TEMP",
        "TMPDIR",
        "VIRTUAL_ENV",
        "VIRTUAL_ENV_PROMPT",
        "ZDOTDIR",
    }:
        return True
    return (
        upper.startswith(
            (
                "COVERAGE_",
                "DYLD_",
                "GIT_",
                "LD_",
                "NPM_",
                "PIP_",
                "PRE_COMMIT_",
                "PYTEST_",
                "PYTHON",
                "RUFF_",
                "UV_",
                "XDG_",
            )
        )
        or upper == "ORCHESTRATOR_EVENT_JOURNAL_PATH"
    )


def _reusable_active_gate_environment(checkout: Path) -> Path | None:
    """Return the active env only for an exact matching locked project.

    The environment is exposed read-only by the process sandbox. A different
    project or lock falls back to a unique writable venv so UV can resolve its
    own dependencies without contaminating the active environment.
    """
    if sys.platform != "darwin":
        return None
    active = Path(sys.prefix).resolve()
    if active == Path(sys.base_prefix).resolve() or not (active / "pyvenv.cfg").is_file():
        return None
    active_project = active.parent
    for filename in ("pyproject.toml", "uv.lock"):
        checkout_contract = checkout / filename
        active_contract = active_project / filename
        try:
            if checkout_contract.read_bytes() != active_contract.read_bytes():
                return None
        except OSError:
            return None
    return active


def _create_lightweight_gate_virtual_environment(target: Path) -> None:
    """Create a minimal writable launcher environment for dependency fallback."""
    bin_dir = target / ("Scripts" if os.name == "nt" else "bin")
    version_dir = f"python{sys.version_info.major}.{sys.version_info.minor}"
    packages = target / (
        "Lib/site-packages" if os.name == "nt" else f"lib/{version_dir}/site-packages"
    )
    bin_dir.mkdir(parents=True, exist_ok=True)
    packages.mkdir(parents=True, exist_ok=True)
    (target / "pyvenv.cfg").write_text(
        f"home = {Path(sys.executable).resolve().parent}\n"
        "include-system-site-packages = false\n"
        f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
        encoding="utf-8",
    )
    for name in ("python", "python3", f"python{sys.version_info.major}.{sys.version_info.minor}"):
        destination = bin_dir / name
        if destination.exists() or destination.is_symlink():
            destination.unlink()
        destination.symlink_to(Path(sys.executable).resolve())


def _attach_read_only_gate_dependencies(target: Path, source: Path, checkout: Path) -> None:
    """Use installed dependencies without importing the server's editable project.

    Isolated Python ignores PYTHONPATH, so it needs a local site configuration
    and local console-script launchers even when dependencies are reused.
    The source environment remains protected by the gate's process sandbox.
    """
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    target_packages = target / "lib" / version / "site-packages"
    source_packages = source / "lib" / version / "site-packages"
    (target_packages / "00_gate_snapshot.pth").write_text(
        f"{checkout / 'src'}\n{checkout}\n{source_packages}\n", encoding="utf-8"
    )
    target_bin = target / "bin"
    source_bin = source / "bin"
    source_shebang = f"#!{source_bin}/python".encode()
    target_shebang = f"#!{target_bin}/python".encode()
    for executable in source_bin.iterdir():
        destination = target_bin / executable.name
        if destination.exists() or destination.is_symlink():
            continue
        if executable.is_file() and not executable.is_symlink():
            with executable.open("rb") as stream:
                first_line = stream.readline()
                if first_line.startswith(source_shebang):
                    destination.write_bytes(
                        target_shebang + first_line[len(source_shebang) :] + stream.read()
                    )
                    destination.chmod(executable.stat().st_mode)
                    continue
        destination.symlink_to(executable)


_HOST_EXECUTABLE_DIRECTORIES = (
    Path(sys.base_prefix) / ("Scripts" if os.name == "nt" else "bin"),
    Path("/opt/homebrew/bin"),
    Path("/opt/homebrew/sbin"),
    Path("/usr/local/bin"),
    Path("/usr/local/sbin"),
    Path("/usr/bin"),
    Path("/usr/sbin"),
    Path("/bin"),
    Path("/sbin"),
)


def _safe_gate_path(
    virtual_environment_bin: Path,
    *,
    source_worktree: Path,
    checkout: Path,
    tools: Path,
    host_path: str | None,
    host_directories: Sequence[Path] = _HOST_EXECUTABLE_DIRECTORIES,
) -> str:
    """Return deterministic launch paths with no project-relative executable dirs.

    Gate commands start with ``uv``, whose own installer puts it in the user's
    home. If the fixed directories do not have it, ``tools`` gets a link to the
    server's ``uv``, and to nothing else from the directory it is in.
    """
    forbidden = (source_worktree.resolve(), checkout.resolve())

    def is_project_relative(path: Path) -> bool:
        return any(path.is_relative_to(root) for root in forbidden)

    retained: list[str] = []
    for candidate in (virtual_environment_bin, *host_directories):
        resolved = candidate.resolve()
        if not resolved.is_dir() or is_project_relative(resolved):
            continue
        rendered = str(resolved)
        if rendered not in retained:
            retained.append(rendered)
    if shutil.which("uv", path=os.pathsep.join(retained)) is None:
        host_uv = shutil.which("uv", path=host_path)
        if host_uv is not None and not is_project_relative(Path(host_uv).resolve()):
            tools.mkdir(parents=True, exist_ok=True)
            (tools / "uv").symlink_to(Path(host_uv).resolve())
            retained.append(str(tools))
    return os.pathsep.join(retained)


def _cleanup_submission_gate_workspace(
    source_worktree: Path,
    workspace: ReadOnlyExecutionWorkspace,
) -> None:
    removal_error = ""
    deadline = perf_counter() + SUBMISSION_GATE_WORKSPACE_CLEANUP_TIMEOUT_SECONDS
    if workspace.checkout.exists():
        # The second --force covers a gate that ran `git worktree lock`. Only
        # this exact disposable checkout is removed; never prune unrelated
        # repository registrations.
        result = _run_gate_worktree_command(
            source_worktree,
            ["remove", "--force", "--force", str(workspace.checkout)],
            deadline=deadline,
        )
        if result.returncode != 0:
            removal_error = result.stderr.strip()
    registered = _gate_worktree_is_registered(
        source_worktree,
        workspace.checkout,
        deadline=deadline,
    )
    if not registered:
        shutil.rmtree(workspace.root, ignore_errors=True)
    if workspace.root.exists() or removal_error or registered:
        detail = removal_error or f"could not remove {workspace.root}"
        if registered:
            detail = f"Git still registers disposable checkout {workspace.checkout}"
        raise SubmissionQualityGateError(
            f"submission quality gate workspace cleanup failed: {detail}"
        )


def _gate_worktree_is_registered(
    source_worktree: Path,
    checkout: Path,
    *,
    deadline: float,
) -> bool:
    result = _run_gate_worktree_command(source_worktree, ["list", "--porcelain"], deadline=deadline)
    if result.returncode != 0:
        raise SubmissionQualityGateError(
            f"submission quality gate could not verify workspace cleanup: {result.stderr.strip()}"
        )
    expected = checkout.resolve()
    return any(
        line.startswith("worktree ") and Path(line.removeprefix("worktree ")).resolve() == expected
        for line in result.stdout.splitlines()
    )


def _run_gate_worktree_command(
    source_worktree: Path,
    args: list[str],
    *,
    deadline: float,
    may_repeat: Callable[[], bool] = lambda: True,
) -> subprocess.CompletedProcess[str]:
    """Run ``git worktree`` again after a failure that may have been a race.

    Every such command first reads the entry of each worktree in the repository,
    and dies if another gate, run or person adds or removes one at that moment.
    That failure is gone on a later attempt. Any other failure is still there on
    the last attempt, whose result is returned for the caller to refuse.
    """
    result = _run_gate_git(source_worktree, ["worktree", *args], check=False, deadline=deadline)
    for delay in _WORKTREE_COMMAND_RETRY_DELAYS_SECONDS:
        if result.returncode == 0 or not may_repeat():
            break
        sleep(delay)
        result = _run_gate_git(source_worktree, ["worktree", *args], check=False, deadline=deadline)
    return result


def _run_gate_git(
    source_worktree: Path,
    args: list[str],
    *,
    check: bool = True,
    deadline: float | None = None,
) -> subprocess.CompletedProcess[str]:
    timeout = 30.0 if deadline is None else deadline - perf_counter()
    if timeout <= 0:
        raise SubmissionQualityGateError(
            "submission quality gate snapshot workspace operation timed out"
        )
    executable_path = _safe_host_executable_path()
    try:
        result = subprocess.run(
            git_command(
                source_worktree,
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                *args,
                executable=shutil.which("git", path=executable_path) or "git",
            ),
            close_fds=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={
                "PATH": executable_path,
                "HOME": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_REPLACE_OBJECTS": "1",
            },
        )
    except subprocess.TimeoutExpired as exc:
        raise SubmissionQualityGateError(
            "submission quality gate snapshot workspace operation timed out"
        ) from exc
    if check and result.returncode != 0:
        raise SubmissionQualityGateError(
            f"submission quality gate snapshot Git operation failed: {result.stderr.strip()}"
        )
    return result


def _safe_host_executable_path() -> str:
    candidates = (
        Path(sys.base_prefix) / ("Scripts" if os.name == "nt" else "bin"),
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        Path("/usr/local/sbin"),
        # On macOS /usr/bin/git is a launcher that looks up and starts this one.
        Path("/Library/Developer/CommandLineTools/usr/bin"),
        Path("/usr/bin"),
        Path("/usr/sbin"),
        Path("/bin"),
        Path("/sbin"),
    )
    retained: list[str] = []
    for candidate in candidates:
        resolved = candidate.resolve()
        rendered = str(resolved)
        if resolved.is_dir() and rendered not in retained:
            retained.append(rendered)
    return os.pathsep.join(retained)


def _is_git_oid(value: str) -> bool:
    return len(value) == 40 and all(character in "0123456789abcdef" for character in value)


async def _bounded_stream_tail(
    stream: asyncio.StreamReader,
) -> tuple[bytes, int, str, bool]:
    tail = bytearray()
    total = 0
    digest = hashlib.sha256()
    while chunk := await stream.read(8192):
        total += len(chunk)
        digest.update(chunk)
        tail.extend(chunk)
        if len(tail) > SUBMISSION_GATE_OUTPUT_BYTES:
            del tail[: len(tail) - SUBMISSION_GATE_OUTPUT_BYTES]
    return bytes(tail), total, digest.hexdigest(), total > SUBMISSION_GATE_OUTPUT_BYTES


def _failure_message(result: SubmissionGateCommandResult) -> str:
    outcome = (
        _timeout_outcome(result)
        if result.status == "timeout"
        else f"failed with exit code {result.exit_code}"
    )
    action = (
        "Pause for operator review before retrying this candidate."
        if result.failure_category == "validation_environment_blockage"
        else "Correct the failure and submit again in this session."
    )
    output = (result.stdout_tail + "\n" + result.stderr_tail).strip()
    suffix = f"\nBounded output tail:\n{output}" if output else ""
    return (
        f"submission quality gate {outcome}; source={result.source}; command={result.command!r}. "
        f"{action}{suffix}"
    )


def _timeout_outcome(result: SubmissionGateCommandResult) -> str:
    return f"timed out at the configured {result.timeout_seconds:g}-second deadline"


__all__ = [
    "SUBMISSION_GATE_MAX_COMMANDS",
    "SUBMISSION_GATE_OUTPUT_BYTES",
    "SUBMISSION_GATE_TIMEOUT_SECONDS",
    "SUPERVISOR_LAUNCH_ERROR_OFFSET",
    "PROJECT_SUBMISSION_GATE_TIMEOUT_SECONDS",
    "GateRejectionEvidence",
    "ReadOnlyExecutionWorkspace",
    "SubmissionGateApplicability",
    "SubmissionGateCommand",
    "SubmissionGateCommandResult",
    "SubmissionGateBoundaryIdentity",
    "SubmissionGateBaseline",
    "SubmissionGateReport",
    "SubmissionValidationWitness",
    "bind_submission_gate_witness",
    "capture_submission_gate_baseline",
    "cleanup_read_only_execution_workspace",
    "enforce_submission_quality_gate",
    "gate_rejection_evidence",
    "join_owned_task",
    "read_supervised_command_status",
    "resolve_submission_gate_commands",
    "resolve_submission_gate_applicability",
    "prepare_read_only_execution_workspace",
    "start_supervised_process",
    "submission_gate_commands_from_baseline",
    "submission_gate_failure_fingerprint",
    "terminate_supervised_process",
]
