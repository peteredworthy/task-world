"""Check what a prepared snapshot holds, not only what ``git status`` reports.

Status compares the checkout with HEAD and the index, and an agent can change both.
A commit takes a change out of its report. So do an index mark (``skip-worktree`` or
``assume-unchanged``), a file monitor hook and loosened time checks. With a clean
filter, Git stores something else than the file that status leads to.

The snapshot takes all of that. So its tree is compared with the tree that was
accepted before the agent started, and the content that differs is checked as Git
stored it. HEAD does not serve as the reference: a commit that was refused stays in
it, and ``git checkout`` would bring its files back without a trace in status.
"""

from __future__ import annotations

from pathlib import Path

from orchestrator.git import (
    GitObjects,
    PreparedSnapshot,
    TreeChange,
    TreeEntry,
    staged_object_id,
)
from orchestrator.git.worktree import WORKTREE_METADATA_PATHS
from orchestrator.graph import (
    FileStateClassification,
    FileStatePath,
    FileStatePathKind,
    FileStatePolicy,
    GraphProjection,
    PathClassification,
    RunnerBoundaryEntry,
    WorktreeStatus,
    classify_file_state,
    default_file_state_policy,
    execution_attempts_view,
    secret_name_matches,
)
from orchestrator.graph_runtime.errors import CompromisedFileStateError
from orchestrator.graph_runtime.file_state import (
    AcceptedTrees,
    HiddenChanges,
    StoredFile,
    declared_external_artifact,
    path_with_metadata,
    stored_path_with_metadata,
)


def accepted_trees(projection: GraphProjection, execution_id: str) -> AcceptedTrees:
    """Read from the run's history which trees it has accepted as a baseline."""
    attempts = execution_attempts_view(projection)
    trees = {
        attempt_id: attempt.baseline_tree_sha
        for attempt_id, attempt in attempts.items()
        if attempt.baseline_tree_sha is not None
    }
    own = trees.pop(execution_id, None)
    return AcceptedTrees(
        baseline=own,
        earlier=tuple(dict.fromkeys(trees.values())),
        listed=attempts[execution_id].baseline_entries if own is not None else (),
    )


def refuse_rejected_status(
    worktree: Path,
    objects: GitObjects,
    status: WorktreeStatus,
    policy: FileStatePolicy,
    accepted: AcceptedTrees,
) -> FileStateClassification:
    """Classify a status, and raise if it has a rejected path that the run did not accept.

    After a refused commit, status lists accepted files as changes: the files are back,
    and HEAD still has the commit.
    """
    classification = classify_file_state(status, policy)
    for path in classification.rejected_paths:
        object_id = staged_object_id(worktree, path.path) if accepted.trees else None
        is_link = (worktree / path.path).is_symlink()
        if object_id is None or not _was_accepted(
            objects, accepted, path.path, object_id, is_link=is_link
        ):
            raise CompromisedFileStateError(
                "boundary file-state contains rejected paths", classification=classification
            )
    return classification


def refuse_rejected_content(
    worktree: Path,
    objects: GitObjects,
    snapshot: PreparedSnapshot,
    status: WorktreeStatus,
    policy: FileStatePolicy,
    accepted: AcceptedTrees,
) -> None:
    """Raise if the snapshot adds content that the run did not accept and the policy rejects."""
    reported_kinds: dict[str, FileStatePathKind] = {
        item.path: item.kind for item in _reported(status)
    }
    changed: dict[str, TreeEntry] = {}
    paths: list[FileStatePath] = []
    reference = accepted.baseline or objects.head_tree()
    for path, change in objects.changes(reference, snapshot.tree_sha).items():
        if change.new is None or not change.new.is_content:
            continue
        # What status would have said about the same change without a commit.
        kind: FileStatePathKind = "untracked" if change.old is None else "tracked"
        kind = reported_kinds.get(path, kind)
        paths.append(FileStatePath(path=path, kind=kind, status="M" if change.old else "A"))
        changed[path] = change.new
    # For any other file the path alone decides, so its content is not read.
    read = {
        path: entry
        for path, entry in changed.items()
        if entry.is_link
        or secret_name_matches(path, policy)
        or declared_external_artifact(path, policy)
    }
    contents = dict(objects.blobs(sorted({entry.object_id for entry in read.values()})))
    checked = tuple(
        stored_path_with_metadata(
            worktree,
            path.path,
            policy,
            status=path.status or "",
            stored=StoredFile(entry.is_link, contents[entry.object_id]),
            kind=path.kind,
        )
        if (entry := read.get(path.path)) is not None
        else path
        for path in paths
    )
    rejected = tuple(
        path
        for path in classify_file_state(WorktreeStatus(tracked_modified=checked), policy).paths
        if path.rejected
        and not _was_accepted(
            objects,
            accepted,
            path.path,
            changed[path.path].object_id,
            is_link=changed[path.path].is_link,
        )
    )
    if rejected:
        raise CompromisedFileStateError(
            "boundary file-state contains rejected paths",
            classification=FileStateClassification(
                verdict="rejected", paths=rejected, rejected_paths=rejected
            ),
        )


