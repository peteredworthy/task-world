"""Lossless, run-independent identities for declared routine task owners."""

import json
import re
from typing import Literal
from uuid import NAMESPACE_URL, uuid5


def task_region_id(step_id: str, task_id: str) -> str:
    """Return an opaque key for a declared owner within its containing run.

    JSON preserves the two components without delimiter ambiguity. The fixed
    namespace and declared keys keep identity stable across labels, parses, and
    runs; the containing run supplies routine scope. Never parse the result.
    """
    owner = json.dumps([step_id, task_id], ensure_ascii=True, separators=(",", ":"))
    return str(uuid5(NAMESPACE_URL, "orchestrator:task-owner:" + owner))


def step_graph_node_id(kind: Literal["planner", "gate"], step_id: str) -> str:
    """Name a step's existing graph node; routine admission rejects collisions."""
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "-", step_id.strip()).strip("-._").lower()
    return f"{kind}-{stem or 'item'}"
