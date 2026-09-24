"""Shared retry disposition for optimistic graph writes."""

from enum import StrEnum

from orchestrator.db import is_retriable_sqlite_write_conflict
from orchestrator.graph_runtime.errors import StaleProjectionError


class GraphWriteRetryDisposition(StrEnum):
    """Action that a graph write loop may take after a failed attempt."""

    REFRESH_POSITION = "refresh_position"
    RETRY_SQLITE_CONFLICT = "retry_sqlite_conflict"
    PROPAGATE = "propagate"


def graph_write_retry_disposition(
    error: Exception,
    *,
    retries_used: int,
    retry_limit: int,
) -> GraphWriteRetryDisposition:
    """Classify a write failure while retaining each caller's retry budget.

    A stale projection asks the caller to reread its observed graph position.
    A SQLite write conflict can be retried with the caller's current command
    payload. Other errors, and either conflict after the budget is exhausted,
    must propagate unchanged.
    """
    if isinstance(error, StaleProjectionError):
        retry_disposition = GraphWriteRetryDisposition.REFRESH_POSITION
    elif is_retriable_sqlite_write_conflict(error):
        retry_disposition = GraphWriteRetryDisposition.RETRY_SQLITE_CONFLICT
    else:
        return GraphWriteRetryDisposition.PROPAGATE

    if retries_used >= retry_limit:
        return GraphWriteRetryDisposition.PROPAGATE
    return retry_disposition
