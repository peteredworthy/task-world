"""Tests for task-level pessimistic locking."""

from datetime import timedelta

import pytest

from orchestrator.workflow.locks import (
    InMemoryLockManager,
    LockTimeoutError,
)
from tests.conftest import FakeClock

# ---------- InMemoryLockManager unit tests ----------


class TestInMemoryLockManager:
    """Tests for the InMemoryLockManager in isolation."""

    def test_acquire_succeeds_on_unlocked_task(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        assert manager.acquire("task-1", "agent-a", clock.now()) is True

    def test_acquire_fails_when_locked_by_different_agent(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())
        assert manager.acquire("task-1", "agent-b", clock.now()) is False

    def test_acquire_succeeds_when_lock_has_expired(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())

        # Advance past timeout
        clock.advance(timedelta(minutes=6))
        assert manager.acquire("task-1", "agent-b", clock.now()) is True

    def test_acquire_succeeds_when_same_agent_reacquires(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())

        # Same agent can re-acquire (refresh the lock)
        clock.advance(timedelta(minutes=2))
        assert manager.acquire("task-1", "agent-a", clock.now()) is True

    def test_release_clears_lock(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())

        assert manager.release("task-1", "agent-a") is True
        # After release, another agent can acquire
        assert manager.acquire("task-1", "agent-b", clock.now()) is True

    def test_release_returns_false_if_not_locked(self) -> None:
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        assert manager.release("task-1", "agent-a") is False

    def test_release_returns_false_if_locked_by_different_agent(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())

        assert manager.release("task-1", "agent-b") is False
        # Original lock is still held
        assert manager.is_locked("task-1", clock.now()) is True

    def test_is_locked_returns_true_for_active_lock(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())

        assert manager.is_locked("task-1", clock.now()) is True

    def test_is_locked_returns_false_for_unlocked_task(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        assert manager.is_locked("task-1", clock.now()) is False

    def test_is_locked_returns_false_for_expired_lock(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())

        clock.advance(timedelta(minutes=6))
        assert manager.is_locked("task-1", clock.now()) is False

    def test_is_locked_returns_true_within_timeout(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(minutes=5))
        manager.acquire("task-1", "agent-a", clock.now())

        clock.advance(timedelta(minutes=4))
        assert manager.is_locked("task-1", clock.now()) is True

    def test_custom_timeout(self) -> None:
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(seconds=30))
        manager.acquire("task-1", "agent-a", clock.now())

        # Still locked at 29 seconds
        clock.advance(timedelta(seconds=29))
        assert manager.is_locked("task-1", clock.now()) is True

        # Expired at 31 seconds
        clock.advance(timedelta(seconds=2))
        assert manager.is_locked("task-1", clock.now()) is False

    def test_lock_timeout_very_short(self) -> None:
        """Test that locks expire with very short timeout."""
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(seconds=0.1))
        manager.acquire("task-1", "agent-a", clock.now())

        # Lock is active immediately
        assert manager.is_locked("task-1", clock.now()) is True

        # After 0.1 seconds, lock expires
        clock.advance(timedelta(seconds=0.1))
        assert manager.is_locked("task-1", clock.now()) is False

        # Another agent can now acquire it
        assert manager.acquire("task-1", "agent-b", clock.now()) is True

    def test_lock_expires_between_acquire_and_check(self) -> None:
        """Test lock expiration detection between operations."""
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(seconds=1))

        # Agent A acquires lock
        manager.acquire("task-1", "agent-a", clock.now())
        assert manager.is_locked("task-1", clock.now()) is True

        # Time passes beyond timeout
        clock.advance(timedelta(seconds=2))

        # Lock should no longer be active
        assert manager.is_locked("task-1", clock.now()) is False

        # Agent B can now acquire the expired lock
        assert manager.acquire("task-1", "agent-b", clock.now()) is True

    def test_multiple_locks_with_different_expiration_times(self) -> None:
        """Test that different locks can expire independently."""
        clock = FakeClock()
        manager = InMemoryLockManager(timeout=timedelta(seconds=5))

        # Acquire first lock
        manager.acquire("task-1", "agent-a", clock.now())

        # Advance 2 seconds and acquire second lock
        clock.advance(timedelta(seconds=2))
        manager.acquire("task-2", "agent-b", clock.now())

        # Advance 4 more seconds (task-1 at 6s total, task-2 at 4s)
        clock.advance(timedelta(seconds=4))

        # task-1 should be expired (6s > 5s timeout)
        assert manager.is_locked("task-1", clock.now()) is False

        # task-2 should still be locked (4s < 5s timeout)
        assert manager.is_locked("task-2", clock.now()) is True

        # Advance 2 more seconds (task-2 now at 6s)
        clock.advance(timedelta(seconds=2))

        # Now task-2 should also be expired
        assert manager.is_locked("task-2", clock.now()) is False


# ---------- LockTimeoutError tests ----------


class TestLockTimeoutError:
    """Tests for the LockTimeoutError exception."""

    def test_lock_timeout_error_construction(self) -> None:
        """Test that LockTimeoutError can be constructed with task_id."""
        error = LockTimeoutError("task-123")
        assert error.task_id == "task-123"
        assert str(error) == "Lock on task task-123 has expired"

    def test_lock_timeout_error_can_be_raised_and_caught(self) -> None:
        """Test that LockTimeoutError can be raised and caught."""
        with pytest.raises(LockTimeoutError) as exc_info:
            raise LockTimeoutError("task-456")

        assert exc_info.value.task_id == "task-456"
        assert "task-456" in str(exc_info.value)

    def test_lock_timeout_error_attributes(self) -> None:
        """Test that LockTimeoutError has correct attributes."""
        error = LockTimeoutError("task-abc")
        assert hasattr(error, "task_id")
        assert error.task_id == "task-abc"
        assert isinstance(error, Exception)