def hidden_changes(
    worktree: Path,
    objects: GitObjects,
    snapshot: PreparedSnapshot,
    status: WorktreeStatus,
    policy: FileStatePolicy,
    accepted: AcceptedTrees,
) -> HiddenChanges:
    """Find what status would also have reported if the agent had only edited files.

    A commit takes files out of the status, and not only those that the agent changed:
    the run commits at its end, so the files of earlier executions are in it as well.
    Those are listed as the baseline listed them, and a commit then changes nothing.
    """
    tree = snapshot.tree_sha
    since_head = objects.changes(objects.head_tree(), tree)
    since_baseline = (
        since_head if accepted.baseline is None else objects.changes(accepted.baseline, tree)
    )
    listed = {entry.path: entry for entry in accepted.listed}
    reported = {item.path for item in _reported(status)}
    # Status reports a tool cache by its folder, and a nested repository by its files.
    # It does not mention the files in a folder that replaced a tracked file.
    folders = {folder for path in reported for folder in _folders(path)}
    covering = {item.path for item in (*status.untracked, *status.ignored)}
    paths: list[FileStatePath] = []
    for path in sorted({*since_head, *since_baseline, *listed} - reported - folders):
        if not covering.isdisjoint(_folders(path)):
            continue
        before = listed.get(path)
        if path not in since_baseline and before is not None:
            if before.kind != "tracked" and objects.entry(tree, path) is None:
                # Never in Git and gone, like a deleted link that Git ignored.
                continue
            kind, code = before.kind, before.status if before.kind == "tracked" else None
        else:
            change = since_baseline.get(path) or since_head[path]
            if change.new is None and before is None and path in WORKTREE_METADATA_PATHS:
                # Only a baseline holds these files. No agent put them there.
                continue
            kind, code = _status_of_change(path, change, before, policy)
        paths.append(path_with_metadata(worktree, path, kind, policy, status=code))

    def is_unchanged(path: str) -> bool:
        entry = objects.entry(tree, path)
        if entry is None:
            # Absent as in the baseline: deleted before, or in no snapshot, like a cache.
            return path in listed and listed[path].kind == "tracked"
        return not entry.is_tree

    return HiddenChanges(
        paths=tuple(paths),
        classified=tuple(_classify_accepted(path, policy) for path in paths),
        changed=frozenset(since_baseline),
        unchanged=frozenset(
            filter(is_unchanged, {*reported, *listed} - since_baseline.keys())
            if accepted.baseline is not None
            else ()
        ),
    )


def _status_of_change(
    path: str, change: TreeChange, before: RunnerBoundaryEntry | None, policy: FileStatePolicy
) -> tuple[FileStatePathKind, str | None]:
    """Return the kind and code that an uncommitted change would have in the status."""
    kind: FileStatePathKind = "untracked" if change.old is None else "tracked"
    if before is not None:
        kind = before.kind
    if change.new is None:
        return kind, ".D" if kind == "tracked" else "deleted"
    if kind == "tracked":
        return kind, ".M"
    (found,) = classify_file_state(
        WorktreeStatus(untracked=(FileStatePath(path=path, kind=kind),)), policy
    ).paths
    # A snapshot leaves caches out, unless they were added to Git.
    return ("tracked", ".A") if found.classification == "tool_cache" else (kind, None)


def _classify_accepted(path: FileStatePath, policy: FileStatePolicy) -> PathClassification:
    """Classify a path whose content has passed the checks."""
    (found,) = classify_file_state(WorktreeStatus(tracked_modified=(path,)), policy).paths
    if found.rejected:
        # An earlier baseline held this content, so the rule does not apply to it.
        bare = FileStatePath(path=path.path, kind=path.kind, status=path.status)
        (found,) = classify_file_state(
            WorktreeStatus(tracked_modified=(bare,)), default_file_state_policy()
        ).paths
    return found


def _reported(status: WorktreeStatus) -> tuple[FileStatePath, ...]:
    return (*status.tracked_modified, *status.untracked, *status.ignored)


def _folders(path: str) -> list[str]:
    names = path.split("/")
    return ["/".join(names[:end]) for end in range(1, len(names))]


def _was_accepted(
    objects: GitObjects, accepted: AcceptedTrees, path: str, object_id: str, *, is_link: bool
) -> bool:
    for tree in accepted.trees:
        # An earlier baseline's objects may have been cleaned up.
        known = objects.entry(tree, path) if objects.has(tree) else None
        if known is not None and (known.object_id, known.is_link) == (object_id, is_link):
            return True
    return False
