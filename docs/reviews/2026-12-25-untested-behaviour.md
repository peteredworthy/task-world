# Behaviour the tests do not cover

Written with the test speed-up on `perf/fast-tests`. "Default run" means `uv run pytest tests/unit`
plus `make test-integration`, which includes graph qualification. "Slow suite" means
`make test-slow`, which is opt-in.

## 1. Tested before in the default run, now only in the slow suite

- Seven of the nine joined qualification cases that run agents: single batch, dependent
  batches, plan amendment, smoke, correction, defective candidate and defective verifier
  (`tests/integration/test_joined_qualification_execution.py`). The default run executes
  "blocked" in a separate process and "cancellation-restart" in the test process. The rules
  behind the other seven are tested on the graph without real agents, Git or HTTP.

## 2. Tested before end to end, now only in parts

Each rule below is still tested. What is gone is one run that carries it through the real
API, driver, Git and database.

- **Recovery:** dispatching the corrective worker after a failed final audit; two plan repairs
  in a row; a failed check inside a reliable-plan run stored in SQLite; committing the output
  of an amended run.
- **Decision answers:** acceptance and refusal through the real dispatcher for the verifier,
  discovery and correction roles; a verifier that changes files after it has answered; a staged
  payload that is missing; repeated delivery of a discovery brief.
- **Restarts:** a clarification that waits while the server process is replaced; a third restart
  of the same run; three kills in one run (now three runs with one kill each); a lost checkpoint,
  an old outbox schema and a live writer as separate crashes (now one combined crash).
- **Pause and resume:** pausing a second time, with a live runner, after a resume; resuming after
  a pause that stopped a runner before it had submitted.
- **Task units:** a planned builder's clean exit; a planner that resubmits through the project
  gate after a repair; three dependent revisions in one run.
- **Delivery programs:** two inventory readers live at the same moment; an executable that
  disappears after its launch check.
- **Workspaces:** merging back into a run branch that has no commit of its own; reviewing a
  changed *tracked* binary file with mode 755 (now an untracked one).
- **HTTP:** the 422 answer for a malformed predecessor record.
- `run_frozen_evaluation_api_probe` as a whole. Its phases are tested one by one.

## 3. Not tested before either

- Adding a repository whose clone takes longer than 60 seconds. A successful and a refused clone
  are tested with real Git.
- Reading quota from the real Claude service and through `HttpQuotaFetcher`. Both have fixed
  addresses and no way to inject a client. What happens with their answers is tested.
- `/api/agent-runners` asking the real OpenHands quota reader.

## 4. Product faults found and not fixed

- **Merge back** (`src/orchestrator/git/ops/branch_ops.py`): with `dirty_action="stash"` and only
  untracked files, it can apply an older, unrelated stash. A squash conflict leaves conflict
  markers in the main checkout, and with "stash" also leaves the user's changes in the stash. The
  list of dirty files can lose the first letter of a name.
- **Resume** (`src/orchestrator/workflow/graph_driver.py`): if the driver refuses a run that is
  resuming, for example because its runner is not supported, the reason is dropped. The run stays
  `resuming` with nothing working on it, and the liveness check only looks at `active` runs.
- **Verifier verdicts** (`verifier_verdicts_view`): with two verifiers on one candidate, the
  verdict returned depends on Python's hash seed.
- **Quota reset time** (`parse_reset_time`): "resets 12am" becomes a time that has already passed.
- **CLI:** `runs create` offline without a required input, and `runs resolve-unit` without a
  server, end in a traceback. `runs watch` reports an error when the server closes normally.
