"""Check Python syntax without importing or running the candidate code."""

import pytest

from scripts.check_no_mocks import violations


@pytest.mark.parametrize(
    "code",
    [
        "from unittest.mock import MagicMock as Double",
        "import unittest.mock as doubles",
        "from unittest import mock as doubles",
        "import unittest as ut\nut.mock.patch.object(cls, 'attr')",
        "from mock import AsyncMock",
        "from pytest_mock import MockerFixture",
        "import pytest as pt\npt.MonkeyPatch.context()",
        "from pytest import MonkeyPatch as MP",
        "def test_read(monkeypatch): pass",
        "async def test_save(*, module_mocker): pass",
        "request.getfixturevalue('mocker')",
        "pytest.mark.usefixtures('monkeypatch')",
        "importlib.import_module('unittest.mock')",
    ],
)
def test_forbids_mocking_tools_even_through_aliases_or_fixtures(code: str) -> None:
    assert list(violations(code))


def test_real_collaborators_and_unrelated_names_are_allowed() -> None:
    source = """
# from unittest.mock import MagicMock
import unittest
from orchestrator.runners import MockAgent
from unittest import TestCase
message = 'pytest.MonkeyPatch, mocker, unittest.mock'
def exercise(client, mock_agent: MockAgent):
    client.patch('/runs')
    return mock_agent
"""
    assert list(violations(source)) == []


def test_reports_every_offending_line_in_order() -> None:
    code = "# documentation\nfrom unittest.mock import patch\n\ndef test_it(mocker): pass"
    assert [line for line, _ in violations(code)] == [2, 4]
