# Slice 8: accepted evidence release

Task units release evidence only after the worker and every required evaluator
settle on an accepted candidate. Successor planning, downstream work and
run-wide final obligations wait for the relevant unit closures. A later edge
backfills the accepted candidate and its exact verifier and check results.

The scheduler also handles wildcard and exact-record edges without blocking an
unrelated non-unit recovery planner. Final acceptance, audit and final gates
remain run-scoped, including when a patch omits explicit unit edges. A
candidate-bound invariant check remains part of its unit and can run before
that unit closes.

After the two-horizon qualification, planner routines were admitted with task
units enabled by default. Explicit `task_units: false` keeps legacy behavior;
frozen evaluation cases retain their sealed legacy configuration.

## Regression coverage

- `tests/unit/test_graph_slice8_release.py` drives a passing verifier followed
  by a failed required check, accepts a horizon-template patch during revision,
  then executes successors and a run-wide final gate after acceptance. It checks
  candidate, check, snapshot and agent identities through replay.
- `tests/integration/test_reliable_plan_sequential_profile.py` covers two
  reliable-plan horizons in legacy mode and in unit mode after either a verifier
  or required-check failure. It checks a revision-time patch, accepted evidence,
  sealed runner assignments, final acceptance, audit and replay.
- The final-wildcard, member-invariant, recovery-release and run-wide unit tests
  cover multiple units, exact and mixed selectors, non-unit recovery, exhausted
  units and final obligations without explicit unit edges. Public API tests cover
  omitted, explicit true and explicit false task-unit configuration.

## Validation

On the revised candidate, host `make test-graph-qualification` passed all 8
serial timing cases and 669 other cases. This included the nested sandbox test
that could not run inside the managed builder sandbox. The focused horizon and
reliable-plan tests passed, as did Ruff, formatting, Pyright and the projection
boundary checker. No projection shape or reducer changed, and no paid model
evaluation ran.

Task World run `288a881a-2c2d-428c-9b21-f6dac85aff8c` passed the revised
candidate's submission gate with 7,220 tests and 6 skips. Its independent
Codex Server verifier graded all three requirements A. The accepted candidate
tree was `98f791e6c255367cfefc4efab066e4cea071a381`.
