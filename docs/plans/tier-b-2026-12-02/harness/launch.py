"""Create and start one tier B run; append it to results/runs.jsonl."""

import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
RUNNER = {
    "model": "gpt-6.1-terra",
    "callback_channel": "rest",
    "restrictions": "managed",
    "reasoning_effort": "high",
    "local_provider": "openai",
}


def call(base: str, method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        f"{base}{path}",
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read() or b"{}")


def main() -> None:
    label, base, repo, feature, request_file, units = sys.argv[1:7]
    request = Path(request_file).read_text().strip()
    repos = call(base, "GET", "/api/repos")["repos"]
    branch = next(item["default_branch"] for item in repos if item["name"] == repo)
    run = call(base, "POST", "/api/runs", {
        "repo_name": repo,
        "branch": branch,
        "routine_id": "quick-change",
        "config": {"feature": feature, "request": request, "task_units": units == "on"},
        "agent_runner_type": "codex_server",
        "agent_runner_config": RUNNER,
    })
    call(base, "POST", f"/api/runs/{run['id']}/start")
    record = {"label": label, "run_id": run["id"], "server": base, "repo": repo, "branch": branch,
              "feature": feature, "task_units": units == "on", "started": time.time()}
    with (ROOT / "results" / "runs.jsonl").open("a") as out:
        out.write(json.dumps(record) + "\n")
    print(label, run["id"])


main()
