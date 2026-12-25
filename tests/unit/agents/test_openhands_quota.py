"""Unit tests for OpenHandsAgent.get_quota() using FakeQuotaFetcher.

No mocking framework usage, no network access. All test cases use FakeQuotaFetcher or
a simple inline stub for the "raises exception" case.

"""

from __future__ import annotations

from typing import Any

import pytest

from orchestrator import runners
from orchestrator.runners import FakeQuotaFetcher, OpenHandsQuotaAgent
from orchestrator.runners.types import AgentQuota

# Reading an OpenHands name from runners loads the SDK, which takes over a second.
# Do it while a test runs, not on import, and keep those tests on one worker.
pytestmark = pytest.mark.xdist_group("openhands-sdk")

_API_KEY = "sk-test-openhands-quota"  # pragma: allowlist secret


def _make_agent(api_key: str = _API_KEY) -> runners.OpenHandsAgent:
    """Construct a minimal OpenHandsAgent with an explicit api_key."""
    return runners.OpenHandsAgent(api_key=api_key)


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------


def test_valid_response_returns_correct_quota() -> None:
    """FakeQuotaFetcher with valid response returns the correct AgentQuota.

    {"total_granted": 100.0, "total_used": 25.0}
    → balance_usd=75.0, max_balance_usd=100.0, label="OpenAI credit balance"
    """
    agent = _make_agent()
    fetcher = FakeQuotaFetcher(response={"total_granted": 100.0, "total_used": 25.0})

    result = agent.get_quota(fetcher=fetcher)

    assert result is not None
    assert isinstance(result, AgentQuota)
    assert result.balance_usd == 75.0
    assert result.max_balance_usd == 100.0
    assert result.label == "OpenAI credit balance"
    assert result.balance_pct is None


def test_the_reader_that_needs_no_sdk_reports_the_same_quota_under_the_same_name() -> None:
    """The server lists runners with this reader, matched to the runner by its name."""
    fetcher = FakeQuotaFetcher(response={"total_granted": 100.0, "total_used": 25.0})
    reader = OpenHandsQuotaAgent(api_key=_API_KEY)

    assert reader.name == runners.OpenHandsAgent.name
    assert reader.get_quota(fetcher=fetcher) == _make_agent().get_quota(fetcher=fetcher)


def test_missing_api_key_returns_none_without_calling_fetcher() -> None:
    """When the API key is absent, get_quota() returns None and the fetcher is not called."""

    class _CountingFetcher:
        def __init__(self) -> None:
            self.call_count = 0

        def fetch_openai_credits(self, api_key: str) -> dict[str, Any]:
            self.call_count += 1
            return {"total_granted": 100.0, "total_used": 0.0}

    fetcher = _CountingFetcher()
    result = OpenHandsQuotaAgent(api_key="").get_quota(fetcher=fetcher)

    assert result is None
    assert fetcher.call_count == 0


def test_fetcher_raises_exception_returns_none() -> None:
    """When the fetcher raises any Exception, get_quota() swallows it and returns None."""

    class _RaisingFetcher:
        def fetch_openai_credits(self, api_key: str) -> dict[str, Any]:
            raise RuntimeError("network failure")

    agent = _make_agent()
    result = agent.get_quota(fetcher=_RaisingFetcher())

    assert result is None


def test_response_missing_total_granted_returns_none() -> None:
    """When the response is missing 'total_granted', get_quota() returns None."""
    agent = _make_agent()
    fetcher = FakeQuotaFetcher(response={"total_used": 25.0})

    result = agent.get_quota(fetcher=fetcher)

    assert result is None


def test_response_missing_total_used_returns_none() -> None:
    """When the response is missing 'total_used', get_quota() returns None."""
    agent = _make_agent()
    fetcher = FakeQuotaFetcher(response={"total_granted": 100.0})

    result = agent.get_quota(fetcher=fetcher)

    assert result is None
