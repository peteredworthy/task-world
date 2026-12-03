Add `tidbits/semver.py` with strict Semantic Versioning 2.0.0 parsing, ordering and npm-style range matching, with tests in `tests/test_semver.py`.

1. `parse(text: str) -> Version` accepts exactly MAJOR.MINOR.PATCH, an optional "-" prerelease of dot-separated identifiers (ASCII letters, digits and hyphens; numeric identifiers have no leading zeros) and an optional "+" build of dot-separated identifiers. MAJOR, MINOR and PATCH have no leading zeros. No "v" or "=" prefix and no surrounding whitespace. Anything else raises ValueError.
2. `Version` compares by SemVer 2.0.0 precedence with the usual operators. Build metadata is ignored for ordering and equality, so parse("1.0.0+a") == parse("1.0.0+b").
3. `satisfies(version: str, range_: str) -> bool` supports:
   - comparators "1.2.3" or "=1.2.3", ">1.2.3", ">=1.2.3", "<1.2.3" and "<=1.2.3";
   - space-separated comparators, which must all match (AND);
   - "||" between comparator sets, of which any may match (OR);
   - caret: "^1.2.3" means ">=1.2.3 <2.0.0", "^0.2.3" means ">=0.2.3 <0.3.0" and "^0.0.3" means ">=0.0.3 <0.0.4";
   - tilde: "~1.2.3" means ">=1.2.3 <1.3.0";
   - X-ranges: "*", "1.x", "1.2.x", and the partial versions "1" and "1.2", which mean the same as "1.x" and "1.2.x".
4. Prerelease rule, as in npm: a version with a prerelease satisfies a comparator set only if at least one comparator in that set has a prerelease on the same MAJOR.MINOR.PATCH (and the set's comparators all match).

Examples:
- parse("1.0.0-alpha") < parse("1.0.0-alpha.1") < parse("1.0.0-beta") < parse("1.0.0")
- parse("01.0.0") and parse("v1.0.0") raise ValueError
- satisfies("1.4.0", "^1.2.3") is True and satisfies("2.0.0", "^1.2.3") is False
- satisfies("0.2.9", "^0.2.3") is True and satisfies("0.3.0", "^0.2.3") is False
- satisfies("1.2.9", "~1.2.3") is True and satisfies("1.3.0", "~1.2.3") is False
- satisfies("1.5.0", ">=1.2.0 <2.0.0") is True and satisfies("3.0.0", "1.x || >=3.0.0") is True
- satisfies("1.2.4-beta.1", ">=1.2.3") is False
- satisfies("1.2.4-beta.2", ">=1.2.4-beta.1") is True
- satisfies("1.2.5-beta.1", ">=1.2.4-beta.1") is False
