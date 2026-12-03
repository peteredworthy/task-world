Add `tidbits/durations.py` with `parse_duration(text: str) -> datetime.timedelta` and `format_duration(value: datetime.timedelta) -> str`, with tests in `tests/test_durations.py`.

parse_duration ignores leading and trailing whitespace and accepts two forms:
A. Compact: one or more parts of the form <number><unit>, with units w (weeks), d, h, m and s, case-insensitive. Parts may be separated by a single space and nothing else. Each unit appears at most once, in the order w, d, h, m, s. Numbers are non-negative integers, except that the last part may be a decimal such as "1.5h"; a decimal anywhere else ("1.5h30m") is invalid.
B. ISO 8601 durations, uppercase only: "P", then either "<n>W" on its own (as in "P2W") or an optional "<n>D", then optionally "T" followed by any of "<n>H", "<n>M", "<n>S" in that order. Numbers are integers, except that the last component may be a decimal. "P", "PT", "P1DT" and anything with "W" plus another component are invalid.
Anything else raises ValueError, and the error message includes repr() of the original input. Empty input and negative values ("-1h") are invalid.

format_duration returns the canonical compact form: days, hours, minutes and seconds as in "1d2h3m4s" (no weeks; days may exceed 6), leaving out zero units. A zero duration is "0s". Seconds keep up to 6 decimal places with trailing zeros removed ("1.5s"). A negative duration raises ValueError. parse_duration(format_duration(x)) == x for every non-negative x.

Examples:
- parse_duration("1h30m") == timedelta(hours=1, minutes=30)
- parse_duration("2d 4h") == timedelta(days=2, hours=4)
- parse_duration("1.5h") == timedelta(hours=1.5)
- parse_duration("PT1H30M") == timedelta(hours=1, minutes=30)
- parse_duration("P2W") == timedelta(weeks=2)
- parse_duration("P1DT2H") == timedelta(days=1, hours=2)
- parse_duration("1h1h"), parse_duration("30m1h") and parse_duration("1.5h30m") raise ValueError
- format_duration(timedelta(days=9, seconds=3661)) == "9d1h1m1s"
- format_duration(timedelta(0)) == "0s"
- format_duration(timedelta(seconds=1.5)) == "1.5s"
