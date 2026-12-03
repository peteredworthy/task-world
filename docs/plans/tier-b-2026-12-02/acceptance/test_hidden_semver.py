"""Hidden acceptance for the semver-ranges task: the same rules, other inputs."""

import pytest

from tidbits.semver import parse, satisfies


def test_precedence_follows_the_specification() -> None:
    ordered = [
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
        "1.0.0",
        "1.0.1",
        "1.1.0",
        "2.0.0",
    ]
    versions = [parse(text) for text in ordered]
    assert all(left < right for left, right in zip(versions, versions[1:]))
    assert sorted(reversed(versions)) == versions


def test_build_metadata_is_ignored() -> None:
    assert parse("1.0.0+build.1") == parse("1.0.0+exp.sha.5114f85")
    assert not parse("1.0.0+zzz") < parse("1.0.0+aaa")


@pytest.mark.parametrize(
    "text",
    [
        "1.0",
        "1",
        "01.0.0",
        "1.02.0",
        "1.0.0-01",
        "1.0.0-",
        "1.0.0+",
        "1.0.0-alpha..1",
        "v1.0.0",
        "=1.0.0",
        " 1.0.0",
        "1.0.0-al_pha",
    ],
)
def test_invalid_versions(text: str) -> None:
    with pytest.raises(ValueError):
        parse(text)


def test_valid_unusual_versions() -> None:
    assert parse("1.0.0-0A.is.legal") < parse("1.0.0")
    assert parse("1.0.0-x-y-z.--") < parse("1.0.0")
    assert parse("0.0.0") < parse("0.0.1-0")


@pytest.mark.parametrize(
    ("version", "range_", "expected"),
    [
        ("0.0.3", "^0.0.3", True),
        ("0.0.4", "^0.0.3", False),
        ("0.2.5", "~0.2.3", True),
        ("0.3.0", "~0.2.3", False),
        ("1.2.0", "1.2", True),
        ("1.3.0", "1.2", False),
        ("1.9.9", "1", True),
        ("2.0.0", "1", False),
        ("3.4.5", "*", True),
        ("1.2.3", "=1.2.3", True),
        ("1.2.3", "<1.2.3", False),
        ("1.2.3", "<=1.2.3", True),
        ("2.5.0", "1.2 || >=2.5.0", True),
        ("2.4.9", "1.2 || >=2.5.0", False),
        ("1.5.0", ">=1.2.0 <1.5.0", False),
        ("1.2.3+build", "1.2.3", True),
    ],
)
def test_ranges(version: str, range_: str, expected: bool) -> None:
    assert satisfies(version, range_) is expected


@pytest.mark.parametrize(
    ("version", "range_", "expected"),
    [
        ("3.4.5-rc.1", "*", False),
        ("2.0.0-rc.1", "<2.0.0", False),
        ("1.2.3-alpha.7", ">1.2.3-alpha.3", True),
        ("1.2.3-alpha.7", "^1.2.3-alpha.3", True),
        ("1.2.4-alpha.7", "^1.2.3-alpha.3", False),
        ("1.2.3-beta", "~1.2.3-alpha", True),
        ("1.2.3-beta", ">=1.0.0 || >=1.2.3-alpha", True),
        ("1.2.3-beta", ">=1.0.0 <1.2.3-alpha.1", False),
    ],
)
def test_prerelease_rule(version: str, range_: str, expected: bool) -> None:
    assert satisfies(version, range_) is expected
