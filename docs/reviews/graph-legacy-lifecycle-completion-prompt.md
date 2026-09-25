# Complete graph / legacy lifecycle separation

Use $mind-the-gap to complete the graph/legacy lifecycle separation. Work in an isolated worktree from the updated local main branch. Implement the full target, with fresh Builder and independent Validator roles and repeated gap-finding passes as specified by the skill. Do not stop at a plan or at passing focused tests.

Read AGENTS.md, docs/ARCHITECTURE.md, docs/reviews/graph-legacy-lifecycle-separation-ledger.md, and docs/reviews/graph-legacy-lifecycle-separation-verification-2026-09-25.md in your checkout. The independent verification supersedes the original all-validated claim. The obsolete recovery tests were corrected during commit preparation and added to graph qualification; the three product defects remain open.

Target: graph lifecycle and legacy workflow lifecycle are independent mechanisms. Graph execution, supervision, restart, resource retention, and public readback must not depend on legacy status or pause markers. Shared transport, run metadata, Git infrastructure, and pure presentation helpers are acceptable when they do not create a second lifecycle authority. Keep ownership and invariants explicit; do not replace the removed coupling with mirrored statuses or another state matrix.

Maintain a requirements ledger with acceptance criteria, product-path evidence, regression evidence, status, and remaining gaps. Reproduce each defect through the owning production boundary before changing implementation. Attempt all three fixes in the first coherent pass, then use independent validation to find omissions.

Required behavior and success criteria:

1. Safe graph worktree retention.
   - Select graph retention eligibility and terminal timestamps from authoritative graph lifecycle and finalization evidence; legacy selection remains legacy-only.
   - Reproduce the historical FAILED-row case: an old completion timestamp, explicit graph reopen, API reports active, startup retention runs. The real worktree and its contents must survive even when the legacy timestamp exceeds retention.
   - Active, paused, stopping, finalizing, and unresolved graph work must not be deleted because of a stale terminal row. State the policy for failed-but-resumable runs and failed finalization explicitly.
   - A genuinely completed graph with valid finalization evidence and a stale DRAFT compatibility row becomes eligible after the configured retention period. Legacy cleanup retains its established behavior.
   - Validate through actual startup cleanup wiring and disposable Git worktrees, not just a test that copies the selection expression. Cover the timing boundary between reopen and cleanup so stale selection cannot authorize deleting resumed work.

2. Faithful graph resume options.
   - The runner type and configuration accepted by REST/CLI resume must be durably applied before any graph driver can dispatch work. Use neutral metadata operations, not legacy lifecycle transitions.
   - A paused graph resumed with a different runner/model executes with exactly the requested settings, and subsequent API readback agrees. Cover config-only changes and explicit replacement of a retired runner. Never auto-select a runner.
   - Crash/restart and duplicate delivery must not lose an accepted configuration change, dispatch using old settings, or repeat destructive preparation.
   - Audit resume_strategy, worktree preparation, and other options skipped by the graph branch's early return. Preserve supported behavior; reject unsupported options explicitly at the request boundary without claiming successful application. Ensure UI and CLI expose the same contract.
   - Product proof must use the real serialized request, real route, persisted signal, consumer, and production dispatch path with an injected scripted runner that observes its configuration. A successful HTTP response alone is insufficient.

3. Durable graph pause diagnostics.
   - Preserve the originating pause reason and error detail in graph-owned durable evidence and public API/CLI/UI readback.
   - Reproduce a pause with reason graph_driver_crashed and detail runner transport disconnected. After consumption and after restart, the operator must see that cause and detail.
   - Define and test replacement/clearing on later resume, manual pause, repeated delivery, and subsequent failures so stale errors do not reappear. Keep lifecycle policy independent of legacy pause_reason/last_error fields.

4. Preserve and verify the complete separation.
   - Recheck R1–R10 in the original ledger, including stale-row independence, explicit operator reopen, stop admission and writer quiescence, accepted-tree finalization, atomic signal acceptance/obligations, crash replay, historical compatibility, and mixed legacy/graph behavior.
   - Extend architectural or behavioral enforcement to cover the missed retention and resume paths. A passing source-pattern check is supporting evidence, not proof of independence.
   - Keep the corrected startup recovery assertions and qualification markers; never restore legacy status mirroring to satisfy tests.

Follow repository constraints: uv run for Python, real SQLite/Git/files and injected collaborators, no mocks or monkeypatches, no global state, clocks injected where needed, pure decision logic separated from I/O, Pydantic boundary validation, public module imports, immutable graph projections, and no database migration framework. Use disposable state for validation. Do not access the live database, start a live server, or invoke paid model runners without separate authorization.

Before declaring completion, independently exercise the actual API/signal/dispatch/startup/Git paths for all three fixes, run make test and the affected slow recovery tests, and pass lint, type checks, architectural checks, and all commit hooks. Mark a requirement validated only when its product proof and relevant regression checks both pass. Fix failing checks without bypasses or weakened assertions.

Update the ledger, architecture documentation, and verification report with exact evidence and the disposition of every finding. Deliver the implemented change, test results, and remaining limitations. Do not call the separation complete while any required behavior is partial, unproven, or contradicted by a product probe.
