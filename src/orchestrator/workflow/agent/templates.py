"""Template interpolation for fan-out tasks and script execution."""

from __future__ import annotations

import re
from pathlib import Path

from orchestrator.workflow.paths import UnsafeWorktreePathError, resolve_worktree_path

# Matches a plain, non-nested ``{{...}}`` marker.
_INNER_RE = re.compile(r"\{\{([^{}]+)\}\}")


def _resolve_authored_plain_markers(template: str, variables: dict[str, str]) -> str:
    """Resolve only plain markers present in *template* at call time."""

    def replacement(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key.startswith("file:"):
            return match.group(0)
        return variables[key] if key in variables else match.group(0)

    return _INNER_RE.sub(replacement, template)


def _file_marker_end(template: str, start: int) -> int | None:
    """Return the closing-brace index for an authored, possibly nested marker."""
    depth = 0
    cursor = start
    while cursor < len(template) - 1:
        pair = template[cursor : cursor + 2]
        if pair == "{{":
            depth += 1
            cursor += 2
            continue
        if pair == "}}":
            depth -= 1
            if depth == 0:
                return cursor
            cursor += 2
            continue
        cursor += 1
    return None


def _read_authored_file(rel_path: str, worktree_path: str | None) -> str:
    if worktree_path is None:
        return f"[File not found: {rel_path}]"
    try:
        full = resolve_worktree_path(worktree_path, rel_path)
        return full.read_text()
    except (UnsafeWorktreePathError, FileNotFoundError, IsADirectoryError, OSError):
        return f"[File not found: {rel_path}]"


def resolve_template(
    template: str,
    variables: dict[str, str] | None = None,
    worktree_path: str | None = None,
) -> str:
    """Resolve ``{{variable}}`` placeholders in a template string.

    Supported patterns:

    * ``{{name}}`` -- lookup in *variables* dict
    * ``{{file:path}}`` -- read file contents (relative to *worktree_path*)
    * ``{{item_content}}``, ``{{item_stem}}``, ``{{output_path}}`` -- aliases
      looked up in *variables*

    File references are discovered from the authored template before any values
    are substituted. This preserves nested paths such as
    ``{{file:docs/{{feature}}/plan.md}}`` without allowing variable values or
    loaded file contents containing ``{{file:...}}`` to trigger another read.
    """

    vars_ = variables or {}
    parts: list[str] = []
    cursor = 0

    while True:
        marker_start = template.find("{{file:", cursor)
        if marker_start < 0:
            parts.append(_resolve_authored_plain_markers(template[cursor:], vars_))
            break

        marker_end = _file_marker_end(template, marker_start)
        if marker_end is None:
            parts.append(_resolve_authored_plain_markers(template[cursor:], vars_))
            break

        parts.append(_resolve_authored_plain_markers(template[cursor:marker_start], vars_))
        path_template = template[marker_start + len("{{file:") : marker_end]
        rel_path = _resolve_authored_plain_markers(path_template, vars_).strip()
        parts.append(_read_authored_file(rel_path, worktree_path))
        cursor = marker_end + 2

    return "".join(parts)


def derive_output_path(
    output_pattern: str,
    input_path: str,
    variables: dict[str, str] | None = None,
) -> str:
    """Derive output file path from *output_pattern* and *input_path*.

    Replaces ``{{item_stem}}`` with the input filename without its extension,
    then resolves any remaining ``{{variable}}`` placeholders from *variables*.
    """

    runtime_variables = dict(variables or {})
    runtime_variables["item_stem"] = Path(input_path).stem
    return resolve_template(output_pattern, runtime_variables)
