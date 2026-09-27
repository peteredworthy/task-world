# Transition completion worktree comparison

Compared on 2026-09-26. This is decision support, not final acceptance of either implementation.

**Recommendation: continue from `codex/transition-completion`, preserving its uncommitted work, and selectively port useful changes from `codex/transition-ownership-completion`. Do not replace either worktree wholesale.** The intended branch contains substantial safety work worth retaining; the parallel branch contains independently demonstrated progression fixes. Neither is complete.

## Scope and preservation

- Intended: `/Users/peter/.codex/worktrees/transition-completion/task-world`, branch `codex/transition-completion`, committed checkpoint `603619991`, plus its current uncommitted changes.
- Parallel: `/Users/peter/.codex/worktrees/transition-ownership-completion/task-world`, branch `codex/transition-ownership-completion`, checkpoint `cb1a5d0ce`, plus this chat's uncommitted implementation.
- Compared against the original R1–R8 and completion F1–F8 requirements. The two directories differ in 110 changed/untracked files within the comparison inventory.
- No source edits, transfers, commits, resets, discards, or archives were performed during the comparison. SHA-256 verification of all 110 inventoried differing paths in both directories found no changes during the comparison. Probe scripts and reports were written only under `/tmp`; tests used disposable files and SQLite. No live server, live database, or paid model transport was used.

## Identical behavioral probes

The same scripts ran against each worktree's production package. The six-case script prints the imported package path to establish which implementation ran. Assertions/observations use production REST, service and signal paths, rather than judging source appearance alone.

| Scenario | Intended branch | Parallel branch | Consequence |
|---|---|---|---|
| Start a two-item repeated step | Only one original step persists; starting original task returns 200 | Two expanded steps persist; original task start returns 409 | Transfer parallel repeat persistence and associated event/replay work |
| Configured forward jump over middle step | Persists index 1, the middle step | Persists index 2, the intended destination, with `run_step_advanced` | Transfer explicit accepted destination fact and projector |
| Unresolved `CONFLICTS.md` requires backward transition | Completes run with both tasks completed | Keeps run active at index 0 with both tasks pending and backward fact | Transfer artifact observations and exact reset facts |
| Queued legacy clarification continuation followed by newer manual pause | Resumes and clears operator diagnostics | Preserves manual pause and diagnostics | Transfer clarification-origin continuation guard |
| Queued approval continuation followed by newer manual pause | Preserves manual pause and diagnostics | Resumes and clears operator diagnostics | Keep intended approval continuation guard |
| Failed completion effect, restart, recovery, repaired files, new completion | Promotes `VALUE=repaired` | Promotes obsolete `VALUE=obsolete` | Keep intended durable terminal-effect identity and recovery-episode handling |
| Skip final manual gate | Remains active without a new continuation signal | Same | Shared unresolved progression/rearming gap |
| Graph manually paused, then automatic clarification continuation | Resumes graph and clears manual pause | Same | Shared unresolved continuation-origin gap |

The terminal probe creates a real promotion failure, reconstructs the service/store, recovers without resetting the branch, and completes with changed files. It compares canonical file contents, independent of either implementation's internal manifest representation. It is particularly strong evidence against replacing the intended environment-effect work with the parallel ordinal-based implementation.

## Preserve from the intended branch

1. **Durable terminal effects (F2):** environment manifest intent identity, restart/redelivery handling, and distinction between recovery episodes. Relevant code is in `envfiles/lifecycle.py`, environment store/models, and `workflow/service.py:_reserve_terminal_effect_id`. The probe above demonstrates a real semantic advantage.
2. **Guarded loading and external-result revalidation (F1):** writer reservation followed by refreshed state, revalidation after Git receipts, and rejecting stale auto-verification/attempt results without holding a writer during arbitrary subprocess execution. Keep its recovery, submission, auto-verification and fan-out race tests.
3. **Approval and executor pause protections (F4/F5):** approval continuation carries expected pause diagnostics; queued work and executor observations retain newer operator interventions. Approval behavior is independently confirmed above.
4. **Graph-owned clarification admission (F6):** intended dispatch/service plumbing includes graph admission context. Whole-file replacement with the parallel service would lose this work. This does not fix the separate automatic graph resume gap shown above.

I ran 21 selected intended regression tests over recovery/submission races, auto-verification, executor lifecycle, fan-out, approval and terminal effects: **21 passed, 125 deselected** on the dirty intended worktree. This validates those selected cases, not the entire specification.

## Selectively transfer from the parallel branch

