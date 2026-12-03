"""Hidden acceptance for the slugify task: the same rules, other inputs."""

import pytest

from tidbits.text import slugify


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Ærø Island", "aero-island"),
        ("Łódź", "lodz"),
        ("Þórr’s hammer", "thorrs-hammer"),
        ("Œuvre complète", "oeuvre-complete"),
        ("Ünïcödé", "unicode"),
        ("ﬁve ½ cups", "five-1-2-cups"),
        ("Rock 'n' Roll", "rock-n-roll"),
        ("", ""),
        ("--__--", ""),
        ("Version 2.0 (beta)", "version-2-0-beta"),
    ],
)
def test_text_rules(text: str, expected: str) -> None:
    assert slugify(text) == expected


def test_separators() -> None:
    assert slugify("A--B__C", separator="_") == "a_b_c"
    assert slugify("a b", separator="--") == "a--b"
    assert slugify("  a  ", separator=".") == "a"


@pytest.mark.parametrize(
    ("text", "max_length", "expected"),
    [
        ("one two three", 7, "one-two"),
        ("one two three", 8, "one-two"),
        ("one two three", 3, "one"),
        ("abcdef ghi", 4, "abcd"),
        ("x y", 1, "x"),
        ("one two", 100, "one-two"),
    ],
)
def test_max_length(text: str, max_length: int, expected: str) -> None:
    assert slugify(text, max_length=max_length) == expected


def test_max_length_counts_a_long_separator() -> None:
    assert slugify("a b c", separator="--", max_length=4) == "a--b"
    assert slugify("a b c", separator="--", max_length=3) == "a"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"separator": ""},
        {"separator": "a1"},
        {"separator": "é"},
        {"separator": "-7"},
        {"max_length": 0},
        {"max_length": -3},
    ],
)
def test_invalid_arguments(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        slugify("a b", **kwargs)  # type: ignore[arg-type]
