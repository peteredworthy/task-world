# F06 / F07 implementation evidence

F06 now uses one bounded `stop_exact_runner_process` operation for dispatcher
recovery and interrupted conflict jobs. It confirms that the reported root's
PID, creation time and command identity is gone before returning. An unknown
observation cannot release ownership. Observations can briefly be unknown
during process exit; the five-second window permits them to resolve, then
raises `ProcessQuiescenceError` if exit remains unconfirmed. Conflict recovery
keeps its reservation on that error. The helper does not inspect descendants.

Baseline: four process registry cases, four real subprocess integration cases,
and 23 experimental-error cases passed before source changes. The strengthened
integration test removed the caller's separate `root.wait()` and immediately
checked the recovery postcondition. It failed on the old implementation:
`observe_runner_process(root_identity) == UNKNOWN`, rather than `GONE`.

After the fixes, all ten process tests pass, including that same production
executor recovery path and an assertion that the child remains alive. A
scripted observer additionally proves unknown observation times out with the
domain error rather than being accepted as exit. The root/child subprocesses
are real; test cleanup separately terminates the child.

Command (worktree source via `PYTHONPATH=$PWD/src`):
`uv run --no-sync --offline pytest --run-slow -n 0 -o cache_dir=/private/tmp/task-world-architecture-pytest-cache tests/unit/test_graph_process_ownership.py tests/integration/test_graph_post_exit_process_ownership.py`

F07 removes the unused root `orchestrator.errors` experiment and the two files
whose 23 tests exclusively exercise or demonstrate that experiment. Source
search found no production imports. The registered domain exception handlers
in `orchestrator.api.errors` remain authoritative. This removes obsolete
behavior the user explicitly rejected; it does not suppress tests of the
actual API error contract. Three existing real API cases pass after removal
(missing run, missing routine, invalid pause state). A separate standalone probe
created the actual app with temporary SQLite and requested
`/api/runs/architecture-missing-run`: HTTP 404,
`{"error":"run_not_found","run_id":"architecture-missing-run"}`.
Independent validation passed; see `identity-process-validation.md`. It found
one additional historical-data gap: a stored observation with a PID but no
creation time or command hash normalized to an empty identity, which recovery
previously treated as nothing to check. The new real-subprocess regression
failed before the repair. Recovery now raises `ProcessQuiescenceError` and
does not signal an uncertain PID; the independent probe confirmed refusal
while the root remained alive for explicit cleanup. Modern producers already
reject partial identities. This change protects recovery of older observations
without adding migration logic.
