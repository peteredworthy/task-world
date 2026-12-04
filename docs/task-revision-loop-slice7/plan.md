# Slice 7 implementation plan

1. Trace planner patch declarations, scheduling, task-unit policy and builder checkpoint/resume paths against the slice 6 handoff.
2. Add product-path regressions for both planner paths and fix revision routing, evaluator bindings and checkpoint continuation while retaining non-unit recovery.
3. Verify replay, budgets, sealed assignments and guard behavior; run focused and graph qualification checks, Ruff, Pyright and the projection boundary checker.
4. Record evidence and remaining slice 8 work in the task revision loop plan.

## Continuation evidence

- The horizon-template command scenario now fails its first verifier, revises in place from the first candidate snapshot, passes the second candidate, and replays the resulting unit. It also checks that no gap planner was created. The planner task-unit suite passed (63 tests).
- The recovery filter in `schedule.py` uses declared evaluator membership instead of a shared region identifier, preserving recovery for non-unit evaluators in the same region. This boundary still needs a real accepted-failure regression.
- Reliable-plan revision, pending sibling, runtime checkpoint/pause/resume and non-unit corrective-path evidence remain outstanding; this is not slice 7 acceptance. Slice 8 still owns successor release, accepted-evidence backfill, two-horizon qualification and lifting the admission guard.

## Revision 1 continuation

- Unit-only horizon gap planners are retired on scheduling, rather than left planned; the existing horizon scenario observes retirement while a sibling check is running and after revision closes. The focused planner-unit suite passed (63 tests).
- Ruff, Pyright and the projection boundary checker passed. Graph qualification completed with 620 passed and one failure: the macOS submission-quality-gate integration test could not start `sandbox-exec` (`sandbox_apply: Operation not permitted`, exit 71). This environment does not permit changing that sandbox policy.
- This is incomplete: mixed and wildcard failure sources, later run-wide completion, reliable-plan revision, and the requested runtime checkpoint/pause/resume evidence still require product-path regressions. Retirement and replay need further validation before acceptance. Slice 8 remains responsible for successor release, accepted-evidence backfill, two-horizon qualification and lifting the admission guard.

## Portable qualification regression

- The reused-dependency regression now prepares and cleans up the public read-only execution workspace, checks its dependency marker, and runs the isolated Python and pytest launchers in that environment. The focused integration test passed after formatting.
- Mixed and wildcard failure ownership remains unresolved: binding must distinguish the actual producer while retaining later non-unit recovery, and unit-only continuations must not strand quiescence. Full qualification has not been rerun on this changed code; slice 7 remains incomplete.

## Revision 1 verification continuation

- Re-ran `uv run pytest -q tests/unit/test_graph_planner_task_units.py`: 63 passed. This does not cover the mixed-source and wildcard counterexamples and is not qualification evidence.
- The remaining ownership boundary includes both live record binding in `commands/callbacks.py` and edge backfill in `commands/patches.py`; scheduling-only filtering cannot distinguish actual producers for mixed or wildcard edges. Both paths need coordinated changes and replay regressions before acceptance.

## Producer-aware routing checkpoint

- Added a shared filter for failed unit evaluator reports and checks at both live binding and edge backfill. Passed records and records from non-unit producers remain eligible. A focused accepted-unit predicate regression covers failed, timed-out and passed records; the planner-unit suite passed (64 tests) and Ruff passed for the touched graph files.
- This is not acceptance evidence for mixed or wildcard graph commands, later non-unit failure, replay, or the remaining runtime scenarios listed above. Full qualification and the other final checks have not been run on this checkpoint. Do not submit until those requirements are proven.

## Mixed and wildcard routing evidence

- Extended the real horizon command scenario with mixed final-check and wildcard verifier sources. With the live producer filter temporarily removed, both cases failed because the gap planner became ready while the unit check was running. With the filter restored, all 66 planner-unit tests passed; the scenario also verifies the unit revision closes and replays.
- Final unchanged code passed `make test-graph-qualification` (8 performance and 624 other cases), Pyright, Ruff on touched code, and the graph projection boundary checker.
- This does not yet prove later non-unit failure binding, edge backfill, run-wide completion, reliable-plan revision, or the requested runtime checkpoint/pause/resume cases. Slice 7 acceptance remains incomplete; slice 8 retains successor release, accepted-evidence backfill, two-horizon qualification and the admission guard.

## Revision 1 investigation
- Inspected the passed-verification terminalization sweep: it traverses outgoing failure branches without considering other possible incoming failure sources, including a pending final check or wildcard source. This remains an unresolved correctness gap.
- Attempted to extend the command scenario with a delayed final invariant and a failed check. The existing `UnitRun.deliver` harness assumes a task-region member and raises `KeyError: task_region_id` for a run-wide final check, before exercising the reported failure. A real final-check callback fixture must provide its candidate and evidence explicitly; then assert that the gap planner leases and replay preserves the result. No acceptance is claimed from this attempt.