1. **Progression facts and replay (F4/F6):** `StepRepeated` payloads, `RunStepAdvanced`, explicit backward `reset_steps`, corresponding projectors, and compatibility handling for histories without the new payload. Review as a coherent change spanning `workflow/events/types.py`, engine transitions, event application/projectors, and service orchestration. Copying one event class alone is insufficient.
2. **Pure condition evaluation and async artifact observations (F4/F7):** frozen/copy-based `decide_transition_conditions`, `workflow/artifacts/conditions.py`, and consistent observations across entry points. Preserve the fixes that avoid duplicate evaluation and expand repeats before item-specific conditions.
3. **Legacy clarification continuation guard (F5):** use the parallel behavioral test and carry the semantic origin check into the intended branch's existing continuation contract. Combine this with the intended approval protection; do not choose one at the expense of the other.
4. **Removed obsolete adapters and stronger ownership enforcement (F7):** removal of mutable `transition_*`/`check_*` adapters, fixture-only replacements, and checker coverage for displaced route/monitor/step-completion decisions. Transfer only after checking surviving production callers and the intended owner's interfaces.
5. **Tests and evidence:** prioritize `tests/integration/test_legacy_progression_persistence.py`, `tests/unit/test_legacy_progression_facts.py`, `tests/integration/test_clarification_continuation_acceptance.py`, and the applicable transition-completion/boundary/UI request tests. Reconcile assertions against the shared requirements rather than copying implementation-specific diagnostics.

Typed action-input readback and paired UI/backend request evidence may also be useful, but both branches already implement explicit retired-runner replacement. This is a lower-priority reconciliation, not justification for rewriting a working resume flow.

Do **not** wholesale transplant the parallel `workflow/service.py`, signal consumer, runtime policy or environment lifecycle. Their interfaces and coordination contracts diverged substantially. The intended reserve-before-load approach and the parallel evidence-token approach can both satisfy F1; different error text or reevaluate-versus-reject behavior is not by itself a defect.

## Test interpretation and limits

Cross-running intended tests against parallel production exposed interface differences (`FanOutExpansionFacts`, terminal identity fields, resume parameters). A reduced cross-run produced 12 failures and 2 passes, but most failures were expected-message/API/representation differences or safe stale-input rejection where the intended test expected reevaluation. **Those counts are not evidence of 12 parallel behavioral bugs.** The identical portable probes above are the basis for the comparative behavioral claims.

No final full gate was rerun for this comparison. Previous gate results in either branch do not establish acceptance of current dirty changes. The parallel implementation's last full run had failures; subsequent focused corrections passed, but the full gate and fresh final review were still outstanding. The intended ledger also needs reconciliation with its latest uncommitted fixes.

## Suggested continuation

1. Preserve both dirty states before integration; continue on the intended branch.
2. Introduce the shared portable failures as repository acceptance tests on that branch.
3. Port progression/event/replay and artifact-condition fixes together, then merge clarification continuation protection into the intended approval/graph contracts.
4. Resolve shared manual-gate rearming and graph automatic-resume gaps.
5. Reconcile adapter removal, checker coverage and the R1–R8/F1–F8 ledger.
6. Resume the augmented mind-the-gap loop with identical criteria for builder and verifier, mechanical acceptance proofs, required full gates and normal hooks, then a fresh Astra Medium gap finder.
7. Retire the parallel worktree only after its selected changes and evidence are preserved and validated. Its useful work is recoverable; there is no reason to abandon the intended eight-hour implementation.

## Reproduction artifacts

- [Six-case portable probe](transition-integration-evidence/behavior_probe.py)
- [Terminal recovery probe](transition-integration-evidence/terminal_probe.py)
- [Graph continuation probe](transition-integration-evidence/graph_continuation_probe.py)
- [Intended behavioral output](transition-integration-evidence/intended-behaviors.txt)
- [Parallel behavioral output](transition-integration-evidence/current-behaviors.txt)
- [Intended terminal output](transition-integration-evidence/intended-terminal.txt)
- [Parallel terminal output](transition-integration-evidence/current-terminal.txt)
- [Intended graph output](transition-integration-evidence/intended-graph.txt)
- [Parallel graph output](transition-integration-evidence/current-graph.txt)
- [21 intended regression tests](transition-integration-evidence/intended-cross-tests.txt)
- [Exact regression test runner/selection](/tmp/transition_compare_tests.py)
- [File comparison inventory](/tmp/transition-worktree-comparison-inventory.json)

Run the portable scripts from each worktree with `PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR=/tmp/transition-comparison-uv-cache uv run --no-sync python /tmp/transition_compare_behaviors.py` and the corresponding terminal script. The graph probe additionally uses `PYTHONPATH=.` to import existing test fixtures. Logs preserve the exact observed outputs.
