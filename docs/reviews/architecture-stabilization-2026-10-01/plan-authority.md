# S1 — explicit implementation-plan authority

## Recovered contract

Policy follows accepted declarations and explicit independent selection. An artifact must be accepted under its exact accepted declaration, and both declaration and artifact must declare `implementation_plan`. A plan-verification verifier selects one exact `semantic_artifact` through its required input edge and canonical binding; that edge must identify the actual producer and accept the record. Its declared schema must match. Pending or failed verification still declares the write contract: the passing verdict is a separate prerequisite for effectful execution, and failed-plan correction must remain possible.

Historical non-decision macro contracts also permit a typed plan-verification report to select its exact `candidate_id` when that candidate is in `evaluated_record_ids` and there is no semantic-artifact binding. A verifier selecting multiple historical candidates is ambiguous and confers no incidental plan authority. An existing binding always takes precedence over citations; decision-v1 never uses report-only fallback. This retains the existing `_accepted_plan_and_verifier` historical contract while preserving the stricter `verification_report_directly_binds_candidate` decision contract.

Run policy retains explicitly selected plan lineages. It does not choose the last record or delete prior batch obligations on the basis of record order. Superseding records must preserve their exact accepted source-plan link and schema identity; exact accepted declaration chains permit schema-version amendments. Specific decision compilers continue to enforce frozen requirements and accepted-prefix preservation. Downstream macro and correction compilation use their exact consumer-bound plan; unique historical selection is only a fallback when that binding is absent. The source-backed owners are `batch_decision.resolve_batch_decision_context`, `correction_decision._resolve_plan_repair_context`, `macros._accepted_plan_and_verifier`, and the existing amendment validators.

## Changes

- `semantic_applicability.py` resolves selected plans and retains selected-but-invalid content/lineage errors. Unrelated roles, undeclared roles, unbound same-role records and second unselected records from the same producer confer no plan authority.
- `semantic_artifacts.py` provides one content query for inline JSON and canonical controller validation evidence, plus one ordered identity parser for `key`, `batch_id`, historical `id`, and historical string batches. Schema validation remains exact; aliases work only where the declared schema accepts them.
- `commands/final_gate_policy.py` uses that same batch contract. Invalid selected reference evidence produces `invalid_declared_plan_authority`, not an empty contract.
- `reliable_plan_policy.py`, `macros.py`, `reliable_plan_horizon.py`, `reliable_plan_amendment.py`, `batch_decision.py`, and `correction_decision.py` retain exact consumer selection, reference content and accepted amendment/correction relationships. No declaration migration or new verified-only rule was added.
- New qualification regressions live in `tests/unit/test_plan_authority.py` and `tests/integration/test_plan_authority_controller.py`. Root exports the final-gate query through the graph public API.

The global query validates selected JSON against accepted schemas on each call. Multiple consumers can repeat that validation; no performance conclusion is claimed here. A future optimization must preserve declaration/content/lineage validation and avoid mutable caches.

## Red and green evidence

All commands ran in `/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world`, with `UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline`. Tests ran in the foreground against disposable state, with no mocks, paid model, or live database mutation.

Baseline before production edits:

```sh
pytest -n 0 tests/unit/test_reliable_plan_execution_semantics.py tests/unit/test_rejected_plan_correction_decision.py tests/unit/test_successor_amendment_decision.py tests/integration/test_reliable_plan_execution_contract.py -q
```

Result: **96 passed, 1 slow deselected**. The sandbox emitted a pytest cache-write warning; later focused runs used `-p no:cacheprovider`.

Behavioral red after valid fixture construction, before production edits:

```sh
pytest -n 0 tests/unit/test_plan_authority.py -q --tb=short -p no:cacheprovider
```

Result: **10 failed, 2 passed**. Failures asserted corrected behavior: unrelated/undeclared/unselected content must confer no authority; selected references must match inline batches; historical `id` must affect final-gate policy consistently; `key` must use the same parser; a second unselected record must not expand the contract. Initial fixture schema errors were corrected before this behavioral red and are not counted as defect evidence.

Combined implementation and controller green:

