"""Filesystem observations supplied explicitly to pure step decisions."""

import asyncio
from pathlib import Path


async def observe_step_artifact_conditions(worktree_path: str | None) -> dict[str, bool]:
    """Observe named conditions between runner phases, without lifecycle decisions."""
    if worktree_path is None:
        return {}
    paths = {
        "has_unresolved_conflicts": Path(worktree_path) / "CONFLICTS.md",
        "has_open_questions": Path(worktree_path) / "design-questions.md",
    }
    conditions: dict[str, bool] = {}
    for name, path in paths.items():
        try:
            conditions[name] = "[ ]" in await asyncio.to_thread(path.read_text)
        except FileNotFoundError:
            conditions[name] = False
    return conditions
