# Test and graph performance requirements

| ID | Requirement and acceptance | Evidence | Status / remaining gap |
| --- | --- | --- | --- |
| P1 | The standard Python test command completes in under 60 seconds while retaining its existing tests and outcomes. | Baseline: `uv run --no-sync pytest --durations=40`, 113.95 s pytest / 116.47 s wall; 6,794 passed, 5 skipped, 15 failed due to sandbox restrictions on loopback and process inspection. Final isolated full gate: 6,911 passed, 5 skipped in 176.21 s. Eight workers, 10 logical CPUs, macOS arm64. | Unmet; the final standard suite exceeded 60 s. |
| P2 | The parallel graph qualification command completes in under 120 seconds while retaining every required case, the collection audit, and isolated projection timing assertions. | Baseline: audit and 8 isolated timing cases passed, with 457 parallel cases in 503.58 s. Final isolated full gate: audit and 8 timing cases passed, with 514 parallel cases in 348.66 s. | Unmet; parallel qualification improved but exceeded 120 s. |
| P3 | Speed up production graph routines and test infrastructure without weakening graph semantics, deterministic behavior, or test coverage. | Scoped graph queries, schema validation, snapshots and protected checks were optimized; real-async regressions cover polling and shutdown, and real-process tests cover checkout ownership and recovery. The full gate and independent reviews passed. | Partial; measured microbenchmarks improved, but the two suite targets remain unmet. |
| P4 | The default CI path, including required UI checks, remains intact; all relevant checks pass. | Final isolated `make test` passed in 565.85 s wall; the Python suites, qualification audit, UI lint/typecheck and 516 UI tests passed. Ruff, formatting, Pyright and the full projection-boundary checker passed. | Passed on the final code tree. |

Times are machine-dependent. Record the command, machine context, and observed wall
time so the target and any remaining gap can be assessed without hiding failures.

The baseline sandbox denied local TCP binds and `psutil` process-group
inspection; these are real test requirements, so acceptance must run outside
those restrictions rather than skipping or changing the affected tests.

An unsandboxed post-fix standard run with ten workers and `--dist=loadgroup`
passed 6,813 tests and skipped 5 in 102.71 s (104.56 s wall). It collected
four additional regression cases. It was slower than the earlier eight-worker
dynamic-scheduling comparison, so increasing the worker count is not justified
by this measurement.

The combined tree's eight-worker `--dist=loadgroup` standard run passed 6,826
tests and skipped 5 in 101.88 s (104.01 s wall). Per-test timing was saved as
`/private/tmp/task-world-standard-pass2.xml`; graph decision, lifecycle, and
recovery integration cases account for the largest aggregate durations. The
one-minute requirement remains unmet.

The first post-fix `make test-graph-qualification` passed its audit, all eight
isolated timing cases and all 457 parallel cases. The parallel stage took
487.93 s (the frozen API case 463.09 s), and the entire command took 504.50 s
wall. This is only a modest improvement over the baseline and does not meet P2.

An isolated, profiled plan-amendment run compared the scripted qualification
consumer's 10 ms poll with the production default of 100 ms. Both completed
the same product case. SQLite connections fell from 3,878 to 1,421 and combined
user/system CPU from 48.40 s to 38.03 s; profiled wall time changed from 66.01 s
to 64.47 s. This is diagnostic evidence, not a full-gate acceptance measurement.

Selective graph binding and record queries have passed 582 focused graph
decision/authority cases, strict Pyright and the projection-boundary checker.
The required serial projection closure passed 1,030 cases in 10.03 s,
including timing assertions and replay/immutability coverage. The combined
changes and qualification-fixture reuse still require a fresh full-gate timing
and independent product-path validation.

The first combined graph-gate attempt was stopped after a qualification failure:
`test_persistent_unknown_refuses_exit` observed no calls before its 30 ms wall
deadline under parallel load. The production path refused to claim exit; the
test's repeated-observation assertion needs deterministic timing before the
complete gate can provide acceptance evidence.

After that fix and qualification-evidence sharing, the next complete graph
attempt ran 458 passing cases and one failing recovery case in 369.16 s
parallel (384.69 s total wall). The failure was an empty driver-outcome list
after the durable graph-blocked pause; the event-driven test wait and lifecycle
quiescence race were resolved with explicit test ordering while retaining the
original outcome and API assertions. The recovery test and a new real-consumer
counterexample for the competing cancellation path passed together. This run
is not acceptance evidence; the complete gate must be repeated.

The deadline test now uses an injected clock while retaining the real exact-stop
path, with separate no-time-left and real-hard-timeout cases. Twenty-one focused
unit tests and eight real-process integration tests passed. An independent
product-path proof ran all ten real decision-v1 joined outcomes from a disposable
source checkout in 68.83 s, with exact candidate, cancellation, ownership,
outbox and manifest checks passing. This proof is behavioral evidence, not a
timing of the required graph gate.

The checkpoint fast path now reads authority and checkpoint in one database
statement and skips the tail query only for a validated current checkpoint.
The measured current-checkpoint path went from three SELECTs to one; focused
real-SQLite tests cover a separate-process writer, local dirty checkpoint data,
corruption and rollback, stale tail replay, and integrity-error precedence even
when malformed data is concurrently repaired. The broader event-store,
controller and recovery selection passed 61 tests. A 400-node benchmark saw
median time fall from 0.2658 s to 0.2371 s for 20 reads; full-gate impact and
final independent validation remain pending.

A three-second native sample during the baseline's long tail showed substantial
Pydantic model work and cyclic garbage collection in the busy frozen API worker.
The sample is diagnostic rather than a measured complete-call profile.

