# Growing-graph revision hardening

## Current status (2026-12-07)

The growing-graph implementation and recovery fixes are on `main` through
`1654073e0`. Task World restarted on that code. The original Slice 1 run
`10636e72` is cancelled, and its checkpoint is retained for reference.
Start new work from `main`. The
[recovery review](../reviews/2026-12-06-run-consistency.md#follow-on-work)
defines the open work on operator recovery and manual review ownership.

## Goal and baseline

Task World already creates planner-built graphs at runtime. The task revision
loop's eight implementation slices have landed, including atomic unit
declaration from planner patches, in-place revision, accepted-evidence release,
and a deterministic two-horizon qualification. New planner-built runs default
to task units; explicit `task_units: false` keeps the legacy path. The Phase 1
live GardenGame gate passed. See [the revision-loop plan](2026-11-29-task-revision-loop.md)
for invariants I1–I7 and the evidence for slices 1–8.

This plan closes the remaining gap between that deterministic evidence and the
original test plan for graphs that grow. It does not assume dynamic graphs need
to be implemented again. Start each slice by checking existing product paths and
tests, then fix an observed defect at its owning boundary if a counterexample
exposes one. Preserve accepted history and unrelated work.

The existing `TaskUnitMachine` drives one fixed three-step routine; it does not
emit planner patches. The original plan also calls for exercising shipped
routines and rewriting a legacy verifier-failure test around observable
behavior. Separate paid model evaluation and a worker channel for contesting
verifier findings are outside this plan unless explicitly requested.

## Invariants and boundaries to preserve

- Check I1–I7 after every accepted or rejected command, including after a graph
  patch, evaluator completion, unit reopen or closure, and replay.
- A patch declares a worker and its candidate-bound verifier and checks in the
  same accepted transaction. A rejected patch cannot partially change nodes,
  edges, bindings, membership, or accepted graph state.
- Every evaluator settles before a failed candidate reopens its existing unit.
  Revisions use the prior candidate snapshot, retain sealed worker and verifier
  assignments, and bind evaluators to the current candidate.
- Successors and run-wide final acceptance and audit wait for relevant units to
  close. They consume the accepted candidate and the exact results for it, not
  evidence from a failed or still-pending revision. Final obligations remain at
  run scope. Non-unit correction and recovery remain available.
- Builder checkpoints, clarification, pause/resume, crash budgets, independent
  verification, legacy mode, and event replay keep their existing contracts.

## Slice 1: stateful growing-graph proof

Extend or complement the current Hypothesis state machine with a bounded,
reproducible machine that creates planner-built task units through the real
patch command and production projection. Use actual horizon-template operations
and cover the reliable-plan decision patch boundary as feasible through real
commands; do not simulate acceptance by directly inserting projected state.

Generate accepted and rejected patches while units are planned, submitted,
revising, and closed, with more than one unit and with successor edges accepted
before, during, and after a revision. Interleave worker submission, passing and
failing verifier/check results, pending evaluator siblings, closure, and
exhaustion where applicable. Check I1–I7 after every command. Assert graph
integrity on rejection and exact accepted candidate, evaluator, binding,
snapshot, and sealed assignment identity where each is present. Replay the
recorded event history and compare the corresponding live graph state.

Make coverage observable: deterministic examples or explicitly checked
state-machine events must prove the generated run can actually accept a unit
patch, reject an invalid patch, reopen a unit, and close a later candidate.
Keep the test bounded, shrinkable, deterministic under a reported seed, marked
`graph_qualification`, and independent of model credentials. Add a meaningful
negative control for an invariant or a documented before-fix counterexample;
do not count a passing test that never exercises the generated transition as
proof. Use real objects and injected collaborators, never mocks.

Inventory the shipped routines against this harness. Exercise applicable
routine shapes without silently omitting incompatible configurations; record
the routine, its disposition, and any separate follow-up needed. Do not weaken
admission or change a routine merely to make it fit the harness.

**Exit:** focused tests pass; the invariant oracle runs on graphs that grow;
accepted and rejected patch, revision, closure, and replay coverage is
demonstrated; the routine inventory and any product defects are recorded. Run
the graph qualification gate, Ruff, Pyright, and projection-boundary check on
the final candidate. If the projection shape or reducer changes, also run the
immutable-projection closure specified in `AGENTS.md`. Keep slow/model tests
out of the deterministic gate.

## Slice 2: product-path counterexamples

Audit the existing Slice 6–8 tests against the boundary matrix above before
adding cases. Fill any genuine gaps through the production controller,
dispatcher, and event store using real Git/SQLite and scripted runners. At least
one reliable-plan run must create a unit, fail one candidate, revise the same
worker and evaluators, accept a later candidate, run a successor, and complete
run-wide acceptance and audit without creating a unit-failure corrective work
region. Check live readback and replay, including candidate, result, snapshot,
and assignment identity. Exercise mixed non-unit recovery separately.

Rewrite `test_graph_runner_verifier_fail_needs_revision` to express the intended
observable outcome while preserving the legacy-path recovery contract. Add a
red counterexample before any production fix; a scripted test is infrastructure
evidence and does not claim model reliability.

**Exit:** the requested end-to-end behavior and legacy recovery are observed
through their actual owning boundaries, new deterministic cases are in
`graph_qualification`, and the focused and required graph gates pass.

## Slice 3: closure and qualification

Reconcile the routine inventory, stateful coverage, product-path evidence, and
any defects uncovered by the first two slices. Record exact commands, results,
source revision, limitations, and outstanding work in this plan and the
revision-loop plan. Verify the combined tree independently and run the required
normal and graph qualification gates; do not bypass or suppress failing checks.
Keep paid model calls separate and opt-in. The work is complete only when the
plan's claimed behaviors have traceable evidence or a clearly identified open
item.

### Slice 1 work in progress

The candidate currently adds a bounded, deterministic Hypothesis machine for
planner patch acceptance and rejection, checking the existing unit oracle and
projection replay after each patch. It does not yet drive evaluator outcomes,
revision, closure, successor edges, or sealed assignment identity; it is not
Slice 1 qualification evidence. The checkpoint's deterministic example also
checks acceptance, rejection, and replay.

On this incomplete candidate, `uv run pytest -q tests/unit/test_graph_planner_task_units.py -k 'growing_patch_machine or planner_patch_runs_unit_oracle'` passed (2 tests), and
`uv run ruff check tests/unit/test_graph_planner_task_units.py` passed. Routine
inventory, negative control, focused regression suite, Pyright, projection
boundary check, graph qualification gate, submission gate, and independent
verification remain outstanding. No paid model evaluation was run. Slices 2
and 3 remain open.

Continuation: the growing-patch machine now also schedules and delivers leased
nodes with generated pass/fail outcomes. `uv run pytest -q
 tests/unit/test_graph_planner_task_units.py -k growing_patch_machine` passed
(1 test); targeted Ruff and Pyright on that file passed. This does not establish
that revision or closure was reached. `make test-graph-qualification` was
interrupted during collection and has no result; it must be rerun to completion
on the final candidate. The outstanding work listed above remains open.

Continuation: the invariant oracle now rechecks topology on each command rather
than only on the first unit, and the growing machine supplies a scheduler base
snapshot. `uv run pytest -q tests/unit/test_graph_planner_task_units.py
 tests/unit/test_graph_task_units.py` passed (111 tests; started before those
last edits). `uv run pytest -q -n 0 tests/unit/test_graph_planner_task_units.py
 -k growing_patch_machine` passed (1 test) after the edits.

An exploratory deterministic drive exposed an unresolved harness limitation:
when a planner-created verifier is delivered, `member_delivery_payload` calls
`_requirement_id` for the planner worker and raises `StopIteration`; the
horizon patch fixture does not bind a requirement to that worker. The machine's
short generated run does not prove planner-unit revision or closure. The
fixture must be extended with valid requirement evidence and then driven through
revision and closure before Slice 1 can be claimed. All other previously listed
qualification and inventory work remains outstanding. No model evaluation was
run; slices 2 and 3 remain open.

Continuation: the harness now uses a verifier's accepted requirement binding;
the growing patch fixture binds the existing routine requirement to the new
worker and verifier. `test_growing_patch_machine_reopens_and_closes_after_check_failure`
observes a passing verifier while its check sibling is pending, a failing check,
revision 2, and subsequent closure; it also accepts and rejects patches and
checks replay. `uv run pytest -q -n 0 tests/unit/test_graph_planner_task_units.py
tests/unit/test_graph_task_units.py` passed (112 tests). `uv run ruff check .`,
`uv run pyright` (0 errors), and `uv run python
scripts/check_graph_projection_boundaries.py` passed. The earlier missing
requirement binding is resolved for this fixture; broader patch timing,
identity, successor and routine-shape qualification remain outstanding.
A loader scan found `routines/per-model-yaml/routine.yaml` invalid due to
duplicate step IDs. This is not a completed routine inventory or evidence of
harness compatibility. The negative control and full final gates remain open.
No paid model evaluation was run; slices 2 and 3 remain open.

`make test-graph-qualification` completed: serial performance stage 8 passed;
parallel stage 671 passed, 1 failed in 477.33 seconds. The failure is
`tests/integration/test_graph_submission_quality_gate.py::test_reused_gate_dependencies_run_isolated_python_against_exact_snapshot`:
`sandbox-exec: sandbox_apply: Operation not permitted` (exit 71) in the managed
runner. An operator host run is required; no test was skipped or weakened. The
exact tested source hashes (SHA-256) are `c949a67ef7e920113a9401fdd07c1ecb05ffb1288732e90b74cf25bc56fc27df` for
`tests/unit/graph_task_unit_harness.py` and
`91aed112c7086a2e1da26d4c39c5cbaf626b8f1a7a4302a0c3117b5c0888a5c9` for
`tests/unit/test_graph_planner_task_units.py`. This host blocker does not resolve
the other outstanding Slice 1 work recorded above.

### Slice 1 continuation (2026-12-05, candidate)

The growing-patch machine now applies horizon-template changes through the
real command boundary, runs I1–I7 and compares full projection replay after
every command, and compares node payloads, states, edges, bindings, records,
file-state authority, units, and leases across rejected patches. A deterministic
witness adds successor planners before and during revision and after closure;
all bind the accepted candidate's verifier report, while a late edge from a
submitted evaluator is refused. Each successor remains unleasable while the
unit is open and is leased on the accepted snapshot after closure. It also
covers an unrelated patch while an evaluator is pending, a passed verifier
followed by a failed required check,
and the same worker's revision from the previous candidate snapshot. A second
witness exhausts the revision budget and settles escalation. The oracle checks
the revision opener against the previous candidate's snapshot and covers
wildcard sources of final-check edges. Synthetic illegal node, wrong-snapshot,
and wildcard-edge data are used only as oracle negative controls; none is
accepted into the graph.

The routine inventory enumerates disk candidates instead of relying only on
routine discovery. The parameterized test seeds each admitted routine, accepts
and rejects a real horizon patch, checks invariants and replay, and executes
one scheduling tick. This exercises the routine graph shapes, not every
routine's complete workflow or model behavior. Dispositions:

- Active fixed routines exercised: `UI-QA`, `agent-runners2`,
  `comparison-feature-single-agent`, `conditional-steps`, `demo-task`,
  `event-log-durability`, `event-source`, `feature-vts`, `gap-analyzer`,
  `graph-kernel-slice`, `mcp-ops-c`, `module-consolidation`,
  `module-consolidation-3`, `orchestrated-expansion`,
  `planning-routine-improvements`, `quick-change`, `routine-improvements`,
  `single-queue`, `single-queue-2`, and `temporal-alignment`.
- `dynamic-graph-feature` is admitted with its initial planner and no initial
  units; the test accepts the unit patch and runs a scheduling tick.
- Active `per-model-yaml` is currently refused by the loader because its
  expanded step IDs are not unique. Repair of that routine is a separate
  follow-up, not a condition fabricated to fit the harness.
- The two archived `idea-to-plan` variants are not in active discovery and are
  refused by graph admission because their legacy transitions are unsupported.
  Their migration, if ever requested, is a separate follow-up.

This inventory exposed a scheduler performance defect. On the shipped
`agent-runners2` routine plus one accepted horizon patch, a single real
`schedule_tick` exceeded the default 30-second test limit and took 67.121s in
an unprofiled standalone reproduction. Profiling found 3,595 complete edge
view reconstructions inside the unit-dependency loop. The scheduler now builds
one per-command unit view and incoming-edge index from its immutable projection.
With `PYTHONHASHSEED=0`, the same deterministic tick took 43.465s before and
0.266s after; its complete 145-event sequence matched byte-for-byte (SHA-256
`201224622a68f8536ea137649d3eb23c6771a19e1e8961a7f8b6050bda752dc6`).
No projection schema or reducer changed.

Focused candidate command: `uv run pytest -q -n 0
 tests/unit/test_graph_planner_task_units.py -k 'growing or invariant_oracle_rejects or shipped_routine_shapes'`
passed 29 tests (84 deselected) before the later oracle and lease additions.
The planner-unit, task-unit and scheduler suites passed 143 tests before those
additions. With the in-progress Slice 2 projection fix applied, 15 focused
growing-graph and oracle tests passed after those additions. The combined graph
qualification, normal gate, independent review, and sealed-assignment
decision-path proof remain to be run on the final combined tree; this candidate
does not claim final slice closure.

### Combined implementation and evidence (2026-12-05)

The candidate is based on `213b33007636d73e8579b2c1fd7d5f0e2dd6a616`.
The earlier continuation is retained as history; the combined candidate also
changes projection reducers, so the immutable-projection closure applies.

| Requirement | Product or command-path evidence | Regression evidence and status |
|---|---|---|
| Growing patches and I1–I7 | `GrowingPatchMachine` uses accepted and rejected real horizon patches and checks replay after commands. Deterministic witnesses cover revision, exhaustion and actual successor leases before and after closure. | The routine inventory above exercises admission, a patch and one tick for each admitted shape; it does not run every routine to completion. The final graph qualification passed. |
| In-place decision-unit revision | `test_decision_unit_revision_releases_successor_with_accepted_evidence` drives the API, controller, driver and dispatcher with real Git/SQLite and scripted runners, checks live readback and replay, and verifies assignment and accepted-evidence identity. | Passed on the combined candidate. Scripted runners establish infrastructure behavior, not model reliability. |
| Legacy and mixed recovery | `test_graph_runner_verifier_fail_needs_revision` observes legacy recovery planner dispatch. `test_decision_v1_mixed_unit_and_run_wide_recovery` drives a failed run-wide obligation and corrective work through the joined product path. | The three product-path tests passed together after the evaluator snapshot fix in 85.09s. |
| Candidate and evaluator identity | Real-command cases exercise multiple evaluators, an operator-accepted candidate, distinct logical and record IDs, a cross-namespace ID collision, and corrective-region replay. | The final focused scheduler, identity and recovery suite passed 163 tests; six legacy cases passed independent review. |
| Run-wide correction evidence | A run-wide failure must identify the exact report, candidate and uncompromised file-state snapshot. The selector retains task-unit acceptance and supports legacy regions. | An independent real-command review confirmed that logical-ID and record-ID audit corrections lease the cited newer snapshot, not an older rejected tree. Focused tests cover stale, foreign, ambiguous and compromised evidence, audit and final-check failures. |
| Final qualification | The plan requires the normal and graph qualification gates, Ruff, Pyright, projection boundaries and the immutable-projection closure. | After the evaluator, partial-receipt and cancellation fixes, all gates passed: 7,412 Python tests, 875 graph qualification tests, 522 UI tests and 1,102 projection-closure tests. Earlier failures and limitations are retained below. |
| Task World routine | Isolated run `01fd8f52-dc53-428b-afb8-899bd2f922a7` used the selected Codex Server and produced the mixed-correction evidence fix. A separate final-review routine independently inspected the combined candidate and found the later evaluator snapshot defect. | The first run remains manually paused with its checkpoint retained. Review run `b6cf65b1-1149-4416-9373-752666a89f96` completed with A grades after recording that finding; it examined the candidate before the later fix. Its [historical review](../growing-graph-final-review/review.md) is preserved. |

The fixes preserve unit acceptance when a run-wide audit fails, wait for all
unit evaluators and retain a failing sibling's outcome, and use exact candidate
record identity when resolving reports and corrective recovery. A final-audit
or final-check correction may use an accepted snapshot only when authenticated
recovery evidence identifies that exact safe tree. Operator
acceptance exposes the selected snapshot while retaining the failed report.

In an accepted legacy audit graph, two regions could reuse a logical candidate
ID and a correction could lease the older region's rejected tree. A separate
accepted audit naming the current candidate by record ID was deferred. Both
now select the exact audited tree when the bound audit, passing check,
corrective gap, candidate and safe file-state evidence agree. An ambiguous
ordinary rejected-candidate lookup defers. The unstamped generic-legacy
fallback is qualified for final audits; generic unstamped final-check recovery
has not been separately demonstrated. Final-check fixtures use stamped lineage.
The stamped resolver's behavior with cross-region ID reuse or a record-ID
alias also remains unproved through an accepted reliable-plan command path.

After the callback fix, the following product-path command passed three tests
in 99.38s:

```bash
uv run --no-sync pytest --run-slow --run-e2e -q -n 0 --timeout=180 \
  tests/integration/test_graph_decision_unit_product_path.py::test_decision_unit_revision_releases_successor_with_accepted_evidence \
  tests/integration/test_graph_sequential_product_path.py::test_decision_v1_mixed_unit_and_run_wide_recovery \
  tests/integration/test_graph_runner_e2e.py::test_graph_runner_verifier_fail_needs_revision
```

The immutable-projection closure from `AGENTS.md` passed 1,102 tests in 10.86s
after the callback fix. The earlier selector candidate passed `uv run --no-sync ruff check .`, `uv run --no-sync
ruff format --check .`, `uv run --no-sync pyright` (0 errors), `uv run --no-sync
python scripts/check_graph_projection_boundaries.py`, and `git diff --check`.
The subsequent host `make test` failed
`test_new_worker_candidate_record_does_not_inherit_reused_logical_id_report`:
an alias for a new candidate also named an older record, but the callback
accepted it. The run ended with 1 failed, 7,392 passed and 5 skipped in
227.94s; graph qualification and UI checks did not run. That failure is not
passing final-gate evidence. The callback now rejects an alias that also names
an unbound older candidate record; the existing API regression and the focused
identity/recovery suite passed after the change.

The next host `make test` passed the normal Python suite (7,393 passed, 5
skipped in 217.65s) and serial graph performance tests (8 passed). Parallel
graph qualification then failed the mixed-recovery case (844 passed, 1 failed
in 465.77s), so the UI stage did not run. Its event journal shows the scripted
test planner selected `e321` from the generated run UUID as if it were an
evidence alias. The real decision boundary rejected that unknown alias and the
run stopped. The fixture now selects aliases from the offered decision packet;
real-prompt `e321`, `s321` and `o321` collision regressions passed, and the
mixed-recovery product case passed again in 51.07s. A fresh independent review
confirmed the offered aliases. That failed run did not satisfy the gate.

An earlier host `make test` passed: the normal Python stage had 7,393 passed and
5 skipped in 216.75s; graph qualification had 8 serial timing tests and 847
other tests passed (the latter in 472.10s); UI lint and type checking passed,
and Vitest passed 70 files / 522 tests. On that candidate `uv run --no-sync
ruff check .`, `uv run --no-sync ruff format --check .`, `uv run --no-sync
pyright` (0 errors), `uv run --no-sync python
scripts/check_graph_projection_boundaries.py`, and `git diff --check` passed.

The projection closure command was:

```bash
uv run --no-sync pytest --run-slow -n 0 \
  tests/unit/test_graph_projection_behavior.py \
  tests/unit/test_graph_projection_flexible_json.py \
  tests/unit/test_graph_projection_replay_equivalence.py \
  tests/unit/test_graph_projection_immutability.py \
  tests/unit/test_graph_projection_queries.py \
  tests/unit/test_graph_projection_duplicate_ids.py \
  tests/unit/test_graph_projection_codec.py \
  tests/unit/test_graph_projection_integrity.py \
  tests/unit/test_graph_projection_boundaries.py \
  tests/unit/test_graph_projection_performance.py
```

The active `per-model-yaml` duplicate-ID configuration and archived unsupported
transition configurations remain the separately identified inventory
exceptions above. A real Git probe of one crossing-unit closure order preserved
both units' files in the finalized tree; it is not a proof of every possible
interleaving. No separate paid model evaluation was run.

### Task World verifier counterexample

After the passing gate above, the isolated Task World verifier and an
independent real-command probe found another legacy identity defect: when
regions reuse a logical candidate ID, a verifier bound to the newer candidate
record can be leased on the older rejected candidate's snapshot. A check
can take the same wrong fallback when its file-state lacks full Git metadata.
The previous candidate-under-test lookup discarded the exact bound record
identity and picked the first logical-ID match. The selector now resolves the
exact bound record and its safe file-state receipts. It accepts multiple
receipts only when their snapshot and available Git authority agree; conflicting
or compromised evidence defers. Real-command verifier and check lease cases
pass in both region orders, and the focused suites passed 347 tests plus 76
independently reviewed cases. These lease witnesses use synthetic snapshots;
separate planner-revision integrations exercise real Git and check execution
with unique IDs.

After this fix, the three joined revision, mixed-recovery and legacy-recovery
product paths passed together in 85.09s. The ten-file immutable-projection
closure command above passed 1,102 tests in 10.35s. That host `make test`
passed the normal Python suite (7,404 passed, 5 skipped in 157.94s), graph
qualification (8 serial timing tests and 858 other tests passed; the latter
in 370.74s), and UI lint, type checking and Vitest (70 files / 522 tests).
`uv run --no-sync ruff check .`, `uv run --no-sync ruff format --check .`,
`uv run --no-sync pyright` (0 errors), `uv run --no-sync python
scripts/check_graph_projection_boundaries.py`, and `git diff --check` passed.
The Task World review was completed against the earlier candidate and surfaced
this defect; the later fix was validated independently and by the gates above.

### Partial Git receipt compatibility

Final independent reconciliation found an accepted legacy history in which two
file-state receipts cite the same snapshot and matching commit, but only one
has complete Git metadata. The previous evaluator selector treated missing
optional fields as a conflict and deferred both verifier and check. The fix
compares supplied ref, commit and tree values field by field, still rejects
actual conflicts and requires a fully stamped receipt for check isolation. The
real-command witness and 17 independently reviewed receipt cases passed; the
wider focused suite passed 221 tests. These witnesses use synthetic snapshot
records. Later gate results and the cancellation fix are recorded below.

The first full gate after the partial-receipt fix passed the normal Python
suite (7,412 passed, 5 skipped) and eight graph timing tests, but parallel
graph qualification failed `test_evaluation_timely_submit_cannot_finalize_after_turn_expiry`
(865 passed, 1 failed): it timed out with a SQLite write-lock /
`ConcurrencyConflictError` while recording an agent error. The UI stage did not
run. One isolated rerun and ten further serial repetitions of that exact test
passed, as did all 11 graph-driver qualification cases with eight workers and
the unchanged timeout. The unchanged full gate then failed the same test again
with the same SQLite lock (865 other graph cases passed). Neither failed full
run is passing gate evidence. A traced full qualification run passed without
capturing the lock owner. Separately, a controlled real graph-driver and SQLite
probe reproduced a session ownership defect: cancellation could allow a command
owner to proceed while its writer was still rolling back. Session exit now
joins rollback through repeated cancellation and then propagates cancellation.
The real-driver regression and 40 independent deadline, process-ownership and
budget tests passed. The probe matches the failure class but has not established
that it was the exact interleaving in the two failed gates.

The final host `make test` after the teardown fix passed: normal Python had
7,412 passed and 5 skipped in 150.28s; graph qualification had 8 serial timing
tests and 867 other cases passed (the latter in 365.92s); UI lint and type
checking passed, and Vitest passed 70 files / 522 tests. The projection closure
command above passed 1,102 tests in 10.28s. `uv run --no-sync ruff check .`,
`uv run --no-sync ruff format --check .`, `uv run --no-sync pyright` (0 errors),
`uv run --no-sync python scripts/check_graph_projection_boundaries.py` and
`git diff --check` also passed. The observed prior SQLite lock owner remains
unidentified; the newly proven cancellation ownership race was fixed and the
unchanged gate subsequently passed.
