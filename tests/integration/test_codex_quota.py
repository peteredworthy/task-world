"""Codex quota comes from a real app-server conversation, here with a scripted server."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

# Answers the rate-limit request only after a complete handshake.
CODEX = """#!{python} -IS
import json, sys
assert sys.argv[1:] == ["app-server"]
seen = []
for line in sys.stdin:
    request = json.loads(line)
    seen.append(request["method"])
    if request["method"] == "initialize":
        print("starting up", flush=True)
        print(json.dumps({{"id": request["id"], "result": {{}}}}), flush=True)
    if request["method"] == "account/rateLimits/read":
        assert seen == ["initialize", "initialized", "account/rateLimits/read"]
        print(json.dumps({{"id": request["id"], "result": {result}}}), flush=True)
"""

READ_QUOTAS = """
import json, os, sys
from orchestrator.runners.agents.codex import CodexServerAgent
quotas = []
for path in sys.argv[1:]:
    os.environ["PATH"] = path
    quota = CodexServerAgent().get_quota()
    quotas.append(quota and quota.model_dump(mode="json"))
print(json.dumps(quotas))
"""


def _codex(directory: Path, result: dict[str, Any]) -> str:
    directory.mkdir()
    codex = directory / "codex"
    codex.write_text(CODEX.format(python=sys.executable, result=result))
    codex.chmod(0o755)
    return str(directory)


def test_codex_quota_reports_the_weekly_window_or_nothing(tmp_path: Path) -> None:
    limits = {
        "planType": "pro",
        "primary": {"usedPercent": 90, "windowDurationMins": 300},
        "secondary": {"usedPercent": 25, "windowDurationMins": 10080, "resetsAt": 1767225600},
    }
    paths = [
        _codex(tmp_path / "weekly", {"rateLimits": limits}),
        _codex(tmp_path / "malformed", {"rateLimits": {"secondary": {"usedPercent": "lots"}}}),
        str(tmp_path / "not-installed"),
    ]

    read = subprocess.run(
        [sys.executable, "-c", READ_QUOTAS, *paths], capture_output=True, text=True, timeout=30
    )

    assert read.returncode == 0, read.stderr
    weekly, malformed, not_installed = json.loads(read.stdout)
    assert weekly["balance_pct"] == 75
    assert weekly["label"] == "Codex (pro) — 7d remaining · resets Jan 01"
    (window,) = weekly["breakdown"]
    assert window["label"] == "7d window"
    assert window["remaining_pct"] == 75
    assert window["resets_at"] == "2026-01-01T00:00:00+00:00"
    assert (malformed, not_installed) == (None, None)
