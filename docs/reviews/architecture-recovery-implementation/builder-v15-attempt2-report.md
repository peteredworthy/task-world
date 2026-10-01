# Builder v15 — formal attempt2

Acknowledged unchanged immutable criteria-v15 SHA-256 `7e506c17c7026768212c09c09019d46018b0c4e8d3de83de59c6d6558eef9482`, original17 requirements/all21 findings and owner decisions. Attempt1 failed independent product acceptance despite green gate12. Its builder report/binding and verifier failure receipts remain immutable. Root released the source hold after draining gate12; this is attempt2 of the five-attempt cap.

## Rejected attempt1 counterexample

Canonical `_project_output_record` deliberately creates candidate-layer entries from `CandidateRecord | OutputRecord`. The latter is the supported `fan_out_inputs` model, used with `FanOutInputs` and `FanOutJoinedInputs`; its candidate identity is `candidate_id or record_id`. Attempt1 authority indexing handled only CandidateRecord. A retained old producer work3 emitted a generic record accepted at20 after actual current work14 exhausted3/max3. Exact API readback became unavailable/current0 and concealed the current exhaustion. The original artifact was valid typed generic candidate history, not ordinary diagnostic evidence simply because its schema was named Diagnostic.

Added lasting real current `GraphController.agent_died`/durable/API/both-owner tests before source changes: generic late candidate failed with `graph_progress_available=False`; ordinary valid typed AnalysisSummary control passed. Saved red command evidence is `builder-v15-attempt2-evidence/red.log` (1failed,9passed).

## Correction

The public authority query now mirrors the canonical candidate model union and identity fallback, preserving exact record/producer ownership for both typed carrier forms. Its pure owner/report matrix also exercises generic named and unnamed IDs, report-only carriers, semantic outcomes and ambiguity.

Current family selection uses the exact candidate record's retained `producer_work_position`. A late receipt cannot move old work past a genuinely current execution. Reused nodes still use ready/work incarnation positions. Missing, malformed or absent exact producing-incarnation facts return explicitly unavailable progress; receipt position is never used to invent current ownership. Current versus historical blockers, retry counters, worker/verifier budget precedence, report identity/incarnation grading and accepted-state safeguards remain intact.

When the exact candidate producer is a fan-out planner, the reader fetches only missing identified producer IDs with a101-row refusal/100-owner bound and validates their contract. It adds no broad planner/history/projection read and no API repair. Contract8 already retains the required record provenance; this correction changes no persistent field shape or projection schema. Architecture documentation now records generic carrier parity and producer-causality ordering.

## Actual producer and downstream proof

New `test_real_fanout_input_callback_late_candidate_preserves_current_exhaustion` and `test_real_joined_fanout_callback_late_candidate_preserves_current_exhaustion` use disposable SQLite, an actual leased planner `GraphController.submit_callback`, the supported reader/join ports and schemas, and a later actual worker `agent_died`. Both callbacks are durably accepted. A separately labeled supported retained late generic record then exercises historical receipt ordering. Actual API/full-node details and both owner rebuilds preserve current3/max3/retry_exhausted/currentinfra only and retain both generic records. This proves producer/acceptance/readback infrastructure, not full model planning or physical snapshot finalization.

Reran the exact rejected `/private/tmp/verifier-v15/late-output.py` against frozen attempt2, then separately asserted expected values rather than relying on its exit0: API200, both owner rebuilds equal, available current3/max3/retry_exhausted and only current infrastructure blocker. Saved actual output is `late-output-green.json`; executable probe copy retained.

## Checks

- Full focused command: `uv run pytest --run-slow -n 0 tests/unit/test_graph_task_work_ownership.py tests/unit/test_graph_projection_queries.py tests/integration/test_graph_api.py tests/integration/test_graph_progress_retry_ownership.py tests/integration/test_graph_progress_failure_ownership.py -q --tb=short` — **205passed36.57s** against final frozen source.
- Required ten-file immutable projection/query/replay/codec/integrity/performance closure — **1008passed12.80s**. Exact projection/query files are unchanged afterward; a final runtime collection type refinement was separately covered by the205 focused rerun.
- Pyright — **0errors/0warnings**, after correcting bounded result collection typing.
- Ruff and format checks — pass. Permanent graph-projection, transition-ownership and signal-routing checks — exit0.
- Evidence and broad966-source digests are in `builder-v15-attempt2-binding.json`; original attempt1 binding digest is included without rewriting that artifact.

Formal attempt2 source/test freeze is in effect; only report/binding/evidence artifacts were written afterward. Fresh verifier v15 must independently rerun exact expected API/UI assertions, missing/malformed ready and candidate-work/no-repair/owner-recovery cases and all retained controls. Root owns ledger reconciliation, full gate13/corpus refresh and another fresh Astra Medium full-target review. R04/G30 remains subject to independent acceptance. Other16 original rows retain prior proof, with R10 Docker explicitly unproven as recorded. No whole-task completion is claimed; no criteria relaxation, paid models, live production state, Git, auth, main checkout or user overlay mutation occurred.
