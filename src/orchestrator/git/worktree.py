"""Git worktree management for run isolation."""

import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

from orchestrator.git.coordination import (
    ensure_coordination_directory,
    open_process_lock_file,
    read_coordination_record,
    unlink_coordination_record,
    write_coordination_record,
)
from orchestrator.git.errors import (
    GitCommandError,
    WorktreeError,
    WorktreeExistsError,
    WorktreeNotFoundError,
)
from orchestrator.git.process import git_command

logger = logging.getLogger(__name__)

# Exact files authored by WorktreeManager. They are outside candidate source
# trees, but a recovery baseline must retain their original checkout bytes.
WORKTREE_METADATA_PATHS = (".worktree-manifest.json", ".claude/settings.local.json")


@contextmanager
def _worktree_process_lock(lock_path: Path) -> Iterator[None]:
    """Own one allocation boundary across independent processes and threads."""
    descriptor = open_process_lock_file(lock_path, create_parent=True)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


@dataclass
class WorktreeInfo:
    """Information about a git worktree."""

    path: Path
    branch: str
    commit: str
    created: bool = False


def get_worktree_git_write_paths(worktree_path: Path) -> list[Path]:
    """Return git metadata paths that a linked worktree may need to modify.

    For a normal repository checkout this returns the local ``.git`` directory.
    For a linked git worktree this returns both the worktree-specific git dir
    (for example ``.git/worktrees/r82``) and the shared common git dir used for
    refs and objects.
    """
    git_path = worktree_path / ".git"
    if git_path.is_dir():
        return [git_path.resolve()]
    if not git_path.is_file():
        return []

    try:
        raw = git_path.read_text().strip()
    except OSError:
        return []

    prefix = "gitdir: "
    if not raw.startswith(prefix):
        return []

    gitdir = Path(raw[len(prefix) :].strip())
    if not gitdir.is_absolute():
        gitdir = (worktree_path / gitdir).resolve()
    else:
        gitdir = gitdir.resolve()

    paths: list[Path] = [gitdir]
    commondir_file = gitdir / "commondir"
    if commondir_file.exists():
        try:
            common_raw = commondir_file.read_text().strip()
        except OSError:
            common_raw = ""
        if common_raw:
            commondir = Path(common_raw)
            if not commondir.is_absolute():
                commondir = (gitdir / commondir).resolve()
            else:
                commondir = commondir.resolve()
            if commondir not in paths:
                paths.append(commondir)
    return paths


def _git_common_directory(worktree_path: Path) -> Path | None:
    paths = get_worktree_git_write_paths(worktree_path)
    if paths:
        return paths[-1]
    # Bare repositories have no .git child. Callers resolve this fallback in
    # a worker thread, never on the API event loop.
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=worktree_path,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return (worktree_path / result.stdout.strip()).resolve()


def get_worktree_preparation_lock_path(repo_path: Path, run_id: str) -> Path | None:
    """Locate exact-run preparation ownership in the shared Git common dir."""
    common_dir = _git_common_directory(repo_path)
    if common_dir is None:
        return None
    digest = hashlib.sha256(os.fsencode(run_id)).hexdigest()
    return common_dir / "orchestrator-locks" / f"prepare-{digest}.lock"


def get_agent_cache_write_paths() -> list[Path]:
    """Return user cache directories that package managers may need to mutate.

    Agent commits run pre-commit hooks that shell out to ``uv``, ``npm``, and
    hook-managed environments under the user's cache directory. Those caches
    must be writable inside the sandbox or the commit step can fail after the
    actual code edits are already complete.
    """
    home = Path.home()
    return [
        home / ".cache",
        home / ".npm",
    ]


