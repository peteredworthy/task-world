"""Pure validators for routine-declared repository path patterns."""

from __future__ import annotations


def canonical_authority_pattern(value: str) -> str:
    """Validate the small, segment-aware authority glob language."""
    if not value or value != value.strip() or value.startswith("/") or "\\" in value:
        raise ValueError("authority pattern must be a non-empty canonical repo-relative path")
    if any(ord(char) < 32 for char in value):
        raise ValueError("authority pattern must not contain control characters")
    parts = value.split("/")
    if any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts):
        raise ValueError("authority pattern contains an unsafe path segment")
    previous_recursive = False
    for index, part in enumerate(parts):
        if any(token in part for token in ("?", "[", "]")):
            raise ValueError("authority patterns do not support character classes or ?")
        if part == "**":
            if len(parts) == 1:
                raise ValueError("authority pattern must not be repository-wide **")
            if previous_recursive:
                raise ValueError("authority patterns must not contain consecutive ** segments")
            previous_recursive = True
            continue
        previous_recursive = False
        if "*" not in part:
            continue
        if not (part.startswith("*.") and part.count("*") == 1 and len(part) > 2):
            raise ValueError("authority glob segments are limited to *.suffix")
        if part[1:].casefold() == ".git":
            raise ValueError("authority pattern must not match .git")
        if index != len(parts) - 1:
            raise ValueError("authority suffix glob must be the final segment")
    if "**" in parts and parts[-1] != "**":
        raise ValueError("authority recursive glob must be an explicit trailing /** subtree")
    return value
