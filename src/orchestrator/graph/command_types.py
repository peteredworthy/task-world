"""Shared types used by graph command application and event emission."""

from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol, TypeAlias

from orchestrator.graph.models import EventEnvelope


class Clock(Protocol):
    """Source of timestamps for deterministic command application."""

    def now(self) -> datetime: ...


class IdGenerator(Protocol):
    """Source of deterministic identifiers for command-created events."""

    def next_id(self, prefix: str = "") -> str: ...


EventFactory: TypeAlias = Callable[[str, dict[str, Any]], EventEnvelope]


__all__ = ["Clock", "EventFactory", "IdGenerator"]
