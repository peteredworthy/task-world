# Manual review API evidence

## Before the fix

`uv run pytest -n 0 -q tests/integration/test_manual_review_ownership.py` failed
in `test_manual_review_refuses_each_unsettled_owner`. The real review route returned
HTTP 200 with commit `9c556ceee0ac02a5531909744d86283b54f6bce8` instead of 409,
and the Git and file state comparison failed. The request was a file revert on
a disposable Git worktree with a canonical unsettled gate receipt in SQLite.

## After the fix

The focused HTTP command exercises both the ownership cases and the existing
review API behavior.

```sh
uv run pytest --run-slow -n 0 -q tests/integration/test_manual_review_ownership.py tests/integration/test_prune_api.py
```

- File revert and prune apply return 409 with an ownership conflict for a live
  scripted graph runner, an unsettled submission gate, an unsettled semantic
  checkout, and an interrupted Git commit request. Each case is seeded separately.
  The tests compare the target file bytes, HEAD, unstaged diff, and cached diff
  before and after each response. The gate case includes staged and unstaged
  edits. These tests use ASGI HTTP requests, a real Git linked worktree, and
  file-backed SQLite for the concurrent cases.
- Prune preview returns 200 while the gate is unsettled. Its resulting diff
  retains the unselected file and omits the selected file. The same checkout
  state comparison passes.
- The concurrent HTTP test holds the process-external lock until both routes
  have passed preflight. The checkout remains unchanged while they wait.
  Publishing an unsettled gate receipt before release causes both requests to
  return 409. After settlement, a revert waiting on the same lock returns 200
  and restores the base file with the reported SHA at HEAD.
- Idle prune apply returns 200 with the last of two commits at HEAD. It restores
  the selected whole file and removes the selected line while retaining the
  other line and the unselected file. Both commits run inside the single
  ownership section in the route.
- The scripted runner's start is also blocked while checkout ownership is held.
  It starts once the owner releases the lock and then both review writes refuse
  while that runner is live.

The proven review paths are file revert, prune apply, and prune preview.
The manual and agent conflict-resolution endpoints, revert-back-merge, and
back-merge still need endpoint-specific ownership coverage. Runtime retry
authorization belongs to the separate recovery follow-on.

The focused HTTP suite passed all 21 tests. Ruff, Ruff format checking, and
Pyright passed for the changed Python files.

`make test-builder` passed with 7,639 default Python tests, 6 skips, 8 serial
graph timing tests, 1,145 parallel graph qualification tests, and 532 UI
tests. UI lint and type checking also passed. The focused HTTP suite was rerun
after the final admission changes.

`make test-host` is pending at submission. Task World runs it against the
submitted candidate.
