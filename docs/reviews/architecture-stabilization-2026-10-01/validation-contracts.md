# Independent architecture stabilization validation

Fresh validator, 2026-10-01. Scope: S1–S4 in the attached
`architecture-recovery-followthrough/task-world` checkout. Read-only production
and test review; the sole checkout write is this evidence note. No live database,
paid model, migration, Git mutation, mocks, or broad implementation change.
Root owns the combined repository gates and the requirements ledger.

## Verdicts

| Row | Verdict | Product evidence |
| --- | --- | --- |
| S1 | PASS | Actual accepted semantic callback creates exact downstream verifier binding. Fresh controller/SQLite readback, unrelated-worker patch admission and final-gate evaluation agree for inline and controller-validated references. Expanded independent reference/key/id controls preserve the policy. Production pass/fail plan-verification control preserves first effectful-lease admission; correction runtime and amendment/exact-binding regressions pass. |
| S2 | PASS | Compiler batch macro is accepted by the controller and persisted in SQLite. Instructions survive controller checkpoint, cold event replay, otherwise valid stale-fingerprint checkpoint repair, repaired checkpoint reload, actual durable dispatch assembly and the executor's final execution prompt exactly once. All event/model fields have explicit disjoint exhaustive disposition in four modes. |
| S3 | PASS | Real driver/outbox and actual GET run route preserve missing-Agent and factory causes with zero execute starts, one dispatch attempt, no death/recovery-retry events, revoked lease and nonretryable dispatch record. Transient DB delivery retries once before the same terminal disposition. Fresh executor redelivery is inert. Started execution error/restart recovery controls continue to pass. |
| S4 | PASS | Existing real consumer races preserve accepted pause/cancel between continuation evidence and graph append. An additional independent probe commits accepted typed stop facts immediately before BEGIN IMMEDIATE, after command planning, with graph head unchanged; both reject automatic resume. Required-effect insertion at the same phase blocks completion without changing graph head. |

No remaining functional correction identified within this pass. These verdicts
cover deterministic production infrastructure and scripted collaborators, not
paid-model reasoning or reliability.

## Independent product-path observations

A disposable standalone probe reran all three dispatch cases through
`GraphRunDriver` and `GET /api/runs/{id}`. Deleted Agent and invalid factory
returned with public status `stopping`, preserving respectively
`Agent not found: <deleted id>` and
`Agent runner 'scripted' configuration error: durable runner configuration invalid`.
Dispatch rows completed with attempts **1, 1, 2** for missing binding, factory
contract, and transient transport followed by factory contract. Each had zero
execute starts, no `agent_died` or runtime retry, and verified canonical replay
and fresh-executor redelivery. The transient outbox retained its original
transport error as historical delivery evidence while public readback showed
the configuration cause.

After the accepted dispatch failure, the independent probe appended a new ready
fact for the same node through the canonical event store. A fresh lifecycle
read and actual GET route both returned `last_error: null`. This validates
public cause supersession at the read boundary; it does not authorize or claim
an automatic repair/rebinding policy. Original failed nodes that have not been
superseded remain causal.

An expanded standalone plan probe exercised accepted callbacks for selected
`implementation_plan` with **key inline, key reference and id inline**, unrelated
`benchmark_observations` reference, and unbound same-role reference. Selected
plans produced batch-1 and rejected ordinary write admission with
`implementation against a declared batch plan must use effectful_batch semantics`;
the gate also reported `final_gate_batch_contract_mismatch`. Key inline/reference
gate blockers were identical. Both unrelated/unbound referenced artifacts were
accepted and controller-validated, retained ordinary admission, and added no
plan contract blocker. Selection exists before successful plan verification,
so a pending verification cannot remove the declared write restriction.

A separate stop-race probe used real file SQLite and typed
`GraphLifecycleObligationAccepted` plus `SignalProcessed` facts, inserted in one
external SQLite transaction just before the controller acquired its write lock.
Both pause and cancel left graph head **22** unchanged and rejected automatic
resume with **newer lifecycle stop is pending**. This is later than the existing
consumer evidence barrier and verifies the committing transaction's guard.
The checked-in required-effect race similarly inserts pending runner recovery
at BEGIN IMMEDIATE and proves unchanged graph position with completion denied.

## Source review and fixture legitimacy

Plan authority requires the exact accepted declaration, implementation-plan
role and independent plan-verifier binding; compatible historical nondecision
reports are exact candidate/evaluated-record fallback only when no binding is
present. Existing binding wins. Invalid selected reference declaration evidence
blocks worker admission and final-gate acceptance; it cannot become absent
plan authority. Shared batch identity parsing covers key/batch_id/id/string.
Generic lineage preserves exact declared source and schema ID while permitting
a legitimately amended schema version and requirements. Downstream effectful
and correction construction retain exact passing verification requirements.

