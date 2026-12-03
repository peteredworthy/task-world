Add `slugify` to a new module `tidbits/text.py`, with tests in `tests/test_text.py`.

Signature: `slugify(text: str, *, separator: str = "-", max_length: int | None = None) -> str`

Rules, applied in this order:
1. Replace these letters first: ß→ss, æ→ae, Æ→ae, ø→o, Ø→o, œ→oe, Œ→oe, ł→l, Ł→l, đ→d, Đ→d, þ→th, Þ→th.
2. Normalize with Unicode NFKD and drop every combining mark, so "Crème Brûlée" becomes "Creme Brulee".
3. Lowercase.
4. Delete apostrophes (' and ’) without inserting a separator: "don't" → "dont".
5. Replace every run of characters other than a–z and 0–9 with one separator.
6. Strip separators from both ends.
7. If max_length is given, the result is at most max_length characters long: cut at the last separator that keeps it within max_length. If the first word alone is longer than max_length, cut that word to max_length characters. Never end with a separator.
8. separator must be a non-empty string with no letter or digit in it, and max_length, when given, must be a positive integer; otherwise raise ValueError.
9. If nothing is left, return "".

Examples:
- slugify("Hello, World!") == "hello-world"
- slugify("Crème Brûlée") == "creme-brulee"
- slugify("Straße") == "strasse"
- slugify("don't stop") == "dont-stop"
- slugify("  --A  B--  ") == "a-b"
- slugify("Hello World", separator="_") == "hello_world"
- slugify("the quick brown fox", max_length=13) == "the-quick"
- slugify("supercalifragilistic", max_length=5) == "super"
- slugify("!!!") == ""
- slugify("a", separator="") raises ValueError
- slugify("a", separator="x") raises ValueError
- slugify("a", max_length=0) raises ValueError
