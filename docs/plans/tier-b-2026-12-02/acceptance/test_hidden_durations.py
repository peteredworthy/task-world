"""Hidden acceptance for the durations task: the same rules, other inputs."""

from datetime import timedelta

import pytest

from tidbits.durations import format_duration, parse_duration


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("  45S ", timedelta(seconds=45)),
        ("1w2d", timedelta(days=9)),
        ("1W 1D 1H 1M 1S", timedelta(weeks=1, days=1, hours=1, minutes=1, seconds=1)),
        ("1h 30m", timedelta(hours=1, minutes=30)),
        ("0s", timedelta(0)),
        ("2m0.25s", timedelta(minutes=2, seconds=0.25)),
        ("PT0.5S", timedelta(seconds=0.5)),
        ("P3D", timedelta(days=3)),
        ("PT36H", timedelta(hours=36)),
        ("P1DT1H1M1.5S", timedelta(days=1, hours=1, minutes=1, seconds=1.5)),
        ("PT1.5M", timedelta(minutes=1.5)),
    ],
)
def test_valid(text: str, expected: timedelta) -> None:
    assert parse_duration(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "-1h",
        "1.5",
        "h",
        "2d  4h",
        "1m1h",
        "1s1s",
        "1.5d2h",
        "1h,30m",
        "P",
        "PT",
        "P1DT",
        "P1W2D",
        "pt1h",
        "P1.5DT2H",
        "PT1M2H",
        "1x",
    ],
)
def test_invalid(text: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(text)


def test_error_message_names_the_input() -> None:
    with pytest.raises(ValueError) as caught:
        parse_duration("abc")
    assert "'abc'" in str(caught.value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (timedelta(minutes=60), "1h"),
        (timedelta(days=1, microseconds=250000), "1d0.25s"),
        (timedelta(microseconds=1), "0.000001s"),
        (timedelta(days=14), "14d"),
        (timedelta(hours=25, minutes=1), "1d1h1m"),
    ],
)
def test_format(value: timedelta, expected: str) -> None:
    assert format_duration(value) == expected


def test_format_rejects_negative() -> None:
    with pytest.raises(ValueError):
        format_duration(timedelta(seconds=-1))


@pytest.mark.parametrize(
    "value",
    [
        timedelta(0),
        timedelta(days=3, hours=4, minutes=5, seconds=6, microseconds=7),
        timedelta(seconds=59.999999),
        timedelta(weeks=5),
    ],
)
def test_round_trip(value: timedelta) -> None:
    assert parse_duration(format_duration(value)) == value
