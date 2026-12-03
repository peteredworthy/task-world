# Tier B record (2026-12-02 to 2026-12-03)

Live-model evidence for the task revision loop. Results and findings are in
[the plan](../2026-11-29-task-revision-loop.md), under "Tier B results";
this folder keeps what is needed to repeat the runs.

- `tasks/`: the three B2 change requests, each run through the quick-change
  routine with units on and with units off. B1 replays the request of run
  f6a543f9 (GardenGame, feature `fallen-leaf-food`), read from that run's
  config rather than copied here.
- `acceptance/`: the hidden acceptance tests. The runs never saw them. Each
  was checked against a reference implementation written from the request
  text alone (103 cases, all passing) before any run started.
- `harness/`:
  - `serve_tierb.py` serves an isolated Orchestrator from a given checkout,
    with its own port, database, journal, repos and worktrees.
  - `launch.py` creates and starts one run with gpt-6.1-terra at high
    reasoning, the settings f6a543f9 used.
  - `watch.py` reports status changes and answers clarifications.
  - `answer.py` replies "Proceed with your best reading of the request." to
    every pending clarification, as agreed, and logs it.
  - `collect.py` scores a run from its events and runs the hidden tests on
    its final worktree.
- `clarifications.jsonl`: every question asked and the reply given.
- `operator.jsonl`: the one operator action, which extended B1.
- `results.json`: the per-run scores.

## How the runs were served

- **Branch:** `uv run uvicorn serve_tierb:app --app-dir <harness> --host
  127.0.0.1 --port 8710`, run from this branch's checkout, with
  `TIERB_ROOT=<workspace>/branch`, `TIERB_CODE=<checkout>` and
  `TIERB_PORT=8710`.
- **Main (B3):** the same on port 8711, from a detached checkout of main
  5575df0ac. That checkout carried only the store and inspection parts of
  b1d39913e, because without them no implementation step can finish (see
  the results). Nothing else from this branch.
- **Repositories:** GardenGame is a clone with its remote removed.
  tidbits is a two-commit fixture: a `clamp` helper and its tests.
