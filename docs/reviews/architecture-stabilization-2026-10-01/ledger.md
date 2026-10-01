# Architecture stabilization requirements

Implementation work in the existing attached architecture-recovery-followthrough
worktree, including the earlier F01–F04/F06/F07 changes.

| ID | Required behavior and acceptance | Status | Evidence / remaining work |
| --- | --- | --- | --- |
| S1 | Plan authority comes from explicitly declared implementation-plan facts. Unrelated artifact roles/schemas cannot change worker admission or final-gate obligations. Equivalent inline and controller-validated referenced content yields identical policy. Batch identity interpretation is shared; accepted amendment/correction and bound-plan provenance remain authoritative. | validated | 128 focused tests and independent controller/driver probes passed. Scenario 8 now uses actual plan-verifier callbacks, exact requirement/report bindings and complete grades; independent fresh SQLite inspection preserves missing-batch → missing-audit → passed. Complete qualifier and issuance/consumption APIs pass the final full qualification gate. See plan-authority.md and validation-contracts.md. |
| S2 | Compiler-provided execution instructions survive event append, fresh projection/checkpoint reload and worker prompt construction. Every event field has an explicit keep/discard disposition in each read mode, so adding a field cannot silently omit a decision. Intentional compact reads remain bounded. | validated | 211 focused tests plus independent accepted macro, SQLite, cold/stale/repaired checkpoint and actual scheduler/executor prompt proof. All 62 specs enforce four explicit decisions. See retention.md and validation-contracts.md. |
| S3 | A deterministic failure before runner start retains its original cause and receives an explicit non-retryable dispatch failure disposition. It cannot become a fabricated runtime death. Transient infrastructure delivery failures retain bounded retries; executions that actually start retain existing recovery. | validated | Real driver and REST cause preserved, one delivery/zero starts/deaths; transient retry, fresh-executor redelivery, canonical replay, started recovery and stale-cause clearing independently verified. 166 focused tests plus 49 full-file contract controls passed; full default green. See dispatch-failure.md and validation-contracts.md. |
| S4 | Stop/continue and required-effect authority are rechecked in the committing transaction even if graph position did not change. Document the existing owners/guards in a compact command authority matrix and retain exact race counterexamples. | validated | Authority matrix in docs/ARCHITECTURE.md. 17 controller/continuation tests passed; independent typed pause/cancel injected immediately before BEGIN IMMEDIATE reject automatic resume with unchanged head 22. Required-effect race rejects completion. See validation-contracts.md. |
| S5 | Independent product-path validation and required repository checks pass for the complete change, preserving earlier fixes. No live DB mutation, migration framework, paid model, descendant-process expansion, or broad architecture rewrite. | validated | Default 6491 passed/4 skipped; UI lint/typecheck and 513 tests passed; qualification collection audit passed and all 190 cases passed (8 serial timing + 182 parallel). Ruff/format/Pyright, diff and projection/lifecycle/transition/import/signal checks passed. All 120 recorded changed source/test/UI hashes match after the gates. See verification.json and gates/. |

The analysis scripts are defect characterizations, not acceptance tests. New
regressions must assert corrected behavior and fail before production edits.
Each builder records exact baseline/red/green commands, product-path evidence,
files changed and remaining gaps in its own evidence note. Root owns this ledger.

Agent deletion policy itself remains unchanged in this pass: historical/missing
bindings must fail explicitly without auto-selecting a replacement. This work
fixes the causal dispatch disposition and readback; it does not introduce an
automatic binding migration or silently resurrect deleted Agents.

Plan selection will follow the existing accepted declaration, binding and
amendment contracts. Any genuinely incompatible product policy must be surfaced
before changing it; a role-name filter alone is not proof of authoritative plan
selection.

The reproduced missing-Agent failure now consumes **one delivery attempt instead
of three**, with zero runner starts and zero fabricated death events. Exact
instructions now survive every verified persistence/read path. All 62 event
specifications require an explicit decision in each of four read modes. These
are measured contract improvements; no end-to-end latency or model-reliability
improvement is inferred.

The full default suite passed before the final correction to scenario 8's
qualification seed. The complete qualifier and its actual API issuance and
consumption paths were rerun in the final qualification gate after that scoped
correction; final static checks cover it. The source manifest identifies the
validated content. Commit and merge identities are recorded in the delivery
response after the required commit hooks and merge verification. No required
stabilization work remains.

Commit-hook validation exposed inherited Git repository/index settings in the
UI's standalone graph proof process. The child now receives an isolated Git
environment. A real foreign-repository counterexample reproduced the failure;
the corrected proof completes graph execution and API readback while preserving
the foreign index/configuration and parent environment. The regression and both
affected UI suites pass (11 tests in 3 files), with typecheck and lint passing.
The final source manifest includes this test-harness correction and 121 files;
the 120-file count above records the earlier stabilization gate.
