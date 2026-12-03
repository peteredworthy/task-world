"""Score tier B runs: events → metrics, hidden acceptance tests → correctness.

Usage: collect.py [label ...]   (default: every run in results/runs.jsonl)
Writes results/<label>.json and prints one summary line per run.
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent
ACCEPTANCE = {
    "slugify": "test_hidden_slugify.py",
    "durations": "test_hidden_durations.py",
    "semver-ranges": "test_hidden_semver.py",
}


def get(url: str) -> object:
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def events(base: str, run_id: str) -> list[dict]:
    out: list[dict] = []
    position = 0
    while True:
        url = f"{base}/api/runs/{run_id}/graph/events?from_position={position}&limit=100&payload_mode=full"
        with urllib.request.urlopen(url, timeout=60) as response:
            page = json.load(response)
            following = response.headers.get("X-Next-Position", "null")
        out.extend(page)
        if following == "null":
            return out
        position = int(following)


def stamp(event: dict) -> float:
    return datetime.fromisoformat(event["timestamp"]).timestamp()


def step_of(node_id: str) -> int | None:
    match = re.search(r"-s-(\d+)-t-", node_id)
    return int(match.group(1)) if match else None


def step_order_violations(evs: list[dict]) -> list[str]:
    """A later step's worker leased while an earlier step's latest evaluations had not all passed."""
    latest: dict[str, tuple[str, bool]] = {}  # evaluator node -> (record, passed)
    violations: list[str] = []
    started: set[int] = set()
    for event in evs:
        payload = event.get("payload") or {}
        if event["event_type"] == "output_record_accepted":
            producer = str(payload.get("producer_node_id", ""))
            if payload.get("record_type") == "verification_report":
                outcome = payload.get("outcome") or (payload.get("value") or {}).get("outcome")
                latest[producer] = (str(payload.get("record_id")), outcome == "passed")
            elif payload.get("record_type") == "check_result":
                status = (payload.get("value") or {}).get("status")
                latest[producer] = (str(payload.get("record_id")), status == "passed")
        if event["event_type"] == "lease_granted":
            node = str(payload.get("node_id", ""))
            step = step_of(node)
            if not node.startswith("worker-") or step is None or step in started:
                continue
            started.add(step)
            earlier = [n for n in latest if (step_of(n) or 0) < step]
            pending = [n for n in earlier if not latest[n][1]]
            if step > 1 and (pending or not earlier):
                violations.append(f"{node} leased at {event['position']}; earlier not passed: {pending or 'no evaluations'}")
    return violations


def findings(evs: list[dict]) -> list[str]:
    out = []
    for event in evs:
        payload = event.get("payload") or {}
        if event["event_type"] == "output_record_accepted" and payload.get("record_type") == "verification_report":
            for grade in (payload.get("value") or {}).get("grades", []) or []:
                reason = grade.get("grade_reason") or grade.get("reason")
                if reason:
                    out.append(f"{payload.get('producer_node_id')} {grade.get('req_id')} {grade.get('grade')}: {reason}")
    return out


def acceptance(record: dict, run: dict) -> dict:
    test = ACCEPTANCE.get(record["feature"])
    worktree = Path(run.get("worktree_path") or "")
    if test is None or not worktree.is_dir():
        return {"ran": False, "reason": "no hidden test" if test is None else f"worktree missing: {worktree}"}
    with tempfile.TemporaryDirectory(prefix="tierb-accept-") as scratch:
        copy = Path(scratch) / "code"
        shutil.copytree(worktree, copy, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", ".pytest_cache"))
        shutil.copy(ROOT / "acceptance" / test, Path(scratch) / test)
        result = subprocess.run(
            ["uv", "run", "--no-project", "--with", "pytest", "python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
             str(Path(scratch) / test)],
            cwd=scratch, env={**__import__("os").environ, "PYTHONPATH": str(copy)},
            capture_output=True, text=True, timeout=300,
        )
    summary = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else result.stderr[-300:]
    passed = int(m.group(1)) if (m := re.search(r"(\d+) passed", summary)) else 0
    failed = int(m.group(1)) if (m := re.search(r"(\d+) failed", summary)) else 0
    errors = int(m.group(1)) if (m := re.search(r"(\d+) error", summary)) else 0
    return {"ran": True, "summary": summary, "passed": passed, "failed": failed + errors,
            "correct": result.returncode == 0}


def score(record: dict) -> dict:
    base, run_id = record["server"], record["run_id"]
    run = get(f"{base}/api/runs/{run_id}")
    evs = events(base, run_id)
    kinds = defaultdict(int)
    for event in evs:
        kinds[event["event_type"]] += 1
    tokens = defaultdict(int)
    for event in evs:
        if event["event_type"] == "node_usage_recorded":
            for key, value in (event.get("payload") or {}).items():
                if key.startswith("gen_ai_usage_") and isinstance(value, int):
                    tokens[key.removeprefix("gen_ai_usage_")] += value
    leases = defaultdict(int)
    for event in evs:
        if event["event_type"] == "lease_granted":
            leases[str(event["payload"].get("node_id"))] += 1
    lifecycle = [e for e in evs if e["event_type"] == "run_lifecycle_changed"]
    result = {
        "label": record["label"],
        "run_id": run_id,
        "task_units": record["task_units"],
        "status": run["status"],
        "pause_reason": run.get("pause_reason"),
        "last_error": run.get("last_error"),
        "wall_seconds": round(stamp(evs[-1]) - stamp(evs[0]), 1) if evs else None,
        "events": len(evs),
        "executions": sum(leases.values()),
        "leases_per_node": dict(leases),
        "revisions_opened": kinds["task_revision_opened"],
        "escalations": kinds["task_revision_escalated"],
        "exhaustions": kinds["task_revision_exhausted"],
        "gap_planners": sum(1 for e in evs if e["event_type"] == "node_created" and (e.get("payload") or {}).get("recovery_reason")),
        "tokens": dict(tokens),
        "step_order_violations": step_order_violations(evs),
        "verifier_findings": findings(evs),
        "lifecycle": [(e["payload"].get("new_state") or e["payload"].get("state") or e["payload"]) for e in lifecycle][-4:],
        "acceptance": acceptance(record, run) if run["status"] in {"completed", "paused", "failed"} else {"ran": False, "reason": run["status"]},
    }
    (ROOT / "results" / f"{record['label']}.json").write_text(json.dumps(result, indent=1, default=str))
    return result


records = [json.loads(line) for line in (ROOT / "results" / "runs.jsonl").read_text().splitlines()]
superseded = set((ROOT / "results" / "superseded.txt").read_text().split()) if (ROOT / "results" / "superseded.txt").exists() else set()
records = [r for r in records if r["label"] not in superseded]
wanted = set(sys.argv[1:])
for record in records:
    if wanted and record["label"] not in wanted:
        continue
    r = score(record)
    acc = r["acceptance"]
    print(f"{r['label']:20} {r['status']:9} pause={r['pause_reason']} wall={r['wall_seconds']}s exec={r['executions']} "
          f"rev={r['revisions_opened']} esc={r['escalations']} gap={r['gap_planners']} order={len(r['step_order_violations'])} "
          f"in={r['tokens'].get('input_tokens', 0)} out={r['tokens'].get('output_tokens', 0)} "
          f"accept={acc.get('summary') if acc.get('ran') else acc.get('reason')}")
