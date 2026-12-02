"""Render a task's `{{context.<name>}}` placeholders from its `context_from` files.

A routine task lists `context_from` sources (`artifact` path, `as` name) and
refers to them in its `task_context` as `{{context.<name>}}`. The compiler
turns each source into a context-source node that points at a worktree path.
The legacy prompt endpoint read those files and substituted the placeholders;
the graph runtime never did, so workers and verifiers saw the literal
placeholder (defect 4 of run f6a543f9).

Dispatch reads each referenced source here, from the run's worktree. Graph
executions share that worktree and run one at a time, so it holds the files
the node itself starts from. Sources the text never refers to are not read,
which keeps routines that list `context_from` without placeholders unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import re
from typing import Any

from orchestrator.graph import (
    GraphProjection,
    node_task_regions_view,
    task_context_sources_view,
    task_unit_escalation_brief_view,
)
from orchestrator.graph_runtime.errors import InvalidExecutionContractError

# All rendered sources together. The legacy builder allowed about 8,000 tokens;
# this is half that, so a verifier's objective and packet still fit one prompt.
MAX_TASK_CONTEXT_CHARS = 16_000
_CHARS_PER_TOKEN = 4
_HEADING = re.compile(r"^(#+)\s+(.+)$")


def context_placeholder_keys(name: str) -> tuple[str, str]:
    """The two placeholder spellings a source answers to.

    Routines spell sources both ways: `as: intent` with `{{context.intent}}`,
    and `as: context.intent` with the same placeholder. The legacy renderer
    substituted `{{<as>}}` and `{{context.<as>}}`, so both keep working.
    """
    return (name, f"context.{name}")


def task_context_values_for_node(
    projection: GraphProjection,
    node_id: str,
    node_role: str,
    node_payload: Mapping[str, Any],
    worktree_path: str | Path,
) -> dict[str, str]:
    """Read the `context_from` files a node's task text refers to.

    A worker renders its `task_context` and a verifier its objective, which is
    the same text. An escalation planner has no task region of its own; it
    renders the task specification in its brief, from the unit's region.
    """
    texts = [
        text
        for text in (node_payload.get("task_context"), node_payload.get("objective"))
        if isinstance(text, str)
    ]
    region = node_task_regions_view(projection).get(node_id)
    if node_role == "escalation_planner":
        brief = task_unit_escalation_brief_view(projection, node_id)
        if brief is not None:
            region = str(brief["unit_id"])
            if isinstance(brief.get("task_context"), str):
                texts.append(brief["task_context"])
    if region is None or not any("{{" in text for text in texts):
        return {}
    return load_task_context_values(
        worktree_path, task_context_sources_view(projection, region), texts
    )


def load_task_context_values(
    worktree_path: str | Path,
    sources: Sequence[Mapping[str, Any]],
    texts: Sequence[str],
) -> dict[str, str]:
    """Read the sources `texts` refer to and map each placeholder key to its text.

    A referenced required source that is missing raises
    `InvalidExecutionContractError`, so the node fails at dispatch with the
    path named instead of running on a prompt with the context left out. A
    missing optional source renders as a short note.
    """
    values: dict[str, str] = {}
    remaining = MAX_TASK_CONTEXT_CHARS
    for source in sources:
        name = source.get("as")
        artifact = source.get("artifact")
        if not isinstance(name, str) or not name or not isinstance(artifact, str):
            continue
        keys = context_placeholder_keys(name)
        if not any("{{" + key + "}}" in text for key in keys for text in texts):
            continue
        content = _read_worktree_text(Path(worktree_path), artifact)
        if content is None:
            if source.get("required", True) is not False:
                raise InvalidExecutionContractError(
                    f"required context source {name!r} was not found in the worktree: {artifact}"
                )
            value = f"[context {name!r} unavailable: {artifact} was not found]"
        else:
            section = source.get("section")
            if isinstance(section, str) and section:
                content = extract_markdown_section(content, section)
                if not content:
                    content = f"[section {section!r} not found in {artifact}]"
            limit = remaining
            max_tokens = source.get("max_tokens")
            if isinstance(max_tokens, int) and max_tokens > 0:
                limit = min(limit, max_tokens * _CHARS_PER_TOKEN)
            value = _truncated(content, limit, artifact)
            remaining = max(0, remaining - min(len(content), limit))
        for key in keys:
            values[key] = value
    return values


def extract_markdown_section(content: str, section: str) -> str:
    """The body under the first heading named `section`, up to the next heading
    of the same or a higher level. Empty when no heading matches."""
    wanted = section.strip().lower()
    level = 0
    lines: list[str] = []
    for line in content.split("\n"):
        heading = _HEADING.match(line)
        if heading is not None:
            depth = len(heading.group(1))
            if not level:
                if heading.group(2).strip().lower() == wanted:
                    level = depth
                continue
            if depth <= level:
                break
        if level:
            lines.append(line)
    return "\n".join(lines).strip()


def _truncated(content: str, limit: int, artifact: str) -> str:
    if len(content) <= limit:
        return content
    return f"{content[: max(0, limit)]}\n[...truncated; the full text is in {artifact}]"


def _read_worktree_text(worktree: Path, artifact: str) -> str | None:
    """Read a worktree-relative file, or None when it is absent or outside the worktree."""
    root = worktree.resolve()
    candidate = (root / artifact).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate.read_text(encoding="utf-8", errors="replace")