class WorktreeManager:
    """Manages git worktrees for run isolation."""

    def __init__(
        self,
        repo_path: Path,
        worktree_dir: Path,
        server_port: int = 8000,
        worktree_base_port: int = 9000,
    ):
        """
        Initialize the worktree manager.

        Args:
            repo_path: Path to the main git repository
            worktree_dir: Directory for worktrees (centralized, from global config)
            server_port: Port the main server runs on (default 8000)
            worktree_base_port: Base port for worktree servers (default 9000)
        """
        self._repo = repo_path
        self._worktree_dir = worktree_dir
        self._server_port = server_port
        self._worktree_base_port = worktree_base_port

    _COUNTER_RE = re.compile(r"^r(\d+)$")

    def _next_counter(self) -> int:
        """Return the next available counter for short worktree directory names.

        Scans ``_worktree_dir`` for directories matching ``r<N>`` and returns
        max(N) + 1, or 1 if none exist.
        """
        max_n = 0
        if self._worktree_dir.is_dir():
            for entry in self._worktree_dir.iterdir():
                m = self._COUNTER_RE.match(entry.name)
                if m:
                    max_n = max(max_n, int(m.group(1)))
        return max_n + 1

    def _repository_identity(self) -> Path:
        paths = get_worktree_git_write_paths(self._repo)
        if paths:
            return paths[-1]
        # Preserve Git's normal error for an invalid repository and support
        # repositories whose common Git directory is not a '.git' child.
        cmd = ["git", "rev-parse", "--git-common-dir"]
        try:
            result = subprocess.run(cmd, cwd=self._repo, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            raise GitCommandError(" ".join(cmd), exc.returncode, exc.stderr) from exc
        return (self._repo / result.stdout.strip()).resolve()

    def _coordination_path(self, kind: str, run_id: str | None = None) -> Path:
        root = self._repository_identity() / "orchestrator-locks"
        if run_id is None:
            return root / f"{kind}.lock"
        digest = hashlib.sha256(os.fsencode(run_id)).hexdigest()
        return root / f"{kind}-{digest}.lock"

    def _reserve_short_path(self) -> Path:
        """Reserve one short path atomically in the shared worktree directory."""
        self._worktree_dir.mkdir(parents=True, exist_ok=True)
        while True:
            candidate = self._worktree_dir / f"r{self._next_counter()}"
            try:
                candidate.mkdir()
            except FileExistsError:
                continue
            return candidate

    @staticmethod
    def _discard_empty_reservation(path: Path) -> None:
        """Remove only our empty reservation after Git refuses to add it."""
        try:
            path.rmdir()
        except OSError:
            # Git may already have removed it or left files needing inspection.
            pass

    def _pending_paths(self, run_id: str, token: str) -> tuple[Path, Path]:
        marker = self._coordination_path("pending", run_id)
        repo_digest = hashlib.sha256(os.fsencode(self._repository_identity())).hexdigest()
        proof = (
            self._worktree_dir / ".orchestrator-pending" / f"{repo_digest}-{marker.name}-{token}"
        )
        return marker, proof

    def _write_pending_record(self, path: Path, value: str, *, exclusive: bool) -> None:
        write_coordination_record(path, value, exclusive=exclusive)

    def _unlink_pending_record(self, path: Path) -> None:
        unlink_coordination_record(path)

    def _update_pending(self, run_id: str, **updates: object) -> None:
        pending = self._pending_data(run_id)
        if pending is None:
            raise ValueError("pending worktree marker disappeared")
        marker, old_proof, data = pending
        data.update(updates)
        token = secrets.token_hex(16)
        data["proof_token"] = token
        _, new_proof = self._pending_paths(run_id, token)
        encoded = json.dumps(data, sort_keys=True)
        # The marker is the commit point. A crash before its atomic replace
        # leaves the previous immutable proof authoritative; a crash after it
        # leaves the new proof authoritative. Orphans never block a retry.
        self._write_pending_record(new_proof, encoded, exclusive=True)
        try:
            self._write_pending_record(marker, encoded, exclusive=False)
        except BaseException:
            try:
                self._unlink_pending_record(new_proof)
            except OSError:
                pass
            raise
        try:
            self._unlink_pending_record(old_proof)
        except OSError:
            logger.warning("Could not remove superseded worktree proof: %s", old_proof)

    def _record_pending_base(self, run_id: str, ref: str) -> None:
        result = subprocess.run(
            git_command(self._repo, "rev-parse", "--verify", f"{ref}^{{commit}}"),
            close_fds=False,
            check=True,
            capture_output=True,
            text=True,
        )
        self._update_pending(run_id, base_commit=result.stdout.strip())

    def _record_pending_metadata(self, run_id: str, path: Path, names: tuple[str, ...]) -> None:
        metadata = {name: hashlib.sha256((path / name).read_bytes()).hexdigest() for name in names}
        self._update_pending(run_id, metadata=metadata)

    def _pending_data(self, run_id: str) -> tuple[Path, Path, dict[str, object]] | None:
        marker = self._coordination_path("pending", run_id)
        try:
            marker_text = read_coordination_record(marker)
        except FileNotFoundError:
            return None
        raw_marker: object = json.loads(marker_text)
        if not isinstance(raw_marker, dict):
            raise ValueError("pending worktree origin is not proven")
        marker_data = cast(dict[str, object], raw_marker)
        token = marker_data.get("proof_token")
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ValueError("pending worktree proof identity is invalid")
        _, proof = self._pending_paths(run_id, token)
        proof_data = json.loads(read_coordination_record(proof))
        if marker_data != proof_data:
            raise ValueError("pending worktree origin is not proven")
        return marker, proof, marker_data

    def _check_pending_checkout_clean(self, path: Path, data: dict[str, object]) -> None:
        raw_expected = data.get("metadata")
        if not isinstance(raw_expected, dict):
            raise ValueError("pending metadata evidence is invalid")
        expected = cast(dict[str, object], raw_expected)
        managed_venv = data.get("venv_setup_started") is True
        venv = path / ".venv"
        if managed_venv and venv.is_symlink():
            raise ValueError("pending worktree virtual environment is a symlink")
        for name, digest in expected.items():
            if name not in WORKTREE_METADATA_PATHS or not isinstance(digest, str):
                raise ValueError("pending metadata evidence is invalid")
            target = path / name
            if target.is_symlink() or not target.is_file():
                raise ValueError("pending metadata was changed")
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise ValueError("pending metadata was changed")
        status = subprocess.run(
            [
                "git",
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
            ],
            cwd=path,
            check=True,
            capture_output=True,
        )
        for entry in status.stdout.split(b"\0"):
            if not entry:
                continue
            state, name = entry[:2], os.fsdecode(entry[3:])
            if state not in (b"??", b"!!"):
                raise ValueError("pending worktree contains unproven changes")
            if managed_venv and name.startswith(".venv/") and venv.is_dir():
                # uv owns this generated directory. It is moved intact into
                # quarantine and never traversed or deleted during recovery.
                continue
            if name in expected:
                continue
            if not name.endswith("/") or not any(key.startswith(name) for key in expected):
                raise ValueError("pending worktree contains unproven changes")
            directory = path / name
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("pending worktree contains an unproven directory")
            directories = [directory]
            while directories:
                for target in directories.pop().iterdir():
                    relative = target.relative_to(path).as_posix()
                    if target.is_symlink():
                        raise ValueError("pending worktree contains an unproven symlink")
                    if target.is_dir():
                        if not any(key.startswith(relative + "/") for key in expected):
                            raise ValueError("pending worktree contains unproven changes")
                        directories.append(target)
                    elif relative not in expected:
                        raise ValueError("pending worktree contains unproven changes")

    def complete_creation(self, run_id: str, worktree_path: Path) -> None:
        """Forget a pending marker only after the caller durably committed readiness."""
        with _worktree_process_lock(self._coordination_path("run", run_id)):
            try:
                pending = self._pending_data(run_id)
                if pending is None:
                    return
                marker, proof, data = pending
                if data.get("path") != str(worktree_path.resolve()) or data.get("branch") != (
                    f"orchestrator/run-{run_id}"
                ):
                    raise ValueError("pending worktree does not match committed checkout")
                self._unlink_pending_record(marker)
                self._unlink_pending_record(proof)
            except (OSError, ValueError, TypeError) as exc:
                raise WorktreeError(
                    f"Cannot finalize pending worktree for run {run_id}: {exc}"
                ) from exc

    def _recover_incomplete_creation(self, run_id: str) -> None:
        """Preserve and detach a proven, unfinished checkout before retrying.

        A quarantined checkout is never deleted, including if a nonparticipating
        writer changes it between inspection and recovery. Unknown origins or
        changes are refused with the checkout preserved.
        """
        try:
            pending = self._pending_data(run_id)
            if pending is None:
                return
            marker, proof, data = pending
            raw_path = data["path"]
            if not isinstance(raw_path, str):
                raise ValueError("invalid pending worktree path")
            path = Path(raw_path)
            branch = f"orchestrator/run-{run_id}"
            if (
                not path.is_absolute()
                or path.parent != self._worktree_dir.resolve()
                or not self._COUNTER_RE.fullmatch(path.name)
                or data["branch"] != branch
            ):
                raise ValueError("invalid pending worktree identity")
            with _worktree_process_lock(self._coordination_path("repository")):
                raw_quarantine = data.get("quarantine")
                registered = next((wt for wt in self.list() if wt.path.resolve() == path), None)
                if raw_quarantine is None and registered is None:
                    if path.exists():
                        # An unregistered reservation must still be empty.
                        path.rmdir()
                    subprocess.run(
                        ["git", "worktree", "prune"],
                        cwd=self._repo,
                        check=True,
                        capture_output=True,
                    )
                else:
                    base = data.get("base_commit")
                    if not isinstance(base, str) or not base:
                        raise ValueError("pending worktree has no proven base commit")
                    quarantine_root = ensure_coordination_directory(
                        self._worktree_dir, ".orchestrator-quarantine"
                    )
                    if raw_quarantine is None:
                        if (
                            registered is None
                            or registered.branch != branch
                            or registered.commit != base
                        ):
                            raise ValueError("pending worktree has unproven branch or commits")
                        self._check_pending_checkout_clean(path, data)
                        quarantine = quarantine_root / f"{secrets.token_hex(16)}"
                        self._update_pending(run_id, quarantine=str(quarantine))
                    else:
                        if not isinstance(raw_quarantine, str):
                            raise ValueError("invalid quarantine identity")
                        quarantine = Path(raw_quarantine)
                        if quarantine.parent != quarantine_root or not re.fullmatch(
                            r"[0-9a-f]{32}", quarantine.name
                        ):
                            raise ValueError("invalid quarantine identity")
                    if path.exists():
                        if quarantine.exists() or registered is None or registered.branch != branch:
                            raise ValueError("pending checkout cannot be safely moved")
                        self._check_pending_checkout_clean(path, data)
                        subprocess.run(
                            ["git", "worktree", "move", str(path), str(quarantine)],
                            cwd=self._repo,
                            check=True,
                            capture_output=True,
                            text=True,
                        )
                    if quarantine.is_symlink() or not quarantine.is_dir():
                        raise ValueError("pending checkout quarantine is missing or unsafe")
                    git_paths = get_worktree_git_write_paths(quarantine)
                    if not git_paths or git_paths[-1] != self._repository_identity():
                        raise ValueError("quarantined checkout belongs to another repository")
                    head = subprocess.run(
                        ["git", "rev-parse", "HEAD"],
                        cwd=quarantine,
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip()
                    if head != base:
                        raise ValueError(f"quarantined checkout has unproven commits: {quarantine}")
                    self._check_pending_checkout_clean(quarantine, data)
                    current = subprocess.run(
                        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                        cwd=quarantine,
                        capture_output=True,
                        text=True,
                    )
                    if current.returncode == 0:
                        if current.stdout.strip() != branch:
                            raise ValueError("quarantined checkout belongs to another branch")
                        subprocess.run(
                            ["git", "switch", "--quiet", "--detach"],
                            cwd=quarantine,
                            check=True,
                            capture_output=True,
                            text=True,
                        )
                    elif current.returncode != 1:
                        raise ValueError("cannot determine quarantined checkout branch")
                    branch_head = subprocess.run(
                        ["git", "rev-parse", "--verify", branch],
                        cwd=self._repo,
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip()
                    if branch_head != base:
                        raise ValueError(f"pending branch changed; preserved at {quarantine}")
            latest = self._pending_data(run_id)
            if latest is None:
                raise ValueError("pending marker disappeared during recovery")
            marker, proof, _ = latest
            self._unlink_pending_record(marker)
            self._unlink_pending_record(proof)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.CalledProcessError,
            GitCommandError,
        ) as exc:
            raise WorktreeError(
                f"Cannot recover incomplete worktree creation for run {run_id}: {exc}"
            ) from exc

    @contextmanager
    def _creating_worktree(
        self, run_id: str, path: Path, branch: str, *, defer_completion: bool = False
    ) -> Iterator[None]:
        """Record allocation until setup completes, cleaning failed attempts."""
        token = secrets.token_hex(16)
        marker, proof = self._pending_paths(run_id, token)
        try:
            data = json.dumps(
                {
                    "path": str(path.resolve()),
                    "branch": branch,
                    "base_commit": None,
                    "metadata": {},
                    "proof_token": token,
                },
                sort_keys=True,
            )
            self._write_pending_record(proof, data, exclusive=True)
            try:
                self._write_pending_record(marker, data, exclusive=True)
            except OSError:
                self._unlink_pending_record(proof)
                raise
        except OSError:
            self._discard_empty_reservation(path)
            raise
        try:
            yield
        except BaseException:
            try:
                self._recover_incomplete_creation(run_id)
            except WorktreeError:
                logger.exception("Could not clean incomplete worktree for run %s", run_id)
            raise
        else:
            if not defer_completion:
                latest = self._pending_data(run_id)
                if latest is None:
                    raise WorktreeError("pending marker disappeared during creation")
                marker, proof, _ = latest
                self._unlink_pending_record(marker)
                self._unlink_pending_record(proof)

    def _finish_new_worktree(self, path: Path, run_id: str, branch: str) -> WorktreeInfo:
        # A worktree needs its own venv: a symlink can redirect the main
        # server's editable install into the worktree during uv sync.
        if not (path / ".venv").exists():
            self._update_pending(run_id, venv_setup_started=True)
            self._create_worktree_venv(path)
        self._write_manifest(path, run_id, branch, self._worktree_number_from_path(path))
        self._record_pending_metadata(run_id, path, WORKTREE_METADATA_PATHS[:1])
        self._write_sandbox_settings(path)
        self._record_pending_metadata(run_id, path, WORKTREE_METADATA_PATHS)
        self._run_worktree_setup(path)
        cmd = ["git", "rev-parse", "HEAD"]
        try:
            result = subprocess.run(
                git_command(path, "rev-parse", "HEAD"),
                close_fds=False,
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            raise GitCommandError(" ".join(cmd), exc.returncode, exc.stderr) from exc
        return WorktreeInfo(
            path=path.resolve(), branch=branch, commit=result.stdout.strip(), created=True
        )

    def _write_manifest(
        self,
        worktree_path: Path,
        run_id: str,
        branch: str,
        worktree_number: int,
    ) -> None:
        """Write a `.worktree-manifest.json` into the worktree directory.

        The manifest declares identity, assigned port, and main server URL so
        that startup guards and agents can discover their configuration.
        """
        worktree_name = f"r{worktree_number}"
        assigned_port = self._worktree_base_port + worktree_number
        manifest = {
            "is_worktree": True,
            "worktree_number": worktree_number,
            "worktree_name": worktree_name,
            "main_repo_path": str(self._repo),
            "main_server_url": f"http://localhost:{self._server_port}",
            "assigned_port": assigned_port,
            "run_id": run_id,
            "branch": branch,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        manifest_path = worktree_path / ".worktree-manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")

        # Ensure the manifest is git-ignored so it doesn't count as an
        # untracked file (which would block non-force worktree deletion).
        # Worktrees share the main repo's .git/info/exclude, not their own.
        _entry = ".worktree-manifest.json"
        try:
            exclude_file = self._repository_identity() / "info" / "exclude"
            exclude_file.parent.mkdir(parents=True, exist_ok=True)
            existing = exclude_file.read_text() if exclude_file.exists() else ""
            if _entry not in existing:
                with exclude_file.open("a") as f:
                    f.write(f"{_entry}\n")
        except OSError:
            pass  # Best-effort; won't block worktree usage

        logger.info("Wrote worktree manifest: %s (port=%d)", manifest_path, assigned_port)

    def _write_sandbox_settings(self, worktree_path: Path) -> None:
        """Write a ``.claude/settings.local.json`` with absolute-path sandbox rules.

        All reads are denied by default (``denyRead: ["/"]``), then re-allowed
        only for the worktree, temp directories, and essential system paths.
        Because ``allowWrite`` is a strict allowlist, anything not in it is
        already write-denied.  ``denyWrite`` is used for any ``allowRead`` paths
        that should be readable but not writable.
        """
        wt_abs = str(worktree_path.resolve())
        repo_abs = str(self._repo.resolve())
        tmp_dir = os.environ.get("TMPDIR", "/tmp").rstrip("/")
        git_write_paths = [str(path) for path in get_worktree_git_write_paths(worktree_path)]
        cache_write_paths = [str(path) for path in get_agent_cache_write_paths()]

        # Paths the agent can read for context but must not modify.
        read_only_paths = [
            f"{repo_abs}/src",
            f"{repo_abs}/scripts",
            f"{repo_abs}/ui",
            # Knowledge graph — agents can query it even if the worktree copy
            # is missing or stale (e.g. when worktree setup was skipped).
            f"{repo_abs}/graphify-out",
        ]

        settings = {
            "autoMemoryEnabled": False,
            "permissions": {
                "allow": [
                    f"Read({wt_abs}/**)",
                    f"Edit({wt_abs}/**)",
                    f"Write({wt_abs}/**)",
                    f"Glob({wt_abs}/**)",
                    f"Grep({wt_abs}/**)",
                ],
                "deny": [],
            },
            "sandbox": {
                "enabled": True,
                "filesystem": {
                    "denyRead": ["/"],
                    "allowRead": [
                        wt_abs,
                        "/tmp",
                        tmp_dir,
                        "/usr",
                        "/System",
                        "/Library",
                        "/bin",
                        "/sbin",
                        "/private/var",
                        "/private/etc",
                        "/opt/homebrew",
                        "/dev",
                        f"{repo_abs}/.git",
                        *git_write_paths,
                        *cache_write_paths,
                        *read_only_paths,
                    ],
                    "allowWrite": [
                        wt_abs,
                        "/tmp",
                        tmp_dir,
                        *git_write_paths,
                        *cache_write_paths,
                    ],
                    "denyWrite": read_only_paths,
                },
                "network": {
                    "allowedDomains": ["*"],
                },
            },
        }

        settings_dir = worktree_path / ".claude"
        settings_dir.mkdir(parents=True, exist_ok=True)
        settings_path = settings_dir / "settings.local.json"
        settings_path.write_text(json.dumps(settings, indent=2) + "\n")

        # Git-ignore settings.local.json so it doesn't pollute the worktree
        _entry = ".claude/settings.local.json"
        try:
            exclude_file = self._repository_identity() / "info" / "exclude"
            existing = exclude_file.read_text() if exclude_file.exists() else ""
            if _entry not in existing:
                with exclude_file.open("a") as f:
                    f.write(f"{_entry}\n")
        except OSError:
            pass

        logger.info("Wrote sandbox settings: %s", settings_path)

    @staticmethod
    def _worktree_number_from_path(worktree_path: Path) -> int:
        """Extract the worktree number from a path like ``worktrees/r27``."""
        m = re.match(r"^r(\d+)$", worktree_path.name)
        return int(m.group(1)) if m else 0

    @staticmethod
    def _create_worktree_venv(worktree_path: Path) -> None:
        """Create an independent virtual environment in a worktree.

        Runs ``uv sync`` which creates the ``.venv``, installs all dependencies,
        and sets up the editable install pointing at the *worktree's* ``src/``.
        With uv's global cache (hardlinks), this adds negligible disk overhead.
        """
        logger.info("Creating independent venv in %s", worktree_path)
        try:
            subprocess.run(
                ["uv", "sync", "--frozen"],
                cwd=worktree_path,
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except FileNotFoundError:
            logger.warning("uv not found; falling back to venv symlink")
            main_venv = worktree_path.parent.parent / ".venv"
            if main_venv.exists() and not (worktree_path / ".venv").exists():
                (worktree_path / ".venv").symlink_to(main_venv.resolve())
        except subprocess.TimeoutExpired:
            logger.warning("uv sync timed out after 120s in %s", worktree_path)
        except subprocess.CalledProcessError as e:
            logger.warning(
                "uv sync failed in %s (exit %d): %s",
                worktree_path,
                e.returncode,
                e.stderr.strip() if e.stderr else "(no output)",
            )

    def _run_worktree_setup(self, worktree_path: Path) -> None:
        """Run the project's worktree setup script if it exists.

        Looks for ``scripts/worktree/setup.sh`` in the main repo and executes
        it with ``<worktree-path> <main-repo-path>`` as arguments.  Failures
        are logged but do **not** prevent the worktree from being used.
        """
        setup_script = self._repo / "scripts" / "worktree" / "setup.sh"
        if not setup_script.exists():
            return

        cmd = [str(setup_script), str(worktree_path), str(self._repo)]
        logger.info("Running worktree setup: %s", " ".join(cmd))
        try:
            subprocess.run(
                cmd,
                cwd=self._repo,
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            logger.warning("Worktree setup script timed out after 120s")
        except subprocess.CalledProcessError as e:
            logger.warning(
                "Worktree setup script failed (exit %d): %s",
                e.returncode,
                e.stderr.strip() if e.stderr else "(no output)",
            )
        except OSError as e:
            logger.warning("Could not run worktree setup script: %s", e)

    def create(self, run_id: str, base_branch: str = "main") -> WorktreeInfo:
        """
        Create a new worktree for a run.

        Uses a short counter-based directory name (``r1``, ``r2``, …) to keep
        paths short. The branch name ``orchestrator/run-{run_id}`` is kept
        unchanged for identification.

        Args:
            run_id: Unique identifier for the run
            base_branch: Branch to create the worktree from

        Returns:
            WorktreeInfo with path, branch, and commit

        Raises:
            WorktreeExistsError: If worktree already exists
            GitCommandError: If git command fails
        """
        with _worktree_process_lock(self._coordination_path("run", run_id)):
            return self._create_owned(run_id, base_branch)

    def _create_owned(self, run_id: str, base_branch: str) -> WorktreeInfo:
        branch_name = f"orchestrator/run-{run_id}"
        self._recover_incomplete_creation(run_id)

        # Check if a worktree for this run already exists (by branch)
        for wt in self.list():
            if wt.branch == branch_name:
                raise WorktreeExistsError(run_id, str(wt.path))

        # Reserve the short name before Git starts, including across repos
        # sharing the same centralized worktree directory.
        worktree_path = self._reserve_short_path()

        # Create worktree with new branch
        cmd = [
            "git",
            "worktree",
            "add",
            "-b",
            branch_name,
            str(worktree_path),
            base_branch,
        ]
        with self._creating_worktree(run_id, worktree_path, branch_name):
            try:
                with _worktree_process_lock(self._coordination_path("repository")):
                    self._record_pending_base(run_id, base_branch)
                    subprocess.run(cmd, cwd=self._repo, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as e:
                raise GitCommandError(" ".join(cmd), e.returncode, e.stderr) from e
            info = self._finish_new_worktree(worktree_path, run_id, branch_name)
            return info

    def checkout(self, run_id: str, commit: str, worktree_path: str | Path) -> None:
        """Checkout a commit in a worktree, keeping HEAD on the run's branch.

        Uses ``git checkout -B <branch> <commit>`` so the branch pointer moves
        to the target commit without detaching HEAD.  This prevents the agent
        from accidentally committing to ``main`` or another shared branch.

        Args:
            run_id: Run identifier (used to derive the branch name).
            commit: The commit SHA to check out.
            worktree_path: Filesystem path of the worktree.

        Raises:
            GitCommandError: If the checkout fails.
        """
        branch_name = f"orchestrator/run-{run_id}"
        cmd = ["git", "checkout", "-B", branch_name, commit]
        try:
            subprocess.run(
                cmd,
                cwd=str(worktree_path),
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            raise GitCommandError(" ".join(cmd), e.returncode, e.stderr) from e

    def ensure_branch(self, run_id: str, worktree_path: str | Path) -> None:
        """Ensure a worktree's HEAD is on its run branch, not detached.

        If HEAD is already on the correct branch this is a no-op.

        Args:
            run_id: Run identifier (used to derive the branch name).
            worktree_path: Filesystem path of the worktree.

        Raises:
            GitCommandError: If the checkout fails.
        """
        branch_name = f"orchestrator/run-{run_id}"
        # Check if already on the right branch
        try:
            result = subprocess.run(
                git_command(worktree_path, "symbolic-ref", "--short", "HEAD"),
                close_fds=False,
                capture_output=True,
                text=True,
                check=True,
            )
            if result.stdout.strip() == branch_name:
                return
        except subprocess.CalledProcessError:
            pass  # Detached HEAD — need to re-attach

        cmd = ["git", "checkout", branch_name]
        try:
            subprocess.run(
                cmd,
                cwd=str(worktree_path),
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            raise GitCommandError(" ".join(cmd), e.returncode, e.stderr) from e

    def ensure_exists(
        self,
        run_id: str,
        base_branch: str = "main",
        worktree_path: str | None = None,
        *,
        defer_completion: bool = False,
    ) -> WorktreeInfo:
        """Ensure a worktree exists for a run, recreating it if the directory is missing.

        Unlike ``create()``, this method handles the case where the worktree
        directory was deleted (e.g., by cleanup) but the git branch may still
        exist from the original creation. It:

        1. Returns immediately if the directory already exists (checks provided
           ``worktree_path`` first, then searches by branch name).
        2. Prunes stale git worktree entries (where the directory is gone).
        3. If the branch ``orchestrator/run-{run_id}`` already exists, creates
           the worktree pointing to that branch (preserving git history).
        4. If the branch doesn't exist, creates a fresh worktree and branch
           from ``base_branch`` (same as ``create()``).

        Args:
            run_id: Unique identifier for the run
            base_branch: Branch to use if a fresh worktree must be created
            worktree_path: Known path for this worktree (from the run record).
                If provided and exists, used directly. Otherwise searches by
                branch name or allocates a new counter-based path.

        Returns:
            WorktreeInfo with path, branch, and commit

        Raises:
            GitCommandError: If git command fails
        """
        with _worktree_process_lock(self._coordination_path("run", run_id)):
            return self._ensure_exists_owned(run_id, base_branch, worktree_path, defer_completion)

    def _ensure_exists_owned(
        self, run_id: str, base_branch: str, worktree_path: str | None, defer_completion: bool
    ) -> WorktreeInfo:
        branch_name = f"orchestrator/run-{run_id}"
        self._recover_incomplete_creation(run_id)

        # Try the provided path first
        if worktree_path:
            wt_path = Path(worktree_path)
            if wt_path.exists():
                git_marker = wt_path / ".git"
                if not git_marker.exists():
                    # Directory exists but .git is missing — broken worktree
                    logger.warning(f"Worktree directory {wt_path} exists but has no .git file")
                else:
                    try:
                        result = subprocess.run(
                            git_command(wt_path, "rev-parse", "HEAD"),
                            close_fds=False,
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        return WorktreeInfo(
                            path=wt_path.resolve(),
                            branch=branch_name,
                            commit=result.stdout.strip(),
                        )
                    except subprocess.CalledProcessError:
                        pass  # Fall through to recreate

        # Search existing worktrees by branch name
        for wt in self.list():
            if wt.branch == branch_name and wt.path.exists() and (wt.path / ".git").exists():
                return wt

        # Also check legacy path format for backward compat
        legacy_path = self._worktree_dir / f"run-{run_id}"
        if legacy_path.exists():
            legacy_git_marker = legacy_path / ".git"
            if not legacy_git_marker.exists():
                logger.warning(
                    f"Legacy worktree directory {legacy_path} exists but has no .git file"
                )
            else:
                try:
                    result = subprocess.run(
                        ["git", "rev-parse", "HEAD"],
                        cwd=legacy_path,
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    return WorktreeInfo(
                        path=legacy_path.resolve(),
                        branch=branch_name,
                        commit=result.stdout.strip(),
                    )
                except subprocess.CalledProcessError:
                    pass

        new_path = self._reserve_short_path()
        with self._creating_worktree(
            run_id, new_path, branch_name, defer_completion=defer_completion
        ):
            cmd = ["git", "worktree", "add"]
            try:
                # Do not hold the repo lock across environment setup.
                with _worktree_process_lock(self._coordination_path("repository")):
                    subprocess.run(
                        git_command(self._repo, "worktree", "prune"),
                        close_fds=False,
                        capture_output=True,
                    )
                    branch_exists = (
                        subprocess.run(
                            git_command(self._repo, "rev-parse", "--verify", branch_name),
                            close_fds=False,
                            capture_output=True,
                        ).returncode
                        == 0
                    )
                    if branch_exists:
                        cmd = ["git", "worktree", "add", str(new_path), branch_name]
                    else:
                        cmd = [
                            "git",
                            "worktree",
                            "add",
                            "-b",
                            branch_name,
                            str(new_path),
                            base_branch,
                        ]
                    self._record_pending_base(run_id, branch_name if branch_exists else base_branch)
                    subprocess.run(cmd, cwd=self._repo, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as e:
                raise GitCommandError(" ".join(cmd), e.returncode, e.stderr) from e
            info = self._finish_new_worktree(new_path, run_id, branch_name)
            return info

    def delete_path(self, worktree_path: str | Path, force: bool = False) -> None:
        """Remove a worktree by its filesystem path.

        Args:
            worktree_path: Absolute path to the worktree directory
            force: Force removal even with uncommitted changes

        Raises:
            WorktreeNotFoundError: If worktree doesn't exist
            GitCommandError: If git command fails
        """
        wt_path = Path(worktree_path)
        if not wt_path.exists():
            raise WorktreeNotFoundError("(path)", str(wt_path))

        cmd: list[str] = ["git", "worktree", "remove"]
        if force:
            cmd.append("--force")
        cmd.append(str(wt_path))

        try:
            subprocess.run(
                cmd,
                cwd=self._repo,
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            raise GitCommandError(" ".join(cmd), e.returncode, e.stderr) from e

    def delete(self, run_id: str, force: bool = False) -> None:
        """
        Remove worktree for a run.

        Finds the worktree by branch name (``orchestrator/run-{run_id}``),
        falling back to the legacy ``run-{run_id}`` directory path.

        Args:
            run_id: Unique identifier for the run
            force: Force removal even with uncommitted changes

        Raises:
            WorktreeNotFoundError: If worktree doesn't exist
            GitCommandError: If git command fails
        """
        branch_name = f"orchestrator/run-{run_id}"

        # Search by branch name first (works with both old and new naming)
        for wt in self.list():
            if wt.branch == branch_name:
                self.delete_path(wt.path, force=force)
                return

        # Fallback: legacy path format
        legacy_path = self._worktree_dir / f"run-{run_id}"
        if legacy_path.exists():
            self.delete_path(legacy_path, force=force)
            return

        raise WorktreeNotFoundError(run_id, str(legacy_path))

    def list(self) -> list[WorktreeInfo]:
        """
        List all orchestrator worktrees.

        Returns:
            List of WorktreeInfo for all orchestrator-managed worktrees

        Raises:
            GitCommandError: If git command fails
        """
        cmd = ["git", "worktree", "list", "--porcelain"]
        try:
            result = subprocess.run(
                git_command(self._repo, "worktree", "list", "--porcelain"),
                close_fds=False,
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            raise GitCommandError(" ".join(cmd), e.returncode, e.stderr) from e

        worktrees: list[WorktreeInfo] = []
        current: dict[str, str | Path] = {}

        for line in result.stdout.split("\n"):
            if line.startswith("worktree "):
                current["path"] = Path(line.split(" ", 1)[1]).resolve()
            elif line.startswith("branch "):
                current["branch"] = line.split(" ", 1)[1]
            elif line.startswith("HEAD "):
                current["commit"] = line.split(" ", 1)[1]
            elif line == "" and current:
                # Filter to orchestrator worktrees
                branch = current.get("branch", "")
                if isinstance(branch, str) and branch.startswith("refs/heads/orchestrator/"):
                    # Remove refs/heads/ prefix for cleaner branch name
                    path_val = current["path"]
                    commit_val = current["commit"]
                    if isinstance(path_val, Path) and isinstance(commit_val, str):
                        clean_branch = branch.replace("refs/heads/", "")
                        worktrees.append(
                            WorktreeInfo(path=path_val, branch=clean_branch, commit=commit_val)
                        )
                current = {}

        return worktrees

    def cleanup_stale(self, active_run_ids: set[str]) -> int:
        """
        Remove worktrees for runs that no longer exist.

        Args:
            active_run_ids: Set of currently active run IDs

        Returns:
            Number of worktrees removed

        Raises:
            GitCommandError: If git command fails
        """
        removed = 0
        for wt in self.list():
            # Extract run ID from branch name (orchestrator/run-{run_id})
            if wt.branch.startswith("orchestrator/run-"):
                run_id = wt.branch.replace("orchestrator/run-", "")
                if run_id not in active_run_ids:
                    try:
                        self.delete_path(wt.path, force=True)
                        removed += 1
                    except WorktreeNotFoundError:
                        pass

        return removed

    def cleanup_expired(
        self,
        all_run_ids: set[str],
        run_completed_at: dict[str, datetime],
        retention: timedelta,
        now: datetime | None = None,
    ) -> int:
        """Remove worktrees for runs that no longer exist or have expired.

        A worktree is removed if:
        - Its run ID is not found in all_run_ids (orphaned), or
        - Its run has a completed_at timestamp older than the retention period.

        Args:
            all_run_ids: Set of all known run IDs in the database.
            run_completed_at: Mapping of run_id → completed_at for terminal runs.
            retention: How long to keep worktrees after run completion.
            now: Current time (injectable for testing). Defaults to UTC now.

        Returns:
            Number of worktrees removed.
        """
        if now is None:
            from datetime import timezone

            now = datetime.now(timezone.utc)

        # Guard against accidentally deleting all worktrees when run set is empty
        # (e.g., empty/in-memory DB during test or misconfigured restart)
        worktrees = self.list()
        orchestrator_worktrees = [
            wt for wt in worktrees if wt.branch.startswith("orchestrator/run-")
        ]
        if not all_run_ids and orchestrator_worktrees:
            logger.warning(
                "cleanup_expired called with empty run set but %d worktree(s) exist; "
                "refusing to remove (possible misconfiguration)",
                len(orchestrator_worktrees),
            )
            return 0

        cutoff = now - retention
        removed = 0

        for wt in worktrees:
            if not wt.branch.startswith("orchestrator/run-"):
                continue

            run_id = wt.branch.replace("orchestrator/run-", "")

            # Orphaned: run doesn't exist in DB at all
            if run_id not in all_run_ids:
                logger.info(f"Removing orphaned worktree for unknown run {run_id}")
                try:
                    self.delete_path(wt.path, force=True)
                    removed += 1
                except WorktreeNotFoundError:
                    pass
                continue

            # Expired: run is terminal and older than retention period
            completed = run_completed_at.get(run_id)
            if completed is not None and completed < cutoff:
                logger.info(
                    f"Removing expired worktree for run {run_id} "
                    f"(completed {completed.isoformat()})"
                )
                try:
                    self.delete_path(wt.path, force=True)
                    removed += 1
                except WorktreeNotFoundError:
                    pass

        return removed
