"""Answer every pending clarification on a run with the agreed best-judgment reply; log it."""

import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
ANSWER = "Proceed with your best reading of the request."


def call(url: str, body: dict | None = None) -> object:
    request = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(),
        method="GET" if body is None else "POST", headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read() or b"null")


base, run_id, label = sys.argv[1:4]
for action in call(f"{base}/api/runs/{run_id}/pending-actions"):
    request = action.get("clarification_request")
    if action.get("action_type") != "clarification" or not request:
        continue
    answers = [{"question_id": q["id"], "free_text": ANSWER} for q in request["questions"]]
    call(f"{base}/api/runs/{run_id}/tasks/{request['task_id']}/clarifications/{request['id']}/respond",
         {"answers": answers})
    with (ROOT / "results" / "clarifications.jsonl").open("a") as out:
        out.write(json.dumps({"label": label, "run_id": run_id, "at": time.time(), "node": request.get("node_id"),
                              "questions": [q["question"] for q in request["questions"]], "answer": ANSWER}) + "\n")
    print(label, "answered", len(answers), "question(s) on", request.get("node_id"))