```sh
pytest -n 0 tests/unit/test_plan_authority.py tests/unit/test_reliable_plan_execution_semantics.py tests/unit/test_rejected_plan_correction_decision.py tests/unit/test_successor_amendment_decision.py tests/integration/test_reliable_plan_execution_contract.py tests/integration/test_plan_authority_controller.py -q --tb=short -p no:cacheprovider
```

Result at that point: **112 passed, 1 slow deselected**. The two subsequently added unit controls (invalid reference declaration and accepted versioned schema amendment) also passed in the next focused run.

Broader checks exposed old synthetic correction/final-gate fixtures that had depended on `key` being ignored or on a plan artifact being authoritative without declaration/selection. Their expected successful correction or stale/unbound rejection assertions were retained. Fixture facts now include the exact declaration and verifier binding, sealed correction carrier, failed CandidateRecord and actual effectful producer. The strict existing correction classifier was not weakened.

Final controls:

```sh
pytest -n 0 tests/unit/test_gap_correction_decision.py -q --tb=short -p no:cacheprovider
pytest -n 0 tests/integration/test_graph_decision_runtime.py::test_rejected_batch_dispatches_a_bounded_correction_decision -q --tb=short -p no:cacheprovider
pytest -n 0 tests/unit/test_graph_commands.py::test_evaluate_final_gate_rejects_unbound_globally_tagged_semantic_reports tests/unit/test_graph_commands.py::test_final_gate_excludes_stale_acceptance_after_distinct_corrected_candidate -q --tb=short -p no:cacheprovider
```

Results: **14 passed**, **1 passed**, **2 passed** respectively. The final focused S1 control run, including the correction fixtures and the declaration/reference amendment controls, passed **128 tests**. The runtime control uses real production dispatch, durable submission, callback acceptance and correction construction. A targeted Pyright run over S1 production/tests completed with **0 errors**; Ruff check passed and changed files were formatted. Root owns the final whole-repository checks and the slow joined decision-v1 qualification cases, including failed-plan correction/amendment.

## Product-path proof and limits

The new controller cases use real temporary SQLite, filesystem artifact storage, callback acceptance, callback-produced `input_bound`, a fresh controller/session, actual patch admission and actual `evaluate_final_gate`. Selected inline and referenced plan content each yields `batch-1`, rejects an independent ordinary write patch, and returns the same final-gate contract mismatch. Benchmark artifacts and accepted unbound same-role artifacts are accepted callbacks but change neither worker admission nor final-gate obligations. The unit decision compiler additionally produces identical effectful operations for inline and referenced selected decision plans.

The controller fixture extends a compiled ordinary worker with an optional semantic output and declares its independent verifier before seeding, matching the supported callback seam. It proves that seam and persistent policy readback; it does not claim a paid planner emits the fixture shape, or that an incomplete graph completes successfully. The original D01 analysis probe remains a historical defect characterization; acceptance assertions live in the new tests.

## Joined final reconciliation fixture

The full graph qualification run exposed three scenario-8 API/all-ten failures: its accepted plan was bound only to the effectful worker and had no independent plan-verification selection. The gate correctly produced no incidental batch authority. The fixture now adds an exact required independent verifier edge, a seeded routine requirement with its exact static compiler-style binding, and a real leased plan-verifier callback. That accepted callback binds the passed report to the worker before execution. Plan, batch and audit reports retain complete grades for the introduced routine requirement, and evaluated record IDs retain canonical binding order. Other scenarios and callback acceptance policy are unchanged.

A direct call to `ReliablePlanProductPathRunner.execute` for canonical scenario 8 passed with the original observations unchanged:

- `missing_batch_blocked=missing_declared_batch_verification`
- `batch_callback_accepted_candidate+file-state+check=task-region-accepted`
- `batch_bound_missing_audit_blocked=missing_final_independent_audit`
- `exact_bound_batch+audit_callbacks=passed`

The repaired scenario source passed Ruff check/format and bounded Pyright with **0 errors**. Root owns the final complete graph qualification rerun, including the three public API/all-ten controls. The previous complete default gate passed **6491 tests, 4 skipped** after S1 authority/correction/final-gate integration; the only later source change is this qualification fixture repair.