An initial real-API concurrent-batch probe failed before completion: two
independent starts selected the same `worktrees/r1` directory. A process-external
worktree-allocation fix and real concurrent-Git regression are in progress.
Independent review also required preserving the original proof that a batch
issued after an unrelated stop can still start; the revised probe will exercise
that separately. The failed run is not timing or acceptance evidence.

A later isolated frozen-probe attempt failed after 130.05 s because the
protected `python -I` subprocess imported the editable installation from the
main checkout while the driver imported a disposable copy; the resulting frozen
task bytes differed. A disposable interpreter environment was verified to load
the same copied source and produce identical task hashes on both sides. This
failed attempt does not demonstrate a valid result or timing. The preflight
joined cases account for approximately 75 s of that run before the frozen
cases begin, so meeting P2 remains unproven.

The common snapshot preparation path now reads the existing HEAD tree directly,
only probing for an unborn HEAD if that read fails. A real disposable-repository
trace of 30 identical captures dropped from 180 to 150 Git processes and from
2.906 s to 2.445 s. The complete snapshot test file passed 39 cases, with one
filesystem-dependent skip; it includes an unborn repository and a missing tree
for an existing HEAD. This microbenchmark does not establish either suite goal.

The signal-consumer shutdown regression selection passed 96 tests in 43.01 s,
including an in-flight pause followed by queued cancellation and FIFO restart
delivery. Independent review identified additional cross-process lock and
worktree crash-recovery edges, which are being corrected before a fresh product
probe and final validation.

The protected frozen check retains the same isolated Python command and full
fixture validation while avoiding imports unrelated to its mechanical file
checks. A 34-case disposable before/after comparison preserved CLI outputs
and exit codes, including input/product changes, symlinks, modes, batch
prefixes and hostile import paths. Median cold invocation fell from 0.939 s to
0.153 s; five final-workspace invocations had a median of 0.162 s. The check
now also refuses a protected script paired with a different installed source.
Thirty-two focused tests and targeted Ruff and Pyright passed. This changes the
protected-source hash, so frozen authorizations issued for earlier source are
expected to be refused as stale. The full qualification timing is still open.

Worktree allocation and preparation now use process-external ownership and
crash-safe pending records. Focused real-process tests cover concurrent
allocation, different temporary-directory settings, a removed checkout,
interrupted record handoffs, symlinked coordination paths, and preservation of
racing writes in quarantine. Thirty-two fast worktree cases and four targeted
offline-`uv`/symlink cases passed; the real frozen-authority crash test passed
before the last hardening, so the integrated product path still needs to run on
the complete tree. An independent review found no remaining concrete data-loss
or authorization defect. Recovery deliberately refuses ambiguous checkout
contents or generated metadata whose proof was interrupted; it preserves such
worktrees but may require intervention.

An independent frozen API product proof on the combined source passed in
280.73 s pytest / 283.89 s wall. It verified identical parent/isolated-child
source and task hashes, all five expected outcomes, concurrent independent
owners, cancellation settlement, adversarial batch stop, fresh admission after
that stop, and refusal after restart. The journal recorded a peak of three
active graph runs. The initial joined preflight took 70.67 s; the sequential
successful cases took 37.21, 49.01, 54.53, 31.72, and 24.49 s respectively,
with short inter-case gaps. This improves on the baseline frozen case's
480.58 s but alone exceeds P2, so the requested graph target is not achieved.
The full `make test` gate, including the final authority regression and UI,
remains required.

The complete `make test` gate on a disposable copy passed: the standard suite
ran 6,907 passed and 5 skipped in 118.83 s; the qualification audit and 8
isolated projection timing tests passed; the parallel qualification ran 512
passed in 343.28 s; and UI lint, typecheck, and 516 UI tests passed. Overall
wall time was 503.83 s. Both requested timing limits remain unmet. The copy
included local unindexed files as tracked files, so an additional projection
boundary check exposed three such test files; their boundary violations are
now corrected with public event and callback behavior. Their 25 focused tests
and the complete checker on a fresh copy containing all local Python files
passed; the full gate predates those test-only edits.

An eight-worker `--dist loadgroup` standard-suite comparison on the same
isolated source took 141.47 s, with 6,906 passed, 5 skipped, and one failure.
The failing amendment-dispatch case hit the real 30 s timeout under parallel
load; it passed alone in 14.95 s. A second `-x` run reproduced the timeout.
The alternate scheduler is not adopted. The case and its underlying graph
work are being profiled rather than raising the timeout or weakening the test.

The plan-authority resolver now reuses a declaration already validated
within the same synchronous resolution call. A real immutable-projection
microbenchmark reduced schema checks from two to one per resolution and took
1.315 s rather than 2.451 s for 200 resolutions. The two observed full-case
times before (16.02 s, 15.09 s) and after (13.86 s, 19.94 s) were too noisy to
establish an end-to-end gain. The prototype passed 239 focused graph cases,
including multiple selected records and malformed mutable declaration
counterexamples. An independent old/new projection comparison and the final
full gate passed; the overall timing effect remains unproven.

The final full `make test` gate passed after all code and test changes: 6,911
standard tests passed with 5 skips in 176.21 s, 8 isolated projection timing
tests passed in 7.41 s, and 514 parallel graph cases passed in 348.66 s. UI
lint, typecheck and 516 tests passed; complete wall time was 565.85 s. The full
projection-boundary checker also passed on a disposable Git snapshot containing
all local Python files, and full Pyright and Ruff checks passed. Both requested
performance targets remain open.
