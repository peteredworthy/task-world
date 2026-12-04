# Slice 8 plan

1. Trace unit closure, edge binding, readiness and final acceptance across patch and callback paths.
2. Add regression cases for revision-time patches and failed required checks, then implement accepted-evidence release with replay-safe events.
3. Qualify two horizons through execution and final acceptance before lifting planner admission; cover public and legacy paths.
4. Run focused and required quality checks, document evidence and limitations in the phase plan, and submit for verification.

## Operator continuation evidence

`tests/unit/test_graph_slice8_release.py` is a real command, patch, and replay
counterexample added while the run was paused. It fails on the unchanged source:
a passing verifier report is bound to the successor while the required check is
still pending; after that check fails, bind-first retains the stale revision-1
report. Implement and retain the regression, then extend coverage to the other
required closure, patch-timing, two-horizon and public admission cases. Avoid
stopping after further inspection; implement one boundary at a time, run focused
tests, and continue through the submitted independent verification.

The plan also requires enabling task units by default for planner-built work
once the two-horizon topology has passed qualification. Cover the public API
with omitted configuration, explicit true and explicit false, preserving the
legacy mode for false. Keep the guard until qualification succeeds.

### Multi-unit final-check regression

`tests/unit/test_graph_slice8_final_wildcard.py` reproduces a remaining failure
through the actual `final_invariant_region` horizon template and scheduler. Its
wildcard verifier edge receives unit 1's accepted report, after which the final
check is leased even though unit 2 also matches that edge and remains open. The
run-wide final check must wait for all relevant units, and then start once they
close. The test also checks replay. This fails on the current checkpoint and
must be fixed without suppressing unit-internal evaluation, non-unit recovery,
or independent verification. Apply equivalent closure gating to relevant
successor/downstream readiness, including wildcard edges, and prove final
acceptance and audit wait as well. Continue to the actual two-horizon execution
and replay before removing the public planner-step guard.

### Selector and non-unit recovery regressions

`tests/unit/test_graph_slice8_recovery_release.py` adds two scheduler
counterexamples independently reproduced after the initial closure gate:

1. An ordinary successor with a wildcard verifier edge selecting an already
   accepted exact record from closed unit 1 should run without waiting for
   unrelated unit 2, which cannot produce that globally unique record.
2. A non-unit check's failed result binds to a wildcard gap planner, but the
   planner is wrongly deferred by a different open unit. Unit failure records
   are suppressed for gap planners, so that unit is not a relevant recovery
   source. The non-unit recovery planner must remain dispatchable.

Both tests currently fail with `task_unit_not_closed`. Fix the over-broad
scheduler dependency test while keeping the separate run-wide final wildcard
regression passing. Preserve legacy and mixed-selector recovery, replay, and
unit-internal evaluation. Then finish the required actual two-horizon proof,
public API admission/default cases, and full qualification before submitting.

### Continuation status

The scheduler now excludes unrelated units for an exact existing record selector
and excludes unit evaluator failure sources from gap-planner failure selectors.
The four slice 8 release, final wildcard, and recovery regression tests pass;
Ruff and Pyright pass. This is not complete qualification: verify selector
combinations and closure release, implement the actual two-horizon proof and
public admission changes, and run all remaining required gates before submission.

### Two-horizon qualification and recovery variants

The existing sequential reliable-plan integration case is now parametrized for
legacy and task-unit modes, and marked `graph_qualification`. Both variants
passed in an independent run. The unit-mode case fails the first verifier,
reopens the same worker on that candidate's snapshot, accepts revision 2,
materializes the second horizon, checks distinct sealed worker and verifier
assignments, runs final acceptance and audit outside the units, completes the
final gate, and replays the durable graph. Preserve this proof and expand it if
needed; it uses the real graph controller and accepted patch transactions.

The recovery regression is now parametrized across both the `gap_planner`
node kind and planner role, and both direct and nested `any_of` failure
selectors. Three variants currently fail because scheduler gating recognizes
only the planner role and a top-level failure selector. Fix these variants
without regressing the independent exact-record and final-wildcard cases. Then
run the focused and full graph qualifications, implement and test public
planner-step admission and the default for units, update the phase plan, and
submit for independent verification. The run-wide obligations remain outside
unit regions.