## Delayed final-check fixture continuation
- The horizon command scenario now sets the final check to `latest_accepted`, requires the unit verifier's state, and pins its verification evidence to the second candidate. The three focused variants pass through four additional scheduler ticks with the mixed and wildcard planners still planned. This is not the reported end-to-end counterexample: the final check has not been failed and planner leasing, backfill and replay after that failure remain unproved. The passed-terminal sweep remains unresolved; do not submit on this evidence.

## Mixed-source continuation
- Reproduced the accepted run-wide check callback followed by failure to lease the gap planner. The passed-evidence sweep now preserves a gap with another failure source, and the mixed callback scenario leases the planner after reconcile. `uv run pytest -q -n 0 tests/unit/test_graph_planner_task_units.py` passes (66 tests); Ruff passes on the changed code and test.
- This guard is conservative for multiple sources and needs coverage for all sources passing, wildcard and replay/backfill. Reliable-plan and runtime checkpoint/pause/resume/assignment regressions, full focused checks, qualification, and main-plan evidence remain outstanding. Do not submit yet.

## Replay continuation
- The mixed-source command regression now replays the graph after the failed final check and planner lease, and compares the planner bindings and unit state with the live projection. The focused planner-unit suite passed (66 tests), and Ruff passed for the test file.
- The conservative terminalization guard still needs an all-sources-passed case, and wildcard/backfill, reliable-plan and runtime coverage remain outstanding. Qualification has not been rerun on this tree.

## Mixed-source pass continuation

- Added a real graph-command counterexample for a passing unit verifier followed by a passing run-wide final check. Before the fix the shared gap planner remained planned after reconciliation; it now retires on the accepted final callback and remains retired on replay. The paired failed-final case still leases recovery and replays its binding. The planner-unit suite passed (69 tests).
- Terminalization now checks completed concrete sources' passing evidence rather than treating every other source as permanently live; unresolved, failed and wildcard sources remain conservative. Wildcard retirement, edge backfill, reliable-plan revisions and runtime continuation evidence remain outstanding. Final checks and qualification have not been run on this candidate; do not submit.

## Late-edge continuation

- Added a command-boundary regression that adds a wildcard verifier edge after the unit's failed report has been accepted. The patch is accepted without backfilling that unit failure, the unit revises, and the planner retires. Directly adding an edge from the submitted verifier is rejected by the existing unit rewiring guard; the wildcard path exercises the permitted backfill boundary. The planner-unit suite passed (71 tests).
- This remains incomplete: reliable-plan revision and sealed assignment evidence, planner-built runtime checkpoint/pause/resume, wildcard terminalization and replacement of the helper-only test remain outstanding. Final checks and qualification have not been run on this candidate. Do not submit.

## Wildcard all-pass counterexample

- Extended the real horizon command scenario through a passing final check and reconciliation for the wildcard verifier edge, with a replay assertion. The focused wildcard run reproduces the defect: `planner-gap-region-new` remains `planned` instead of retiring. The failing regression is retained. A safe fix must account for matching non-unit producers that can still appear or fail; treating all current passing verifiers as sufficient without that lifecycle proof risks retiring needed recovery.
- Reliable-plan revision, sealed assignments, runtime checkpoint/pause/resume and final unchanged-code qualification remain outstanding. No requirements are marked complete and this candidate is not ready for submission.

## Continuation verification
- Re-ran the retained wildcard all-pass command regression with `uv run pytest -q -n 0 tests/unit/test_graph_planner_task_units.py -k 'closes_while_workflow and wildcard and pass'`. It fails after reconciliation because `planner-gap-region-new` remains planned. The regression remains in place.
- A safe retirement change must also resolve the accepted late-edge case: otherwise a later final-check failure can bind to a retired planner and become unreachable. Neither this lifecycle change nor the remaining reliable-plan and runtime evidence has been completed. Final qualification has not been run; do not submit this candidate.

## Late final edge command regression

- Added a real accepted-patch case that attaches a final-check failure edge after the unit-only gap is retired. `uv run pytest -q -n 0 tests/unit/test_graph_planner_task_units.py -k 'closes_while_workflow and late_final and fail'` fails because the accepted final failure leaves the planner retired. The regression is retained. The wildcard all-pass regression also still fails. Retirement and patch acceptance need a coordinated lifecycle fix before either can be accepted.
- Reliable-plan revision, runtime continuation evidence and final validation remain outstanding. No requirements have been marked complete or submitted.

## Revision 1 resumed verification

- Re-ran `uv run pytest -q -n 0 tests/unit/test_graph_planner_task_units.py -k 'closes_while_workflow' --maxfail=2`: seven cases passed, while wildcard all-pass and late-final failure remain failing. Both counterexamples are retained.
- The projection reducer permits explicit state changes after retirement, but an edge patch currently emits only edge creation and backfill; a safe restoration must distinguish scheduler-retired recovery from explicitly retired nodes and restore any retired downstream region consistently. Wildcard retirement also needs a sound boundary for future producers. These changes and the remaining product-path evidence are not yet implemented.

## Scheduler candidate continuation