Correction fixture repairs add their missing actual CandidateRecord, effectful
worker/batch identity and sealed root carrier copied from the existing reliable
fixture. They retain the production correction classifier and original positive
and negative assertions. Final-gate fixture repairs add accepted declaration and
exact verifier selection; they preserve rejection of unrelated globally tagged
reports and stale candidate acceptance. The no-close-capability test now checks
complete exact causal FailureRecord, no starts/baselines/recovery/death, failed
node, revoked lease and visible cause rather than the obsolete death event.
These strengthen the represented production facts and acceptance criteria.

The dispatch-cause SQL returns at most one 512-character value. Its aggregate
and position indexes scope history to this run, but correlated JSON predicates
can scan historical candidate and node-state facts. Query work is **not proven
constant** and no performance claim follows from bounded output. No measured
material regression was identified in the exercised runs.

## Regression commands and results

All Python commands used
`UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline`.
All tests used foreground execution, `-n 0`,
`-o cache_dir=/private/tmp/task-world-architecture-pytest-cache`,
`--show-capture=no --tb=short`.

- Retention integration/disposition, controller transactions, clarification
  continuation, dispatch disposition and pure dispatch guards: **52 passed**.
- Started-runner exception, managed transport failure and missing-builder restart
  probes with `--run-e2e`: **3 passed**. Startup dead-lease differentiation with
  `--run-slow`: **1 passed**.
- Ten-file S1 authority/controller/decision/correction/constructor/semantics
  run: initially **279 passed, 5 failed, 9 deselected**. Three failures were the
  incomplete correction fixtures above. Two were sandbox-denied localhost
  sockets. Exact repaired correction suite/runtime rerun: **15 passed**; exact
  socket cases rerun with authorized escalation: **2 passed**. No failure was
  suppressed or removed.
- Exact bound-earlier-plan, invalid selected-reference and schema-version
  amendment cases: **3 passed**.
- Real production reliable-plan controller first effectful-lease pass/fail
  control with `--run-slow --run-e2e`: **1 passed**.
- Repaired final-gate unbound-report and stale-candidate negative cases:
  **2 passed**.
- Updated no-close-capability preflight acceptance: **1 passed**.

The standalone disposable probe sources are
`/private/tmp/task-world-validator-contracts.py`,
`/private/tmp/task-world-validator-stop-race.py` and
`/private/tmp/task-world-validator-plan.py`; they only read this checkout and
create disposable state. Their observations are recorded above rather than
claiming a permanent executable artifact. Root's final default, qualification,
projection timing and static gate results remain separate ledger evidence.

## Qualification follow-up — scenario 8

The first full qualification run subsequently exposed three failures in the
legacy all-ten/API controls, all at scenario 8's missing batch-verification
assertion. This extends the initial S1 verdict with its qualification boundary.
The fixture already had an accepted ordered-plan declaration, but its only
artifact binding was to the effectful worker. It omitted the independent
plan-verification selection now required by the repaired product policy.
The observed absence of semantic batch blockers was therefore correct for
that incomplete scenario; weakening the blocker assertions would hide its gap.

The scoped fixture repair adds a schema-matching independent plan verifier,
required exact artifact and routine-requirement inputs, and a required exact
passing report edge to the worker. The static requirement binding uses the
compiler's canonical seed shape. Dynamic artifact and report bindings come
from actual leased callbacks. The routine requirement retains grade-A in the
plan, batch and independent audit reports. All original missing-batch,
missing-audit, task-region acceptance and final-passed assertions remain.

A first independent public runner probe found the new static requirement input
was unbound (`missing_required_input:requirement_1`); this was returned to the
builder, repaired without removing the required input, and reprobed only after
final readiness. Final command:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline python /private/tmp/task-world-validator-scenario8.py
```

**PASS**, run `reliable-plan-s8-95c6ecc8`, through
`ReliablePlanProductPathRunner.execute` with disposable file SQLite. Independent
fresh-session inspection also asserts:

- `accepted_declared_batch_ids == {batch-1}`.
- Exact verifier artifact binding `accepted-plan`, required requirement binding
  `req-incident`, and worker passing-report binding `verification-plan`.
- Plan report candidate `accepted-plan`, evaluated IDs exactly the plan and
  requirement, and outcome passed.
- Requirement source `routine`; persisted plan/batch/audit reports each grade
  `REQ-incident` as `grade-A`.
- Persisted completion sequence includes
  `missing_declared_batch_verification`; then
  `missing_final_independent_audit` with the batch blocker absent; then
  `{status: passed, blockers: []}`.

S1–S4 independent verdicts remain **PASS** after this correction. No validator
test or probe remains running. Root's final full qualification rerun supplies
the actual public API closure, avoiding redundant all-ten execution here:
`test_product_path_runner_is_the_only_all_ten_one_horizon_gate`,
`test_public_qualification_api_keeps_legacy_default`, and
`test_run_api_consumes_server_qualification_once_and_rejects_forgery`.
Those exact tests prove the all-ten receipt, `POST /api/runs/reliable-plan-qualification`
returning 201 with legacy identity, and `POST /api/runs` accepting the valid grant
once while rejecting runner mismatch/reuse/forged server authority. Their final
combined result is root-owned gate evidence, not an independently duplicated
claim in this note.
