"""Check the commits that merging a run would add to its source branch.

A snapshot is checked for secrets, but an agent can commit one before that. The commit
stays in the run branch, also after the snapshot was refused or the file was removed.
A squash leaves the run's commits behind. A merge brings all of them, and the next push
publishes them, so every commit is checked and not only the final files.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from orchestrator.git import GitObjects, TreeEntry, open_git_objects
from orchestrator.graph import (
    FileStatePath,
    FileStatePathKind,
    FileStatePolicy,
    WorktreeStatus,
    classify_file_state,
    secret_name_matches,
)
from orchestrator.graph_runtime.errors import CommittedSecret, CommittedSecretError
from orchestrator.graph_runtime.file_state import shannon_entropy


def refuse_committed_secrets(repo: Path, run: str, source: str, policy: FileStatePolicy) -> None:
    """Raise if merging ``run`` into ``source`` would add a secret to its history."""
    secrets = find_committed_secrets(repo, run, source, policy)
    if secrets:
        raise CommittedSecretError(run, source, secrets)


def find_committed_secrets(
    repo: Path, run: str, source: str, policy: FileStatePolicy
) -> tuple[CommittedSecret, ...]:
    """Return each secret with the commit that added it, oldest commit first.

    Content is left out if the source branch has it at the same path, now or where the
    run branched off: its history holds that already.
    """
    secrets: list[CommittedSecret] = []
    with open_git_objects(repo) as objects:
        commits = objects.added_commits(run, source)
        added = {commit.commit_id for commit in commits}
        outside = dict.fromkeys(
            parent for commit in commits for parent in commit.parents if parent not in added
        )
        known = [objects.commit_tree(commit) for commit in (source, *outside)]
        result = objects.commit_tree(run)
        for commit in commits:
            parents = [objects.commit_tree(parent) for parent in commit.parents]
            tree = objects.commit_tree(commit.commit_id)
            changes = objects.changes(parents[0] if parents else None, tree)
            new = {
                path: change.new
                for path, change in changes.items()
                if change.new is not None
                and change.new.is_content
                # A merge takes files over from its other parents.
                and not _holds(objects, (*parents[1:], *known), path, change.new)
            }
            secrets.extend(
                CommittedSecret(
                    path=path,
                    commit=commit.commit_id,
                    in_result=_holds(objects, (result,), path, new[path]),
                )
                for path in _secret_paths(objects, new, known, policy)
            )
    return tuple(secrets)


def _secret_paths(
    objects: GitObjects,
    entries: dict[str, TreeEntry],
    known: Sequence[str | None],
    policy: FileStatePolicy,
) -> list[str]:
    # Only these are read: for any other file the path alone decides.
    read = {
        path: entry.object_id
        for path, entry in entries.items()
        if not entry.is_link and secret_name_matches(path, policy)
    }
    contents = dict(objects.blobs(sorted(set(read.values()))))
    paths: list[FileStatePath] = []
    for path in entries:
        # As a snapshot would have called it: new files are untracked.
        in_source = any(tree is not None and objects.entry(tree, path) for tree in known)
        kind: FileStatePathKind = "tracked" if in_source else "untracked"
        content = contents[read[path]] if path in read else None
        paths.append(
            FileStatePath(
                path=path,
                kind=kind,
                size_bytes=None if content is None else len(content),
                entropy=None if content is None else shannon_entropy(content),
            )
        )
    classification = classify_file_state(WorktreeStatus(tracked_modified=tuple(paths)), policy)
    return [item.path for item in classification.rejected_paths if item.reason == "secret"]


def _holds(objects: GitObjects, trees: Sequence[str | None], path: str, entry: TreeEntry) -> bool:
    for tree in trees:
        held = None if tree is None else objects.entry(tree, path)
        if held is not None and held.object_id == entry.object_id:
            return True
    return False