- Applied the supplied scheduler candidate patch. The real graph-command suite now passes all 77 cases, including wildcard retirement, late final failure replacement and replay. `uv run pytest --run-slow -q -n 0 tests/integration/test_planner_patch_task_units.py tests/integration/test_graph_activity_stream.py tests/integration/test_graph_runner_e2e.py` passed 9 cases (42 deselected).
- This is not acceptance: the requested planner-created reliable-plan revision, sealed assignments, runtime checkpoint/pause/resume and additional wildcard/backfill execution evidence still need product-path coverage. The helper-only filter test remains. Final unchanged-code checks and qualification have not been run on this candidate. Do not submit until those are complete.

## Current continuation

- Removed the helper-only producer-filter test and its test-only public graph export; existing command-boundary regressions cover live filtering and wildcard backfill. The planner-unit suite passed 76 cases.
- Updated the main revision-loop plan with the evidence and remaining gaps. Planner-created reliable-plan revision and runtime continuation, additional non-unit and wildcard execution evidence, and final validation remain incomplete; no acceptance is claimed.

## Resumed baseline verification

- Confirmed the supplied scheduler patch is already applied in full with `git apply --reverse --check`. The planner-unit command suite passed 76 tests; the selected planner/controller and runtime integration files passed 9 tests (42 deselected).
- These existing tests do not prove reliable-plan revision with sealed dispatch or planner-created checkpoint, clarification, pause/resume and local repair. The requested non-unit wildcard/backfill execution evidence and final unchanged-code checks also remain outstanding. Slice 7 is not ready for submission.

## Audit-candidate continuation

- Applied the supplied audit-candidate patch with `git apply`. The planner-unit command suite passed all 77 cases, including the accepted final-audit failure, replacement recovery planner, and replay. The selected planner/controller and runtime integration files passed 9 cases (42 deselected).
- Reliable-plan revision with sealed dispatch, planner-created runtime checkpoint/clarification/pause and the remaining non-unit wildcard/backfill product-path evidence are still outstanding. The final unchanged-code checks have not been run; this is not slice 7 acceptance.

## Audit regression revalidation

- Confirmed the supplied audit patch is already applied using `git apply --reverse --check`; the 77 planner command tests pass, including final-audit recovery.
- Ruff, Pyright, the graph projection boundary checker, and `make test-graph-qualification` passed (8 serial performance cases and 635 other cases). These checks do not supply the missing planner-created runtime and reliable-plan revision evidence described above; slice 7 remains incomplete.

## Fresh binding continuation

- Applied the supplied evaluator binding reset and real reliable-plan regression. The reliable-plan and planner-created checkpoint integration tests pass. The required projection closure and these two integration tests passed together (1093 tests).
- A trial extending the planner-created checkpoint case with an exit, stall, operator pause and resume left the unit open in revision 1 after two scheduler ticks; the trial was reverted pending investigation. It does not yet prove a product defect because the fixture's run lifecycle and scheduling need further examination.
- Planner-created clarification, local repair, pause/resume, and non-unit wildcard/backfill execution remain unproved. Final checks and qualification have not been run on this changed tree. Do not submit until these gaps are resolved.

## Planner-created pause continuation

- Extended the production-dispatch horizon worker regression to checkpoint, stall, receive operator pause/resume commands, and finish from its saved file. The worker has no accepted candidate while suspended, closes on review revision 1, and replay agrees. `uv run pytest -q -n 0 tests/integration/test_planner_unit_runtime.py` passed (1 test).
- Planner-created clarification and local repair, and current/future non-unit wildcard and backfill execution remain unproved. Final unchanged-code checks and graph qualification remain required; do not submit on this evidence.

## Final continuation and handoff

- The final focused suite passed 95 tests; the projection closure and relevant integration tests passed 1093 tests. Ruff, Pyright and the projection boundary checker passed.
- The host independently completed `make test-graph-qualification`: 8 serial performance cases and 648 parallel cases passed (350.20 seconds for the parallel suite). The seven implementation files and boundary-manifest regression matched this checkpoint byte-for-byte. The host additionally covered two horizon failed-check parameters and real runner-factory assertions across both revisions, and retained the original stronger submission-gate integration test, restored here. Earlier interrupted attempts were progressing in the frozen-evaluation fixture with its 900-second timeout, not evidence of an xdist teardown defect.
- The submission-envelope fix externalizes a small manifest when the complete staged event and validation evidence approach the envelope limit; its regression checks replay of both manifest and witness.
- The public planner-step admission guard remains. Successor release, accepted-evidence backfill, two-horizon qualification and lifting the guard remain slice 8 work.

## Finalization follow-up

- The prior candidate passed its quality gate and independent review, but finalization failed when a module-scoped fixture inherited linked-worktree Git hook variables; the isolated run also lacked UI dependencies.
- The permanent session-scoped test fixture clears hook Git state before module fixtures create repositories and restores it afterward. The subprocess regression `tests/integration/test_precommit_git_isolation.py` passed (1 test), exercising that environment and checking the hook repository remains clean.
- On this baseline the host completed `make test-graph-qualification` (8 serial and 648 parallel cases passed) and all repository commit hooks, including pytest and UI tests, passed. The planner-step admission guard remains in place; normal submission and its validation gates remain required.
