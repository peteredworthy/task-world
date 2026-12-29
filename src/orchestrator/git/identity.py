"""The author and committer of commits that the orchestrator makes itself."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from orchestrator.git.process import git_command

# Agent processes get the same one from ``runners/environment.py``.
DEFAULT_GIT_IDENTITY_NAME = "Orchestrator Agent"
DEFAULT_GIT_IDENTITY_EMAIL = "orchestrator@local"


def missing_git_identity(
    cwd: str | Path, env: Mapping[str, str], *, executable: str | None = None
) -> dict[str, str]:
    """Return variables that give the default identity to each role that has none.

    Git refuses to commit on a machine where nobody has told it who they are, such
    as a new server. Git itself decides here whether it knows an author and a
    committer, so an identity from the environment, from any configuration file or
    from the user account always wins. The result is then empty.
    """
    missing: dict[str, str] = {}
    for role in ("AUTHOR", "COMMITTER"):
        known = subprocess.run(
            git_command(cwd, "var", f"GIT_{role}_IDENT", executable=executable),
            close_fds=False,
            capture_output=True,
            timeout=30,
            env=dict(env),
            check=False,
        )
        if known.returncode != 0:
            missing[f"GIT_{role}_NAME"] = DEFAULT_GIT_IDENTITY_NAME
            missing[f"GIT_{role}_EMAIL"] = DEFAULT_GIT_IDENTITY_EMAIL
    return missing


def git_commit_environment(cwd: str | Path, *, executable: str | None = None) -> dict[str, str]:
    """Return this process's environment, with an identity that Git can commit with."""
    env = dict(os.environ)
    return {**env, **missing_git_identity(cwd, env, executable=executable)}
