"""Print one line whenever a tier B run's status, pause reason or step progress changes."""

import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
seen: dict[str, str] = {}


def get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)


while True:
    runs = [json.loads(line) for line in (ROOT / "results" / "runs.jsonl").read_text().splitlines()]
    superseded = set((ROOT / "results" / "superseded.txt").read_text().split()) if (ROOT / "results" / "superseded.txt").exists() else set()
    runs = [r for r in runs if r["label"] not in superseded]
    active = 0
    for record in runs:
        try:
            run = get(f"{record['server']}/api/runs/{record['run_id']}")
        except Exception as exc:  # noqa: BLE001 - a transient read must not end the watch
            state = f"unreachable {type(exc).__name__}"
        else:
            steps = " ".join(
                f"{step.get('config_id') or step.get('id')}:"
                + ",".join(
                    f"{task.get('status')}"
                    + (f"#{task.get('current_attempt')}" if task.get("current_attempt") else "")
                    + (f"?{task.get('pending_clarification_count')}" if task.get("pending_clarification_count") else "")
                    for task in step.get("tasks", [])
                )
                for step in run.get("steps", [])
            )
            state = f"{run['status']} pause={run.get('pause_reason')} err={(run.get('last_error') or '')[:160]} | {steps}"
            if run["status"] not in {"completed", "failed", "cancelled"}:
                active += 1
        if state.startswith("paused pause=awaiting_user_input"):
            import subprocess

            answered = subprocess.run(
                [sys.executable, str(ROOT / "answer.py"), record["server"], record["run_id"], record["label"]],
                capture_output=True, text=True,
            )
            state += f" -> auto-answered: {answered.stdout.strip() or answered.stderr.strip()[-200:]}"
        if seen.get(record["run_id"]) != state:
            seen[record["run_id"]] = state
            print(f"{time.strftime('%H:%M:%S')} {record['label']}: {state}", flush=True)
    if len(sys.argv) > 1 and active == 0:
        break
    time.sleep(30)
