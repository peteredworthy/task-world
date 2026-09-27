"""One-shot scoped export update for the manual-skip continuation refactor.

Run from the repository root with ``uv run python
scripts/refactor_manual_skip_continuation_exports.py``.  Exact anchors make the
script fail rather than broadening an edit when surrounding exports change.
"""

from pathlib import Path


REPLACEMENTS = {
    Path("src/orchestrator/workflow/commands/__init__.py"): (
        (
            "    SkipManualGateCommand,\n    StartFanOutParentCommand,",
            "    SkipManualGateCommand,\n    SkipManualGateResult,\n    StartFanOutParentCommand,",
        ),
        (
            '    "SkipManualGateCommand",\n    "StartFanOutParentCommand",',
            '    "SkipManualGateCommand",\n    "SkipManualGateResult",\n    "StartFanOutParentCommand",',
        ),
    ),
    Path("src/orchestrator/workflow/__init__.py"): (
        (
            "    SkipManualGateCommand,\n    StartFanOutParentCommand,",
            "    SkipManualGateCommand,\n    SkipManualGateResult,\n    StartFanOutParentCommand,",
        ),
        (
            '    "SkipManualGateCommand",\n',
            '    "SkipManualGateCommand",\n    "SkipManualGateResult",\n',
        ),
    ),
}


def main() -> None:
    for path, replacements in REPLACEMENTS.items():
        text = path.read_text()
        for old, new in replacements:
            count = text.count(old)
            if count != 1:
                raise SystemExit(f"{path}: expected one exact anchor, found {count}: {old!r}")
            text = text.replace(old, new)
        path.write_text(text)
        print(path)


if __name__ == "__main__":
    main()
