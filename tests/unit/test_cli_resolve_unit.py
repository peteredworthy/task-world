"""`orchestrator runs resolve-unit` refuses invalid combinations before any request."""

import pytest
from click.testing import CliRunner

from orchestrator.cli import cli


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["extend"], "extend requires --by"),
        (["accept", "--by", "2"], "accept takes no --by"),
    ],
)
def test_resolve_unit_validates_its_action_before_calling_the_server(
    arguments: list[str], message: str
) -> None:
    result = CliRunner().invoke(
        cli,
        ["runs", "resolve-unit", "run-1", "unit-1", *arguments, "--url", "http://127.0.0.1:9"],
    )

    assert result.exit_code == 1
    assert message in result.output