### Remaining run-wide and mixed-selector failures

`tests/unit/test_graph_slice8_runwide.py` contains four independently reproduced
failures: run-scoped final acceptance, final audit and final gate may be declared
without unit edges and then start while another unit is open; acceptance can
also start while a unit has exhausted and is escalating. These final obligations
must wait for all relevant run units to close, even without explicit edges, while
escalation and non-unit recovery remain runnable. The tests also require release
after closure and replay consistency.

`tests/unit/test_graph_slice8_recovery_release.py` adds mixed `any_of`
selectors. A non-unit failure already bound with `bind_first` must reach its
gap planner even if an unrelated open unit matches another selector option.
This applies to both the legacy gap-planner kind and the planner role. Four
mixed-selector cases currently fail; preserve all other selector and wildcard
closure tests.

The second graph qualification finished: 8 timing cases and 656 graph cases
passed; one nested `sandbox-exec` submission-gate test failed with `sandbox_apply:
Operation not permitted` inside the managed runner. The operator will run the
full qualification from the checkout environment after these code fixes. Do not
skip, suppress, or weaken that test; keep the Codex Server runner settings.

### Final-node shape follow-up

Independent regressions also exposed two unlabelled run-wide shapes: a
`final_gate` node without `semantic_stage`, and a horizon-template invariant
check with a concrete verifier edge. Both could start while a different unit
remained open. The scheduler now recognizes the final-gate kind and run-wide
invariant-gate role directly. The new candidate-bound invariant-check test
ensures that an invariant check belonging to a unit can still run while that
unit is open. These changes were applied while this run was checkpointed and
will be included in the host qualification and independent verification.

### Host qualification

The host ran `make test-graph-qualification` on the exact candidate: all 8
serial timing cases and 668 other cases passed, including the nested sandbox
test. The focused suite passed 105 tests; Ruff, format, Pyright and the graph
projection boundary checker passed. The evidence is in
`/private/tmp/task-world-slice8-host-qualification.md` and the qualified
21-file manifest in `/private/tmp/task-world-slice8-qualified-manifest.json`;
all candidate hashes matched before this documentation update. The public
planner-step guard is lifted. Normal submission and independent verification
remain pending.

### Independent-verifier evidence follow-up

The first candidate's normal Task World submission gate passed 7,219 tests
with 6 skips (run activity event 8361). The independent verifier requested a
combined required-check failure, revision-time patch, actual successor
execution and final-acceptance proof, with exact candidate, check, snapshot,
runner assignment and replay evidence.

The release regression now drives the passing-verifier/failed-check case,
accepts a horizon-template final invariant patch during revision, dispatches
the successor on the accepted snapshot, waits for the second unit, and obtains
a passing final-gate decision. The sequential reliable-plan integration case
now includes a required-check failure as well as the existing verifier failure
and legacy cases; it accepts an additional patch during the revision, dispatches
the successor, checks exact accepted evaluator records, snapshot and sealed
runner assignments, then completes final acceptance, audit and replay. These
new tests passed independently before being copied into this checkpoint.

Please review the evidence, run the focused and static checks, and request host
qualification for the revised candidate before submitting. Do not claim the
prior host qualification covers the added tests or mark the new candidate's
submission gate passed before it runs.

The revised release and sequential integration tests passed together (4 tests).
Ruff check, Ruff format check, Pyright (0 errors), and the projection boundary
checker also passed on this revision. Host qualification and the submission
quality gate must still run on this revised candidate.

The revised two-horizon and horizon-template tests also assert the accepted
candidate, required check and verifier identities after replay, the relevant
file-state snapshot, and sealed worker/verifier assignment identities. The
reliable-plan case explicitly checks the final-gate decision passed. These
assertions passed independently at the paused checkpoint before host
qualification.

The operator's revised host qualification passed all 8 serial timing cases and
669 other cases, including the nested sandbox test. Four focused cases, Ruff,
formatting, Pyright and the projection boundary checker passed on the same
candidate. All 21 hashes in `/private/tmp/task-world-slice8-qualified-manifest-revision2.json`
matched this worktree before this documentation update. The revised normal
submission gate and independent verification remain pending.
