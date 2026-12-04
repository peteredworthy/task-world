"""Pause classification shared by lifecycle emission and public readback."""

from typing import Literal

PauseKind = Literal["operator", "awaiting_input", "system_shutdown", "system_fault", "blocked"]


def pause_kind_for_reason(reason: str | None) -> PauseKind:
    if reason in {"manual_pause", "operator", "user_requested"}:
        return "operator"
    # Task-unit exhaustion and builder checkpoints wait for intervention.
    if reason in {
        "awaiting_user_input",
        "awaiting_clarification",
        "task_revision_exhausted",
        "task_builder_paused",
    }:
        return "awaiting_input"
    if reason == "server_shutdown":
        return "system_shutdown"
    if reason in {"graph_blocked", "graph_runner_unsupported", "graph_writer_not_quiescent"}:
        return "blocked"
    return "system_fault"
