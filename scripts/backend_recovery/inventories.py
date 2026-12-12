"""Fixed bindings for the example inventory programs.

Run `uv run python scripts/backend_recovery/inventories.py bindings` and add
the JSON object to server configuration. Paths refer to this installation.
The programs read committed before.txt and after.txt at the repository root.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any


def bindings() -> dict[str, Any]:
    return {
        "program_commands": {
            f"inventory-{verb}": {
                "version": 1,
                "argv": [sys.executable, "-I", str(Path(__file__).resolve()), verb],
                "timeout_seconds": 10,
                "max_output_bytes": 16384,
                "environment": {},
            }
            for verb in ("before", "after", "difference", "report")
        }
    }


def observe(verb: str, inputs: dict[str, Any]) -> dict[str, Any]:
    if verb in {"before", "after"}:
        path = Path(f"{verb}.txt")
        if inputs or path.is_symlink() or not path.is_file():
            raise ValueError("inventory requires a regular file in the snapshot")
        return {"names": [line for line in path.read_text(encoding="utf-8").splitlines() if line]}
    if verb == "difference":
        missing = sorted(set(inputs["before"]["names"]) - set(inputs["after"]["names"]))
        return {"missing": missing, "summary": "" if missing else "No entries missing."}
    if verb == "report":
        names = inputs["difference"]["missing"]
        if not names:
            raise ValueError("report requires missing entries")
        return {"missing": names, "summary": f"Missing {', '.join(names)}."}
    raise ValueError("unknown inventory command")


if __name__ == "__main__":
    _, command = sys.argv
    print(
        json.dumps(bindings() if command == "bindings" else observe(command, json.load(sys.stdin)))
    )
