# Growing-graph revision hardening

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
