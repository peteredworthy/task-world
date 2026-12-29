"""Disposable workspace execution for graph check commands.

Dispatch owns graph command binding and result submission.  This module owns
the short-lived checkout, dependency preparation, child process, bounded
output evidence, and teardown used between those two graph boundaries.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, Literal, cast

from orchestrator.artifacts import ArtifactStore
from orchestrator.git import checkout_never_began, run_worktree_command
from orchestrator.graph import StoredArtifactRef
from orchestrator.graph_runtime.check_ownership import (
    CheckWorkspaceOwnership,
    check_workspace_paths,
    require_check_process_settled,
)
from orchestrator.graph_runtime.errors import WorktreeSettlementError
from orchestrator.graph_runtime.owned_workspace_paths import (
    create_owned_workspace_root,
    remove_unstarted_owned_workspace,
)
from orchestrator.graph_runtime.snapshot_checkout import (
    SnapshotCheckoutError,
    resolve_snapshot_objects,
    snapshot_git_command,
    snapshot_git_environment,
    verify_checkout_tree,
)
from orchestrator.workflow import GraphCheckWorkspaceObserved
from orchestrator.graph_runtime.submission_gate import (
    SUPERVISOR_LAUNCH_ERROR_OFFSET,
    join_owned_task,
    read_supervised_command_status,
    start_supervised_process,
    terminate_supervised_process,
)

CHECK_OUTPUT_EXTERNALIZE_BYTES = 16_384
CHECK_OUTPUT_TAIL_CHARS = 4_000
MAX_CHECK_OUTPUT_CHARS = 20_000
CHECK_DEPENDENCY_TIMEOUT_SECONDS = 180.0
CHECK_WORKTREE_COMMAND_TIMEOUT_SECONDS = 30.0
SNAPSHOT_REF_PATTERN = re.compile(r"^refs/orchestrator/snapshots/(?!.*\.\.)[A-Za-z0-9._-]+$")

WorktreeBoundary = Callable[..., Awaitable[Any]]


class CheckWorkspaceCleanupError(WorktreeSettlementError):
    """A disposable check checkout could not be confirmed removed."""


class CheckWorkspaceIntegrityError(WorktreeSettlementError):
    """A prepared check checkout no longer matches its accepted snapshot."""


class CheckWorkspacePreparationError(WorktreeSettlementError):
    """A check checkout may still be owned by an unconfirmed Git operation."""


class CheckWorkspaceProcessSettlementError(WorktreeSettlementError):
    """A check or dependency process could not be confirmed stopped."""


@dataclass(frozen=True)
class CheckExecutionWorktree:
    path: str
    snapshot_id: str | None = None
    snapshot_ref: str | None = None
    temporary_path: str | None = None
    expected_tree_sha: str | None = None


@dataclass(frozen=True)
class DependencyProvisionResult:
    package_dir: str
    strategy: str
    status: Literal["provisioned", "skipped", "failed"]
    detail: str


@dataclass(frozen=True)
class DependencyInstallPlan:
    """One candidate-owned package installation prepared for supervision."""

    package_dir: str
    manager: str
    strategy: str
    identity: str
    cwd: Path
    argv: tuple[str, ...]


@dataclass(frozen=True)
class CheckWorkspaceExecutionRequest:
    """The non-graph inputs required to execute one bound check."""

    source_worktree_path: str
    invocation: str | list[str]
    command_text: str
    shell: bool
    timeout_seconds: float
    snapshot_id: str | None = None
    snapshot_ref: str | None = None
    expected_commit_sha: str | None = None
    expected_tree_sha: str | None = None
    # An observation command reads exactly one JSON object and cannot
    # implicitly install dependencies or fall back to the shared checkout.
    data_stdin: bytes | None = None
    max_output_bytes: int | None = None


@dataclass(frozen=True)
class CheckWorkspaceExecutionResult:
    """Bounded process evidence plus the exact workspace identity used."""

    worktree: CheckExecutionWorktree
    dependency_provisioning: tuple[DependencyProvisionResult, ...]
    status: Literal["passed", "failed", "timeout"]
    classification: str
    process_launch_error: str | None
    exit_code: int | None
    duration_ms: int
    stdout_tail: str
    stdout_ref: StoredArtifactRef | None
    stderr_tail: str
    stderr_ref: StoredArtifactRef | None
    stdout_output: str
    stderr_output: str


async def execute_check_workspace(
    request: CheckWorkspaceExecutionRequest,
    store: ArtifactStore,
    *,
    worktree_boundary: WorktreeBoundary | None = None,
    process_group_signaler: Callable[[int, int], None] | None = None,
    process_environment: Mapping[str, str] | None = None,
    dependency_timeout_seconds: float = CHECK_DEPENDENCY_TIMEOUT_SECONDS,
    ownership: CheckWorkspaceOwnership | None = None,
) -> CheckWorkspaceExecutionResult:
    """Run one check without ever mutating its source checkout.

    A bound snapshot receives a disposable linked worktree.  An unbound check
    runs in the already-isolated run worktree supplied by dispatch.  The
    process and temporary checkout are both drained on timeout or cancellation.
    """
    if dependency_timeout_seconds <= 0:
        raise ValueError("dependency timeout must be positive")
    worktree = await _prepare_workspace_cancellation_safe(request, worktree_boundary, ownership)
    retain_workspace = False
    try:
        provisioning: list[DependencyProvisionResult] = (
            []
            if request.data_stdin is not None
            else await _provision_check_dependencies(
                worktree,
                request.command_text,
                worktree_boundary=worktree_boundary,
                process_group_signaler=process_group_signaler,
                process_environment=process_environment,
                timeout_seconds=dependency_timeout_seconds,
                ownership=ownership,
            )
        )
        if worktree.temporary_path is not None:
            try:
                if ownership is not None:
                    await ownership.verification_preparing()
                await _run_sync_cancellation_safe(
                    _verify_provisioned_check_worktree,
                    request,
                    worktree,
                    tuple(provisioning),
                    worktree_boundary=worktree_boundary,
                )
                if ownership is not None:
                    await ownership.ready()
            except Exception as exc:
                retain_workspace = True
                raise CheckWorkspaceIntegrityError(
                    f"check snapshot differs after dependency preparation; "
                    f"workspace retained at {worktree.path}: {exc}"
                ) from exc
            except asyncio.CancelledError as exc:
                retain_workspace = True
                raise CheckWorkspaceIntegrityError(
                    f"check snapshot verification cancelled after dependency preparation; "
                    f"workspace retained at {worktree.path}"
                ) from exc
        started = perf_counter()
        stdout, stderr, exit_code, timed_out, launch_error = await _run_check_process(
            request,
            worktree,
            process_group_signaler=process_group_signaler,
            process_environment={}
            if request.data_stdin is not None and process_environment is None
            else process_environment,
            ownership=ownership,
        )
        duration_ms = int((perf_counter() - started) * 1000)
        if request.data_stdin is not None:
            # Check the same authorities again after the last child exits.
            # The command can report a product failure, but cannot publish
            # its own unaccepted edits as an observation of this snapshot.
            await _run_sync_cancellation_safe(
                _validate_check_snapshot, request, worktree_boundary=worktree_boundary
            )
            assert worktree.expected_tree_sha is not None
            await _run_sync_cancellation_safe(
                verify_checkout_tree,
                Path(worktree.path),
                worktree.expected_tree_sha,
                worktree_boundary=worktree_boundary,
            )
        status: Literal["passed", "failed", "timeout"] = (
            "timeout" if timed_out else "passed" if exit_code == 0 else "failed"
        )
        classification = _classify_check_result(
            status=status,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            dependency_provisioning=provisioning,
            process_launch_error=launch_error,
        )
    except WorktreeSettlementError:
        retain_workspace = True
        raise
    finally:
        if not retain_workspace:
            await _cleanup_workspace_cancellation_safe(
                request, worktree, worktree_boundary, ownership
            )
    stdout_tail, stdout_ref = await externalize_output(
        stdout,
        store,
        worktree_boundary=worktree_boundary,
    )
    stderr_tail, stderr_ref = await externalize_output(
        stderr,
        store,
        worktree_boundary=worktree_boundary,
    )
    return CheckWorkspaceExecutionResult(
        worktree=worktree,
        dependency_provisioning=tuple(provisioning),
        status=status,
        classification=classification,
        process_launch_error=(
            f"{type(launch_error).__name__}: {launch_error}" if launch_error is not None else None
        ),
        exit_code=exit_code,
        duration_ms=duration_ms,
        stdout_tail=stdout_tail,
        stdout_ref=stdout_ref,
        stderr_tail=stderr_tail,
        stderr_ref=stderr_ref,
        stdout_output=stdout,
        stderr_output=stderr,
    )


async def _prepare_workspace_cancellation_safe(
    request: CheckWorkspaceExecutionRequest,
    worktree_boundary: WorktreeBoundary | None,
    ownership: CheckWorkspaceOwnership | None,
) -> CheckExecutionWorktree:
    async def prepare() -> CheckExecutionWorktree:
        tree = await _run_sync(
            _validate_check_snapshot, request, worktree_boundary=worktree_boundary
        )
        if ownership is None:
            return await _run_sync(
                _prepare_check_execution_worktree,
                request,
                tree,
                None,
                worktree_boundary=worktree_boundary,
            )
        source = Path(request.source_worktree_path)
        root = (
            await asyncio.to_thread(
                create_owned_workspace_root, ownership.new_ownership_id(), kind="check"
            )
            if tree is not None
            else None
        )
        try:
            await ownership.claim(source, root)
        except Exception as exc:
            # A failed write may already have committed. Preserve the marker
            # so any durable claim still refers to the exact allocated path.
            raise CheckWorkspacePreparationError(
                f"check workspace claim could not be established at {root or source}"
            ) from exc
        try:
            _, checkout = await _run_sync(
                check_workspace_paths,
                ownership.receipt,
                source,
                worktree_boundary=worktree_boundary,
            )
            workspace = await _run_sync(
                _prepare_check_execution_worktree,
                request,
                tree,
                checkout,
                worktree_boundary=worktree_boundary,
            )
            if root is not None:
                await ownership.ready()
            return workspace
        except Exception as exc:
            raise CheckWorkspacePreparationError(
                f"check workspace preparation did not settle at {ownership.receipt.checkout}: {exc}"
            ) from exc

    task = asyncio.create_task(prepare())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as exc:
        workspace = await join_owned_task(task)
        if workspace.temporary_path is not None:
            if ownership is not None:
                await join_owned_task(
                    asyncio.create_task(
                        ownership.preparation_unconfirmed(
                            "Cancellation interrupted Git preparation."
                        )
                    )
                )
            raise CheckWorkspacePreparationError(
                f"check workspace preparation cancelled; retained {workspace.path}"
            ) from exc
        if ownership is not None:
            await _cleanup_workspace_cancellation_safe(
                request, workspace, worktree_boundary, ownership
            )
        raise


def _remove_owned_check_checkout(source_worktree: Path, event: GraphCheckWorkspaceObserved) -> None:
    root, checkout = check_workspace_paths(event, source_worktree)
    if root != checkout:
        _cleanup_check_execution_worktree(str(source_worktree), str(checkout))
        remove_unstarted_owned_workspace(root, event.ownership_id, kind="check")


async def settle_owned_check_workspace(
    source_worktree: str,
    ownership: CheckWorkspaceOwnership,
    *,
    worktree_boundary: WorktreeBoundary | None,
) -> None:
    """Remove an exact owned checkout only after Git and process ownership settle."""
    event = ownership.receipt
    if event.state != "workspace_ready":
        raise CheckWorkspaceCleanupError(
            f"check workspace {event.state} was interrupted before its Git operation "
            f"settled at {event.checkout}; the workspace remains reserved"
        )
    source = Path(source_worktree)
    require_check_process_settled(event)

    async def cleanup() -> None:
        try:
            await ownership.process_settled()
            await ownership.cleanup()
            await _run_sync(
                _remove_owned_check_checkout,
                source,
                ownership.receipt,
                worktree_boundary=worktree_boundary,
            )
            await ownership.settled()
        except Exception as exc:
            raise CheckWorkspaceCleanupError(
                f"check workspace cleanup is unconfirmed at {event.checkout}: {exc}"
            ) from exc

    task = asyncio.create_task(cleanup())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await join_owned_task(task)
        raise


async def _cleanup_workspace_cancellation_safe(
    request: CheckWorkspaceExecutionRequest,
    workspace: CheckExecutionWorktree,
    worktree_boundary: WorktreeBoundary | None,
    ownership: CheckWorkspaceOwnership | None,
) -> None:
    if ownership is not None:
        try:
            await settle_owned_check_workspace(
                request.source_worktree_path, ownership, worktree_boundary=worktree_boundary
            )
        except WorktreeSettlementError:
            raise
        except Exception as exc:
            raise CheckWorkspaceCleanupError(
                f"check workspace cleanup is unconfirmed at {workspace.path}: {exc}"
            ) from exc
    else:
        await _run_sync_cancellation_safe(
            _cleanup_check_execution_worktree,
            request.source_worktree_path,
            workspace.temporary_path,
            worktree_boundary=worktree_boundary,
        )


async def _run_sync(
    operation: Callable[..., Any],
    *args: Any,
    worktree_boundary: WorktreeBoundary | None,
) -> Any:
    if worktree_boundary is None:
        return await asyncio.to_thread(operation, *args)
    return await worktree_boundary(operation, *args, lock_held=True)


async def _run_sync_cancellation_safe(
    operation: Callable[..., Any],
    *args: Any,
    worktree_boundary: WorktreeBoundary | None,
) -> Any:
    """Join dependency preparation before the checkout can be removed."""
    task = asyncio.create_task(_run_sync(operation, *args, worktree_boundary=worktree_boundary))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await join_owned_task(task)
        raise


async def _run_check_process(
    request: CheckWorkspaceExecutionRequest,
    workspace: CheckExecutionWorktree,
    *,
    process_group_signaler: Callable[[int, int], None] | None = None,
    process_environment: Mapping[str, str] | None = None,
    process_label: str = "Check command",
    owner_workspace_path: str | None = None,
    ownership: CheckWorkspaceOwnership | None = None,
) -> tuple[str, str, int | None, bool, OSError | None]:
    if request.shell:
        missing = _missing_simple_shell_executable(request.command_text, workspace.path)
        if missing is not None:
            return "", str(missing), None, False, missing
    argv = (
        ["/bin/sh", "-c", cast(str, request.invocation)]
        if request.shell
        else list(cast(list[str], request.invocation))
    )
    cwd = Path(workspace.path)
    if ownership is not None:
        try:
            await ownership.intent(
                argv=argv,
                source="dependency" if owner_workspace_path is not None else "check",
                timeout_seconds=request.timeout_seconds,
                cwd=cwd,
            )
        except asyncio.CancelledError:
            # No supervisor has been launched.
            await _record_check_process_settled(ownership)
            raise
        except Exception as exc:
            raise CheckWorkspaceProcessSettlementError(
                f"check launch intent could not be recorded at {cwd}: {exc}"
            ) from exc
    try:
        try:
            # A temporary FD avoids pipe backpressure before the supervisor
            # has durably registered the child. The child inherits stdin
            # only, never the path or a copy in the checkout.
            with (
                tempfile.TemporaryFile() if request.data_stdin is not None else nullcontext()
            ) as stream:
                if stream is not None:
                    assert request.data_stdin is not None
                    await _run_sync_cancellation_safe(
                        stream.write, request.data_stdin, worktree_boundary=None
                    )
                    await _run_sync_cancellation_safe(stream.seek, 0, worktree_boundary=None)
                proc, status_fd, control_fd = await start_supervised_process(
                    request.command_text,
                    worktree_path=cwd,
                    environment=os.environ if process_environment is None else process_environment,
                    argv_override=argv,
                    stdin_fd=stream.fileno() if stream is not None else None,
                    protect_dependency_environment=False,
                    ownership=ownership,
                )
        except BaseException:
            # The startup helper joins a held supervisor before reporting failure.
            if ownership is not None:
                await _record_check_process_settled(ownership)
            raise
    except OSError as exc:
        return "", str(exc), None, False, exc
    assert proc.stdout is not None
    assert proc.stderr is not None
    stdout_task = asyncio.create_task(_read_check_stream(proc.stdout, request.max_output_bytes))
    stderr_task = asyncio.create_task(_read_check_stream(proc.stderr, request.max_output_bytes))
    status_task = asyncio.create_task(read_supervised_command_status(status_fd))
    timed_out = False
    exit_code: int | None = None

    async def settle_process() -> None:
        try:
            await terminate_supervised_process(
                proc,
                stdout_task,
                stderr_task,
                status_task,
                control_fd,
                process_group_signaler,
                process_label=process_label,
                ownership=ownership,
            )
        except asyncio.CancelledError:
            # The supervisor helper joins its owned task before propagating
            # cancellation, so this path has already settled the group.
            if ownership is not None:
                await _record_check_process_settled(ownership)
            raise
        except Exception as exc:
            raise CheckWorkspaceProcessSettlementError(
                f"{process_label} process cleanup is unconfirmed; "
                f"workspace retained at {owner_workspace_path or workspace.path}: {exc}"
            ) from exc
        if ownership is not None:
            await _record_check_process_settled(ownership)

    try:
        async with asyncio.timeout(request.timeout_seconds):
            exit_code = await asyncio.shield(status_task)
            if exit_code is None:
                raise CheckProcessSupervisorError("check supervisor exited without command status")
            await asyncio.shield(stdout_task)
            await asyncio.shield(stderr_task)
    except TimeoutError:
        timed_out = True
        await settle_process()
    except asyncio.CancelledError:
        await settle_process()
        raise
    except BaseException:
        await settle_process()
        raise
    else:
        # The shell may exit after closing its streams while another process in
        # its group still owns the snapshot checkout.
        await settle_process()

    stdout_bytes, _, _, stdout_truncated = await stdout_task
    stderr_bytes, _, _, stderr_truncated = await stderr_task
    if stdout_truncated or stderr_truncated:
        raise ValueError(f"data command exceeded output limit of {request.max_output_bytes} bytes")
    launch_error: OSError | None = None
    if exit_code is not None and exit_code <= -SUPERVISOR_LAUNCH_ERROR_OFFSET:
        error_number = -exit_code - SUPERVISOR_LAUNCH_ERROR_OFFSET
        executable = request.invocation[0] if isinstance(request.invocation, list) else "/bin/sh"
        launch_error = OSError(
            error_number or errno.EIO, os.strerror(error_number or errno.EIO), executable
        )
        stderr_bytes = str(launch_error).encode()
        exit_code = None
    return (
        stdout_bytes.decode("utf-8")
        if request.data_stdin is not None
        else _decode_output(stdout_bytes),
        _decode_output(stderr_bytes),
        exit_code,
        timed_out,
        launch_error,
    )


class CheckProcessSupervisorError(Exception):
    """The owned check supervisor did not report a command result."""


async def _read_check_stream(
    stream: asyncio.StreamReader, limit: int | None = None
) -> tuple[bytes, int, str, bool]:
    """Drain oversized output without retaining it all or closing the pipe early."""
    output = bytearray()
    digest = hashlib.sha256()
    total = 0
    while chunk := await stream.read(65536):
        total += len(chunk)
        digest.update(chunk)
        output.extend(chunk if limit is None else chunk[: limit - len(output)])
    return bytes(output), total, digest.hexdigest(), total != len(output)


_POSIX_SHELL_BUILTINS = frozenset(
    {
        ".",
        ":",
        "alias",
        "bg",
        "break",
        "cd",
        "command",
        "continue",
        "eval",
        "exec",
        "exit",
        "export",
        "fc",
        "fg",
        "getopts",
        "hash",
        "jobs",
        "kill",
        "printf",
        "pwd",
        "read",
        "readonly",
        "return",
        "set",
        "shift",
        "times",
        "trap",
        "type",
        "ulimit",
        "unalias",
        "umask",
        "unset",
        "wait",
    }
)


def _missing_simple_shell_executable(command_text: str, workspace_path: str) -> OSError | None:
    """Resolve a simple shell command before launch without reading child output."""
    try:
        parts = shlex.split(command_text)
    except ValueError:
        return None
    if any(any(char in part for char in ";|&<>$`()\n") for part in parts):
        return None
    while parts and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", parts[0]):
        if parts[0].startswith("PATH="):
            # The shell resolves this command under the assigned PATH.
            return None
        parts.pop(0)
    if not parts or parts[0] in _POSIX_SHELL_BUILTINS:
        return None
    executable = parts[0]
    if "/" in executable:
        candidate = Path(executable)
        if not candidate.is_absolute():
            candidate = Path(workspace_path) / candidate
        available = candidate.is_file() and os.access(candidate, os.X_OK)
    else:
        available = shutil.which(executable) is not None
    if available:
        return None
    return FileNotFoundError(f"check executable {executable!r} is unavailable")


async def _record_check_process_settled(ownership: CheckWorkspaceOwnership) -> None:
    try:
        await ownership.process_settled()
    except Exception as exc:
        raise CheckWorkspaceProcessSettlementError(
            f"check process settlement could not be recorded at {ownership.receipt.checkout}: {exc}"
        ) from exc


async def externalize_output(
    output: str,
    store: ArtifactStore,
    *,
    worktree_boundary: WorktreeBoundary | None,
    force: bool = False,
) -> tuple[str, StoredArtifactRef | None]:
    if worktree_boundary is None:
        return await _externalize_check_output(output, store, force=force)
    return await worktree_boundary(
        _externalize_check_output,
        output,
        store,
        force=force,
        lock_held=True,
        offload=False,
    )


async def _externalize_check_output(
    output: str,
    store: ArtifactStore,
    *,
    force: bool = False,
) -> tuple[str, StoredArtifactRef | None]:
    encoded = output.encode("utf-8")
    if not force and len(encoded) <= CHECK_OUTPUT_EXTERNALIZE_BYTES:
        return output, None
    ref = await store.put(encoded, media_type="text/plain", encoding="utf-8")
    return output[-CHECK_OUTPUT_TAIL_CHARS:], ref


def _validate_check_snapshot(request: CheckWorkspaceExecutionRequest) -> str | None:
    if request.data_stdin is not None and (
        request.shell
        or not isinstance(request.invocation, list)
        or not request.invocation
        or not Path(request.invocation[0]).is_absolute()
        or request.max_output_bytes is None
        or request.max_output_bytes < 1
        or request.expected_tree_sha is None
    ):
        raise ValueError("data command requires fixed argv, output limit and an accepted snapshot")
    if all(
        value is None
        for value in (
            request.snapshot_id,
            request.snapshot_ref,
            request.expected_commit_sha,
            request.expected_tree_sha,
        )
    ):
        return None
    if (
        request.snapshot_id is None
        or request.snapshot_ref is None
        or request.expected_commit_sha is None
    ):
        raise ValueError(
            "bound check requires a snapshot ref, snapshot id, and accepted commit identity"
        )
    baseline = (
        request.data_stdin is not None
        and request.snapshot_id == "routine-snapshot"
        and request.snapshot_ref == "HEAD"
    )
    if not baseline and (
        not SNAPSHOT_REF_PATTERN.fullmatch(request.snapshot_ref)
        or request.snapshot_ref != f"refs/orchestrator/snapshots/{request.snapshot_id}"
    ):
        raise ValueError("check snapshot ref does not match its accepted snapshot identity")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", request.expected_commit_sha):
        raise ValueError("check snapshot commit identity is invalid")
    tree_sha, ref_commit = resolve_snapshot_objects(
        request.source_worktree_path,
        f"{request.expected_commit_sha}^{{commit}}^{{tree}}",
        request.snapshot_ref,
    )
    if tree_sha is None:
        raise ValueError("check snapshot commit identity is unavailable")
    if request.expected_tree_sha is not None and request.expected_tree_sha != tree_sha:
        raise ValueError("check snapshot commit does not name its accepted tree")
    _require_check_snapshot_ref(request, ref_commit)
    if baseline:
        verify_checkout_tree(Path(request.source_worktree_path), tree_sha)
    return tree_sha


def _prepare_check_execution_worktree(
    request: CheckWorkspaceExecutionRequest,
    tree_sha: str | None,
    checkout: Path | None,
) -> CheckExecutionWorktree:
    if tree_sha is None:
        return CheckExecutionWorktree(path=str(checkout or request.source_worktree_path))
    assert request.expected_commit_sha is not None
    tempdir = str(
        checkout or Path(tempfile.mkdtemp(prefix="orchestrator-check-snapshot-")).resolve()
    )
    try:
        if checkout is not None:
            checkout.mkdir()
        result = _run_check_worktree_command(
            request.source_worktree_path,
            ["add", "--detach", tempdir, request.expected_commit_sha],
            deadline=perf_counter() + CHECK_WORKTREE_COMMAND_TIMEOUT_SECONDS,
            may_repeat=lambda: checkout_never_began(Path(tempdir)),
        )
    except Exception as exc:
        raise CheckWorkspacePreparationError(
            f"check snapshot checkout preparation did not settle; retained {tempdir}: {exc}"
        ) from exc
    if result.returncode != 0:
        msg = (
            f"failed to create check snapshot worktree; retained {tempdir}: {result.stderr.strip()}"
        )
        raise CheckWorkspacePreparationError(msg)
    workspace = CheckExecutionWorktree(
        path=tempdir,
        snapshot_id=request.snapshot_id,
        snapshot_ref=request.snapshot_ref,
        temporary_path=tempdir,
        expected_tree_sha=tree_sha,
    )
    try:
        assert request.snapshot_ref is not None
        ref_commit, actual_head = resolve_snapshot_objects(tempdir, request.snapshot_ref, "HEAD")
        if request.snapshot_ref == "HEAD":
            # A baseline names the source checkout's HEAD, not this one's.
            (ref_commit,) = resolve_snapshot_objects(request.source_worktree_path, "HEAD")
        _require_check_snapshot_ref(request, ref_commit)
        if actual_head != request.expected_commit_sha:
            raise SnapshotCheckoutError("prepared checkout no longer names the accepted commit")
        verify_checkout_tree(Path(tempdir), tree_sha)
    except Exception as exc:
        raise CheckWorkspacePreparationError(
            f"check snapshot checkout differs from accepted identity; retained {tempdir}: {exc}"
        ) from exc
    return workspace


def _verify_provisioned_check_worktree(
    request: CheckWorkspaceExecutionRequest,
    worktree: CheckExecutionWorktree,
    provisioning: tuple[DependencyProvisionResult, ...],
) -> None:
    if request.expected_commit_sha is None or worktree.expected_tree_sha is None:
        raise SnapshotCheckoutError("bound check snapshot identity is incomplete")
    if not provisioning:
        # Nothing has run in the checkout since its preparation verified it.
        return
    for result in provisioning:
        root = Path(worktree.path) / result.package_dir / "node_modules"
        try:
            mode = root.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise SnapshotCheckoutError(
                f"generated dependency root is not a real directory: {root}"
            )
    generated_roots = tuple(
        str(Path(result.package_dir) / "node_modules") for result in provisioning
    )
    verify_checkout_tree(
        Path(worktree.path), worktree.expected_tree_sha, allowed_generated_roots=generated_roots
    )


def _require_check_snapshot_ref(
    request: CheckWorkspaceExecutionRequest, ref_commit: str | None
) -> None:
    if ref_commit is None or ref_commit != request.expected_commit_sha:
        raise ValueError("check snapshot ref does not name the accepted commit identity")


def _cleanup_check_execution_worktree(
    source_worktree_path: str,
    tempdir: str | None,
) -> None:
    if tempdir is None:
        return
    deadline = perf_counter() + CHECK_WORKTREE_COMMAND_TIMEOUT_SECONDS
    try:
        result = _run_check_worktree_command(
            source_worktree_path, ["remove", "--force", tempdir], deadline=deadline
        )
        if result.returncode:
            raise CheckWorkspaceCleanupError(
                f"check snapshot cleanup failed for {tempdir}: {result.stderr.strip()}"
            )
        listing = _run_check_worktree_command(
            source_worktree_path, ["list", "--porcelain", "-z"], deadline=deadline, text=False
        )
        if listing.returncode:
            raise CheckWorkspaceCleanupError(
                f"check snapshot cleanup is unconfirmed for {tempdir}: "
                f"{os.fsdecode(listing.stderr).strip()}"
            )
        expected = Path(tempdir).resolve()
        registered = any(
            entry.startswith(b"worktree ")
            and Path(os.fsdecode(entry.removeprefix(b"worktree "))).resolve() == expected
            for entry in listing.stdout.split(b"\0")
        )
        if registered or Path(tempdir).exists():
            raise CheckWorkspaceCleanupError(f"check snapshot cleanup is unconfirmed for {tempdir}")
    except CheckWorkspaceCleanupError:
        raise
    except Exception as exc:
        raise CheckWorkspaceCleanupError(
            f"check snapshot cleanup is unconfirmed for {tempdir}: {exc}"
        ) from exc


def _run_check_worktree_command(
    source_worktree_path: str,
    args: list[str],
    *,
    deadline: float,
    may_repeat: Callable[[], bool] = lambda: True,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    def attempt() -> subprocess.CompletedProcess[Any]:
        remaining = deadline - perf_counter()
        if remaining <= 0:
            raise TimeoutError(f"git worktree {args[0]} exceeded its time limit")
        return subprocess.run(
            snapshot_git_command(source_worktree_path, "worktree", *args),
            # A checkout can run long filters; see ``git_command``.
            close_fds=args[0] == "add",
            capture_output=True,
            text=text,
            timeout=remaining,
            check=False,
            env=snapshot_git_environment(),
        )

    return run_worktree_command(attempt, may_repeat=may_repeat)


async def _provision_check_dependencies(
    workspace: CheckExecutionWorktree,
    command_text: str,
    *,
    worktree_boundary: WorktreeBoundary | None,
    process_group_signaler: Callable[[int, int], None] | None,
    process_environment: Mapping[str, str] | None,
    timeout_seconds: float,
    ownership: CheckWorkspaceOwnership | None,
) -> list[DependencyProvisionResult]:
    requested_manager, package_dirs = await _run_sync_cancellation_safe(
        _plan_check_dependency_packages,
        workspace,
        command_text,
        worktree_boundary=worktree_boundary,
    )
    if requested_manager is None:
        return []
    results: list[DependencyProvisionResult] = []
    for package_dir in package_dirs:
        plan = await _run_sync_cancellation_safe(
            _plan_check_dependency_install,
            workspace,
            package_dir,
            requested_manager,
            worktree_boundary=worktree_boundary,
        )
        if isinstance(plan, DependencyProvisionResult):
            results.append(plan)
            continue
        invocation = list(plan.argv)
        request = CheckWorkspaceExecutionRequest(
            source_worktree_path=str(plan.cwd),
            invocation=invocation,
            command_text=shlex.join(invocation),
            shell=False,
            timeout_seconds=timeout_seconds,
        )
        stdout, stderr, exit_code, timed_out, launch_error = await _run_check_process(
            request,
            CheckExecutionWorktree(path=str(plan.cwd)),
            process_group_signaler=process_group_signaler,
            process_environment=process_environment,
            process_label="Dependency setup",
            owner_workspace_path=workspace.path,
            ownership=ownership,
        )
        if launch_error is not None:
            detail = f"{plan.manager} setup could not launch ({plan.identity}): {launch_error}"
            status: Literal["provisioned", "failed"] = "failed"
        elif timed_out:
            detail = (
                f"{plan.manager} install timed out after {timeout_seconds:g} seconds "
                f"({plan.identity})"
            )
            status = "failed"
        elif exit_code == 0:
            detail = f"{plan.manager} install completed for candidate {plan.identity}"
            status = "provisioned"
        else:
            detail = (
                f"{plan.manager} install failed for candidate {plan.identity}: "
                f"{_trim_check_output(stderr or stdout)}"
            )
            status = "failed"
        results.append(DependencyProvisionResult(package_dir, plan.strategy, status, detail))
    return results


def _plan_check_dependency_packages(
    workspace: CheckExecutionWorktree, command_text: str
) -> tuple[str | None, list[str]]:
    """Find candidate packages before any installer is run."""
    requested_manager = _command_node_dependency_manager(command_text)
    if workspace.temporary_path is None or requested_manager is None:
        return None, []
    return requested_manager, _node_package_dirs(Path(workspace.path), command_text)


def _plan_check_dependency_install(
    workspace: CheckExecutionWorktree, package_dir: str, requested_manager: str
) -> DependencyInstallPlan | DependencyProvisionResult:
    """Prepare each package in order, immediately before its installer starts."""
    execution_package_dir = Path(workspace.path) / package_dir
    node_modules = execution_package_dir / "node_modules"
    package_json = execution_package_dir / "package.json"
    manager, lockfile = _candidate_package_manager(execution_package_dir, requested_manager)
    if node_modules.is_symlink() or node_modules.is_file():
        node_modules.unlink()
    elif node_modules.is_dir():
        shutil.rmtree(node_modules)
    if lockfile is None:
        return DependencyProvisionResult(
            package_dir,
            "lockfile_unavailable",
            "failed",
            f"candidate package has no {manager} lockfile; dependencies were not reused",
        )
    try:
        package_hash = _sha256_file(package_json)
        lock_hash = _sha256_file(lockfile)
    except OSError as exc:
        return DependencyProvisionResult(
            package_dir,
            "dependency_identity_unavailable",
            "failed",
            f"could not read candidate package manifest or lockfile: {exc}",
        )
    identity = f"package_json_sha256={package_hash} lockfile_sha256={lock_hash}"
    argv = {
        "npm": ("npm", "ci", "--prefer-offline", "--no-audit", "--no-fund"),
        "pnpm": ("pnpm", "install", "--frozen-lockfile", "--prefer-offline"),
        "yarn": ("yarn", "install", "--frozen-lockfile"),
    }[manager]
    return DependencyInstallPlan(
        package_dir=package_dir,
        manager=manager,
        strategy=f"{manager}_{'ci' if manager == 'npm' else 'install'}",
        identity=identity,
        cwd=execution_package_dir,
        argv=argv,
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _command_node_dependency_manager(command_text: str) -> str | None:
    try:
        lexer = shlex.shlex(command_text, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    at_command = True
    for token in tokens:
        if token and set(token) <= set(";&|"):
            at_command = True
            continue
        if "node_modules/" in token or "node_modules\\" in token:
            return "inferred"
        if not at_command:
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            continue
        executable = Path(token).name
        if executable == "pnpm":
            return "pnpm"
        if executable == "yarn":
            return "yarn"
        if executable in {"npm", "npx"}:
            return "npm"
        if executable in {"vitest", "vite", "tsx"}:
            return "inferred"
        at_command = False
    return None


def _candidate_package_manager(package_dir: Path, requested: str) -> tuple[str, Path | None]:
    lockfiles = {
        "npm": (package_dir / "npm-shrinkwrap.json", package_dir / "package-lock.json"),
        "pnpm": (package_dir / "pnpm-lock.yaml",),
        "yarn": (package_dir / "yarn.lock",),
    }
    manager = requested
    if manager == "inferred":
        try:
            package = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            package = {}
        declared = (
            cast(dict[str, Any], package).get("packageManager")
            if isinstance(package, dict)
            else None
        )
        declared_manager = declared.split("@", 1)[0] if isinstance(declared, str) else None
        if declared_manager in lockfiles:
            manager = declared_manager
        else:
            manager = next(
                (
                    name
                    for name, paths in lockfiles.items()
                    if any(path.is_file() for path in paths)
                ),
                "npm",
            )
    return manager, next((path for path in lockfiles[manager] if path.is_file()), None)


def _node_package_dirs(execution_root: Path, command_text: str) -> list[str]:
    candidates: list[str] = []
    for match in re.finditer(r"(?:--prefix|--dir|--cwd|-C)\s+([^\s;&|]+)", command_text):
        raw_path = match.group(1).strip("'\"")
        if raw_path and not raw_path.startswith(("/", "..")):
            candidates.append(raw_path)
    if "ui/" in command_text and "ui" not in candidates:
        candidates.append("ui")
    if not candidates:
        if (execution_root / "package.json").exists():
            candidates.append(".")
        elif (execution_root / "ui" / "package.json").exists():
            candidates.append("ui")
    output: list[str] = []
    for candidate in candidates:
        normalized = candidate.rstrip("/") or "."
        candidate_path = Path(normalized)
        if candidate_path.is_absolute() or ".." in candidate_path.parts:
            continue
        package_dir = execution_root / candidate_path
        if not package_dir.resolve().is_relative_to(execution_root.resolve()):
            continue
        if normalized not in output and (package_dir / "package.json").exists():
            output.append(normalized)
    return output


def _classify_check_result(
    *,
    status: str,
    exit_code: int | None,
    stdout: str,
    stderr: str,
    dependency_provisioning: list[DependencyProvisionResult],
    process_launch_error: OSError | None = None,
) -> str:
    if status in {"passed", "timeout"}:
        return status
    if any(result.status == "failed" for result in dependency_provisioning):
        return "environment_error"
    if process_launch_error is not None:
        return "tool_unavailable"
    # The child's exit code and wording cannot distinguish an unavailable
    # shell command from a candidate process that intentionally returned 127.
    # Tool unavailability is established at process launch above; dependency
    # setup has its own typed provisioning evidence.
    return "failed"


def _decode_output(output: bytes | None) -> str:
    return "" if output is None else output.decode("utf-8", errors="replace")


def _trim_check_output(output: str) -> str:
    return output if len(output) <= MAX_CHECK_OUTPUT_CHARS else output[-MAX_CHECK_OUTPUT_CHARS:]
