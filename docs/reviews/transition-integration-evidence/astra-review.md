# Fresh selective-integration setup review

Date: 2026-09-26. Target: `/Users/peter/.codex/worktrees/transition-completion/task-world`, `codex/transition-completion`, checkpoint `603619991` plus preserved dirty work and selective integration. Scope: shared I1–I7 integration/setup criteria and their I5 correction, assessed against the original R1–R8/F1–F8 continuation requirements.

## Verdict

**PASS for selective integration setup after the task P handoff correction.** This fresh review is separate from the earlier reused-validator review. It does not certify the original R1–R8/F1–F8 implementation complete. Tasks P/M/G/O/A/V remain the bounded continuation contract; final full-original-target independent review remains required after implementation.

No additional setup-blocking gap was identified after the handoff correction. The reviewer made no production or test-source changes, invoked no paid transport, and used no live server or live database.

## Independently executed evidence

- Verified both pre-integration changed-file archives against every manifest SHA-256: intended archive 29 files, donor archive 81 files, zero mismatches. All 81 current donor file hashes still match the snapshot.
- Ran the durable `behavior_probe.py` from the target. Observed two persisted repeat steps and original task-start HTTP 409; explicit forward destination index 2; backward destination index 0 with both tasks pending; legacy clarification and approval interventions preserving paused/manual_pause/operator diagnostics. Manual final-gate skip still leaves active with no additional continuation signal, as assigned to M.
- Ran `terminal_probe.py`: canonical content `VALUE=repaired`, snapshot count 6.
- Ran `graph_continuation_probe.py`: before paused/manual_pause, queued true, after active/None. This confirms the retained defect assigned to G; it is not desired acceptance behavior.
- Ran `UV_CACHE_DIR=/tmp/transition-review-uv-cache uv run --no-sync pytest -n 0 -q tests/integration/test_legacy_progression_persistence.py tests/unit/test_legacy_progression_facts.py tests/integration/test_clarification_continuation_acceptance.py`: **11 passed in 8.45s**. One nonfatal warning reported sandbox denial writing `.pytest_cache`; test assertions passed.
- Inspected transferred progression facts, condition observation and projectors, and selective consumer changes. Graph admission remains separate; legacy clarification context is checked at delivery and guarded application, with target approval diagnostic forwarding retained.

The reviewer read the earlier independent validator's 21-test preservation evidence but did not independently rerun that selection during this fresh review.

## New finding and correction provenance

The fresh review found missing accepted conditional-transition accounting. Replacing the forward probe's unconditional `on_complete: last` with `on_condition: [{condition: super_parent_has_unresolved_inventory, target: last, max_iterations: 1}]` yields:

- Pure progression decision: tracker `{"counts":{"s->last":1}}`.
- Accepted facts: `step_completed`, `run_step_advanced` to index 2, without the tracker change.
- Production service readback: index 2, tracker `{"counts":{}}`.

Relevant owners: `workflow/engine/transitions.py:decide_transition_conditions` and `_apply_configured_transition`; `workflow/events/types.py:RunStepAdvanced`; `db/projections/run_state.py` forward projection. The omitted counter can allow budget reuse after a return to the source. Conditional immediate-next targets and unconditional backward accounting were source-inspection risks, not independently reproduced defects in this review.

The executable counterexample was saved as `/tmp/transition-integration-forward-tracker-probe.py`. Root subsequently preserved a readable durable version at `docs/reviews/transition-integration-evidence/forward_tracker_probe.py` and reports rerunning it with the same expected-versus-persisted discrepancy. That subsequent durable-version run is root evidence, not an additional reviewer execution.

Root added bounded task P, leading-ledger status, evidence entry, and a shared I5 correction contract. The reviewer independently reread those changes and accepted the correction: P names condition/event/projector ownership, exact accepted accounting versus no-op results, historical payload compatibility, protected unrelated boundaries, sequencing before M/O, and real service/replay/redelivery/max_iterations acceptance. It distinguishes the confirmed forward failure from adjacent unverified risks. The defect remains implementation work; the setup acceptance is the complete, explicit bounded handoff.

## Root-reported final gates

After this reviewer completed mechanical verification, root reported final `make test` exit 0:

- Default Python: 7,561 passed, 5 skipped.
- Graph qualification: 8 timing cases plus 35 remaining cases passed.
- UI: 502 passed, with lint/type checks passing.
- Ruff, Pyright and architecture checks passed.

These broad-gate results were supplied by root and were not independently rerun by this reviewer. They strengthen integration regression evidence but do not close known P/M/G/O/A work or certify full original completion.
