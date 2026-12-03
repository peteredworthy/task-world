"""Which clients the LM Studio bridge treats as this host's runner processes."""

from __future__ import annotations

import pytest

from orchestrator.api import is_loopback_host


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("127.0.0.1", True),
        ("127.8.9.10", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("localhost", True),
        ("10.0.0.4", False),
        ("192.168.1.20", False),
        ("::ffff:10.0.0.4", False),
        ("2001:db8::1", False),
        ("testclient", False),
    ],
)
def test_only_loopback_addresses_count_as_local(host: str, local: bool) -> None:
    assert is_loopback_host(host) is local
