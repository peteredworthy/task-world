"""Disposable workspace execution for graph check commands.

Dispatch owns graph command binding and result submission.  This module owns
the short-lived checkout, dependency preparation, child process, bounded
output evidence, and teardown used between those two graph boundaries.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, Literal, cast

from orchestrator.artifacts import ArtifactStore
from orchestrator.graph import StoredArtifactRef

CHECK_OUTPUT_EXTERNALIZE_BYTES = 16_384
CHECK_OUTPUT_TAIL_CHARS = 4_000
MAX_CHECK_OUTPUT_CHARS = 20_000
SNAPSHOT_REF_PATTERN = re.compile(r"^refs/orchestrator/snapshots/(?!.*\.\.)[A-Za-z0-9._-]+$")

WorktreeBoundary = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class CheckExecutionWorktree:
    path: str
    snapshot_id: str | None = None
    snapshot_ref: str | None = None
    temporary_path: str | None = None


@dataclass(frozen=True)
class DependencyProvisionResult:
    package_dir: str
    strategy: str
    status: Literal["provisioned", "skipped", "failed"]
    detail: str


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
) -> CheckWorkspaceExecutionResult:
    """Run one check without ever mutating its source checkout.

    A bound snapshot receives a disposable linked worktree.  An unbound check
    runs in the already-isolated run worktree supplied by dispatch.  The
    process and temporary checkout are both drained on timeout or cancellation.
    """
    worktree = await _prepare_workspace_cancellation_safe(request, worktree_boundary)
    try:
        provisioning = await _run_sync(
            _provision_check_dependencies,
            worktree,
            request.command_text,
            worktree_boundary=worktree_boundary,
        )
        started = perf_counter()
        stdout, stderr, exit_code, timed_out, launch_error = await _run_check_process(
            request,
            worktree,
        )
        duration_ms = int((perf_counter() - started) * 1000)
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
                f"{type(launch_error).__name__}: {launch_error}"
                if launch_error is not None
                else None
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
    finally:
        await _cleanup_workspace_cancellation_safe(request, worktree, worktree_boundary)


async def _prepare_workspace_cancellation_safe(
    request: CheckWorkspaceExecutionRequest,
    worktree_boundary: WorktreeBoundary | None,
) -> CheckExecutionWorktree:
    task = asyncio.create_task(
        _run_sync(_prepare_check_execution_worktree, request, worktree_boundary=worktree_boundary)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        workspace = await task
        await _cleanup_workspace_cancellation_safe(request, workspace, worktree_boundary)
        raise


async def _cleanup_workspace_cancellation_safe(
    request: CheckWorkspaceExecutionRequest,
    workspace: CheckExecutionWorktree,
    worktree_boundary: WorktreeBoundary | None,
) -> None:
    task = asyncio.create_task(
        _run_sync(
            _cleanup_check_execution_worktree,
            request,
            workspace,
            worktree_boundary=worktree_boundary,
        )
    )
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def _run_sync(
    operation: Callable[..., Any],
    *args: Any,
    worktree_boundary: WorktreeBoundary | None,
) -> Any:
    if worktree_boundary is None:
        return await asyncio.to_thread(operation, *args)
    return await worktree_boundary(operation, *args, lock_held=True)


async def _run_check_process(
    request: CheckWorkspaceExecutionRequest,
    workspace: CheckExecutionWorktree,
) -> tuple[str, str, int | None, bool, OSError | None]:
    if request.shell:
        missing = _missing_simple_shell_executable(request.command_text, workspace.path)
        if missing is not None:
            return "", str(missing), None, False, missing
    try:
        proc = await _start_check_process(request, workspace)
    except OSError as exc:
        return "", str(exc), None, False, exc
    communicate_task = asyncio.create_task(proc.communicate())
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            asyncio.shield(communicate_task),
            timeout=request.timeout_seconds,
        )
        return (
            _decode_output(stdout_bytes),
            _decode_output(stderr_bytes),
            proc.returncode,
            False,
            None,
        )
    except TimeoutError:
        stdout_bytes, stderr_bytes = await _terminate_and_drain_process(proc, communicate_task)
        return _decode_output(stdout_bytes), _decode_output(stderr_bytes), None, True, None
    except asyncio.CancelledError:
        await _terminate_and_drain_process(proc, communicate_task)
        raise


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


async def _start_check_process(
    request: CheckWorkspaceExecutionRequest,
    workspace: CheckExecutionWorktree,
) -> asyncio.subprocess.Process:
    if request.shell:
        start_task = asyncio.create_task(
            asyncio.create_subprocess_shell(
                cast(str, request.invocation),
                cwd=workspace.path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
    else:
        start_task = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *cast(list[str], request.invocation),
                cwd=workspace.path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
    try:
        return await asyncio.shield(start_task)
    except asyncio.CancelledError:
        proc = await start_task
        assert proc.stdout is not None
        assert proc.stderr is not None
        communicate_task = asyncio.create_task(proc.communicate())
        await _terminate_and_drain_process(proc, communicate_task)
        raise


async def _terminate_and_drain_process(
    proc: asyncio.subprocess.Process,
    communicate_task: asyncio.Task[tuple[bytes, bytes]],
) -> tuple[bytes, bytes]:
    if proc.returncode is None:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
    try:
        return await asyncio.shield(communicate_task)
    except asyncio.CancelledError:
        await communicate_task
        raise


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


def _prepare_check_execution_worktree(
    request: CheckWorkspaceExecutionRequest,
) -> CheckExecutionWorktree:
    if request.snapshot_id is None or request.snapshot_ref is None:
        return CheckExecutionWorktree(path=request.source_worktree_path)
    if not SNAPSHOT_REF_PATTERN.fullmatch(request.snapshot_ref):
        msg = f"invalid file-state snapshot ref for check execution: {request.snapshot_ref}"
        raise ValueError(msg)
    tempdir = tempfile.mkdtemp(prefix="orchestrator-check-snapshot-")
    result = subprocess.run(
        ["git", "worktree", "add", "--detach", tempdir, request.snapshot_ref],
        cwd=request.source_worktree_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        shutil.rmtree(tempdir, ignore_errors=True)
        msg = f"failed to create check snapshot worktree: {result.stderr.strip()}"
        raise ValueError(msg)
    workspace = CheckExecutionWorktree(
        path=tempdir,
        snapshot_id=request.snapshot_id,
        snapshot_ref=request.snapshot_ref,
        temporary_path=tempdir,
    )
    if request.expected_commit_sha is not None:
        actual = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=tempdir,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if actual.returncode != 0 or actual.stdout.strip() != request.expected_commit_sha:
            _cleanup_check_execution_worktree(request, workspace)
            raise ValueError("check snapshot ref no longer names the accepted commit")
    return workspace


def _cleanup_check_execution_worktree(
    request: CheckWorkspaceExecutionRequest,
    workspace: CheckExecutionWorktree,
) -> None:
    tempdir = workspace.temporary_path
    if tempdir is None:
        return
    subprocess.run(
        ["git", "worktree", "remove", "--force", tempdir],
        cwd=request.source_worktree_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    shutil.rmtree(tempdir, ignore_errors=True)


def _provision_check_dependencies(
    workspace: CheckExecutionWorktree,
    command_text: str,
) -> list[DependencyProvisionResult]:
    requested_manager = _command_node_dependency_manager(command_text)
    if workspace.temporary_path is None or requested_manager is None:
        return []
    execution_root = Path(workspace.path)
    results: list[DependencyProvisionResult] = []
    for package_dir in _node_package_dirs(execution_root, command_text):
        execution_package_dir = execution_root / package_dir
        node_modules = execution_package_dir / "node_modules"
        package_json = execution_package_dir / "package.json"
        manager, lockfile = _candidate_package_manager(execution_package_dir, requested_manager)
        if node_modules.is_symlink() or node_modules.is_file():
            node_modules.unlink()
        elif node_modules.is_dir():
            shutil.rmtree(node_modules)
        if lockfile is None:
            results.append(
                DependencyProvisionResult(
                    package_dir,
                    "lockfile_unavailable",
                    "failed",
                    f"candidate package has no {manager} lockfile; dependencies were not reused",
                )
            )
            continue

        try:
            package_hash = _sha256_file(package_json)
            lock_hash = _sha256_file(lockfile)
        except OSError as exc:
            results.append(
                DependencyProvisionResult(
                    package_dir,
                    "dependency_identity_unavailable",
                    "failed",
                    f"could not read candidate package manifest or lockfile: {exc}",
                )
            )
            continue
        identity = f"package_json_sha256={package_hash} lockfile_sha256={lock_hash}"
        install_command = {
            "npm": ["npm", "ci", "--prefer-offline", "--no-audit", "--no-fund"],
            "pnpm": ["pnpm", "install", "--frozen-lockfile", "--prefer-offline"],
            "yarn": ["yarn", "install", "--frozen-lockfile"],
        }[manager]
        strategy = f"{manager}_{'ci' if manager == 'npm' else 'install'}"
        try:
            result = subprocess.run(
                install_command,
                cwd=execution_package_dir,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except OSError as exc:
            results.append(
                DependencyProvisionResult(
                    package_dir,
                    strategy,
                    "failed",
                    f"{manager} setup could not launch ({identity}): {exc}",
                )
            )
            continue
        except subprocess.TimeoutExpired as exc:
            results.append(
                DependencyProvisionResult(
                    package_dir,
                    strategy,
                    "failed",
                    f"{manager} install timed out after 180 seconds ({identity}): {exc}",
                )
            )
            continue
        if result.returncode == 0:
            results.append(
                DependencyProvisionResult(
                    package_dir,
                    strategy,
                    "provisioned",
                    f"{manager} install completed for candidate {identity}",
                )
            )
        else:
            results.append(
                DependencyProvisionResult(
                    package_dir,
                    strategy,
                    "failed",
                    f"{manager} install failed for candidate {identity}: "
                    f"{_trim_check_output(result.stderr or result.stdout)}",
                )
            )
        continue
    return results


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
