from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy.exc import OperationalError

from orchestrator.graph_runtime.errors import StaleProjectionError
from orchestrator.graph_runtime.retry_policy import (
    GraphWriteRetryDisposition,
    graph_write_retry_disposition,
)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (StaleProjectionError("position moved"), GraphWriteRetryDisposition.REFRESH_POSITION),
        (
            OperationalError("INSERT", {}, sqlite3.OperationalError("database is locked")),
            GraphWriteRetryDisposition.RETRY_SQLITE_CONFLICT,
        ),
        (
            OperationalError("INSERT", {}, sqlite3.OperationalError("no such table")),
            GraphWriteRetryDisposition.PROPAGATE,
        ),
    ],
)
def test_graph_write_retry_policy_distinguishes_stale_lock_and_setup_failure(
    error: Exception,
    expected: GraphWriteRetryDisposition,
) -> None:
    assert graph_write_retry_disposition(error, retries_used=0, retry_limit=2) is expected


@pytest.mark.parametrize(
    "error",
    [
        StaleProjectionError("position moved"),
        OperationalError("INSERT", {}, sqlite3.OperationalError("database is busy")),
    ],
)
def test_graph_write_retry_policy_preserves_error_kind_when_budget_is_exhausted(
    error: Exception,
) -> None:
    assert (
        graph_write_retry_disposition(error, retries_used=2, retry_limit=2)
        is GraphWriteRetryDisposition.PROPAGATE
    )
