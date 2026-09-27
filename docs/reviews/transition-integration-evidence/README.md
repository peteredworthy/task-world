# Transition completion evidence

Target: `codex/transition-completion`, based on checkpoint `603619991` plus the
integrated P/M/G/O/A completion rounds. The bounded handoff is historical setup
evidence; current ownership and status live in the ownership inventory and ledger.
The canonical `events_v2.position` correction passed independent validation. Full default
and slow gates pass at implementation commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c`; all normal commit hooks and the fresh Astra Medium full-spec review pass.

## Reproducible production observations

Run from the intended worktree. Each probe uses disposable SQLite/files and
production service, REST, signal or graph paths. They print observations; they
are diagnostic evidence, not an overall pass verdict. No live server or paid
model is invoked.

```bash
uv run python docs/reviews/transition-integration-evidence/behavior_probe.py
uv run python docs/reviews/transition-integration-evidence/terminal_probe.py
uv run python docs/reviews/transition-integration-evidence/forward_tracker_probe.py
uv run python docs/reviews/transition-integration-evidence/safety_probe.py
PYTHONPATH=. uv run python docs/reviews/transition-integration-evidence/graph_continuation_probe.py
```

| Probe case | Current required observation |
|---|---|
| repeat | 2 persisted steps; original task start 409 |
| forward | index 2, explicit run_step_advanced fact |
| artifact_backward | active at index 0; both tasks pending; backward fact |
| clarification_intervention | paused/manual_pause/operator intervened |
| approval_intervention | paused/manual_pause/operator intervened |
| terminal rollback → restart → recovery → complete | canonical VALUE=repaired |
| manual skip → ordinary work | one identified physical rearm; duplicate/restart adds no lifecycle edge |
| final and repeated manual gates | exact skip facts; terminal effect once; intervening manual gate remains paused |
| graph automatic clarification after manual pause | remains paused/manual_pause; no queued automatic continuation |
| legitimate graph clarification | exact answered PAUSE obligation resumes; duplicate/restart physically rearms once |
| conditional forward/immediate/backward accounting | persisted and replayed tracker equals the accepted pure decision; a blocked second use consumes no count |
| retired-runner resume | readback requests explicit replacement; exact UI payload is accepted by REST and signal application |

The first six rows retain the setup probes. Tasks P/M/G/A add the later product
observations through disposable service, REST, signal, graph, SQLite and file
paths. Task O supplies the removed-path and checker evidence. Exact bounded
commands and counts are recorded in the ledger; final task-V gates, commit hooks,
and the accepted fresh Astra Medium full-spec review are recorded below.

## Regression and checker evidence

- Before port: 6 donor progression acceptance cases failed against target; 2 clarification continuation tests failed with active instead of paused.
- Builder affected progression suite: 156 passed. Independent merged progression/replay/clarification files: 11 passed.
- Clarification plus existing approval/policy suite: 97 passed.
- The 21 selected intended recovery/submission, auto-verification, fan-out, executor, approval and effect safety tests: 21 passed, 125 deselected, independently repeated.
- Pyright after integration: 0 errors, 0 warnings.
- First full gate: 12 failed, 7551 passed, 5 skipped. After the diagnosed fixture-contract corrections and successful isolated recheck, the full gate rerun passed; exact results below.
- Final task-V gate: 7,632 passed/5 skipped; graph qualification 8 timing + 63 other cases; UI 504.
- Final slow gate: 578 passed/1 skipped.
- Late Astra-triggered graph-race and terminal early-return corrections passed independent focused 49, paired 89, UI 49, terminal 54 and graph 32 case sets.
- The subsequent pre-position correction passed independent continuation 7, graph superset 367, product 60 and graph qualification 8+61; graph probe and static checks pass.
- The pending-intent atomicity correction passed independent validation. Deterministic real-SQLite barriers prove an accepted or queued PAUSE or CANCEL at an unchanged graph head mechanically prevents automatic identified resume under the guarded transaction. Focused continuation passes 9, the selected graph suite 175, and graph qualification 8 timing + 63 other cases; the stop remains authoritative with no automatic resume edge, driver arm or blocked RESUME obligation. R3/R5/F6 are revalidated; R8/F8 await normal commit hooks and the required fresh Astra Medium review.
- The canonical `events_v2.position` correction is independently VALIDATED against all seven criteria: focused 12; broader 29; real-SQLite rollback; strictly ordered identities at the same timestamp; old signal creates no registration and current signal exactly one; persisted replay plus historical embedded/absent compatibility; Ruff, Pyright, ownership, module-import and diff checks with an idempotent refactor script.
- All listed production probes, deterministic lifecycle, static/architecture checks and the delegation boundary pass. Fresh Astra independent evidence passed 95, 584, 72, safety 21, UI 49, all five probes, deterministic lifecycle and atomic rollback; verdict ACCEPTED with no R1–R8/F1–F8 or P/M/G/O/A/V gaps.

Focused commands:

```bash
uv run pytest -n 0 -q tests/integration/test_legacy_progression_persistence.py tests/unit/test_legacy_progression_facts.py tests/integration/test_clarification_continuation_acceptance.py
uv run pytest -n 0 -q tests/integration/test_clarification_workflow.py tests/integration/test_api_clarifications.py tests/integration/test_api_human_approval.py tests/unit/test_legacy_transition_policy.py
uv run python scripts/check_transition_ownership_boundaries.py
uv run python scripts/check_module_imports.py
uv run pyright
make test
```

Current additional product probes and deterministic entry points:

```bash
uv run python docs/reviews/transition-integration-evidence/forward_tracker_probe.py
PYTHONPATH=. uv run python docs/reviews/transition-integration-evidence/graph_continuation_probe.py
uv run python examples/recovery/deterministic_lifecycle.py
uv run pytest -n 0 -q tests/integration/test_manual_skip_continuation.py
uv run pytest -n 0 -q tests/integration/test_api_runs.py tests/integration/test_graph_lifecycle_product_readback.py
npm --prefix ui test -- src/components/run/__tests__/ResumeDialog.test.tsx tests/components/RunCard.test.tsx
```

The paired API/graph files and the UI command consume the same pinned
`tests/fixtures/transition_resume_payload.json` request.

The first gate found incomplete attempt fixtures, a scripted run collaborator
missing pause-diagnostic fields, and a graph finalization/cancel race requiring
an isolated rerun. No production guard or test assertion is relaxed to make
these pass. The attempt-fixture recheck passed 80 tests; the signal/graph-race recheck passed 41 tests. The complete rerun then passed without changing graph production code or weakening assertions.

## Preservation and review provenance

Pre-integration snapshots: `/tmp/transition-integration-backup-20260926T195438Z`.
Both changed-file archives matched their SHA-256 manifests; all 81 donor snapshot
paths remained unchanged during independent verification. Donor worktree remains
available. No commits, resets or archives were made in this setup pass.

Initial agent creation hit the thread limit; the first independent verifier was
reused. A fresh Astra Medium setup reviewer subsequently ran and accepted the
task P handoff correction. Its [report](astra-review.md) distinguishes independent
probes from root-run gates. That setup review predates P/M/G/O/A completion and
is not the required fresh full-target review; the latter remains pending.

The `intended-*` and `current-*` text files in this directory are **pre-integration**
comparison observations; “current” means the donor at comparison time. They are
retained for provenance, not as current target behavior.

## Fresh-review handoff correction

A fresh Astra Medium setup reviewer reproduced missing persisted transition counts
for a conditional forward jump. Task P now owns accepted counter facts and
mechanical replay, including immediate-next/backward controls and max-iteration
round trips. This is a newly recorded remaining original-spec gap, not a claim
that the merged progression implementation is fully complete. The shared I5
handoff criterion was expanded with the same task-P contract for correction and
independent review.

## Final task-V gate results

Current final-source results:

- implementation commit: **`c900aba652d9a02a83aaa89b519ccf3f850dc84c`**
- prior full-gate evidence: **7,632 passed, 5 skipped; graph qualification 8+63; UI 504; slow 578 passed, 1 skipped** — historical for the pre-correction tree
- corrected-tree `make test`: **Python 7,633 passed, 5 skipped, 1 warning; graph qualification 8+63; UI 504**
- corrected-tree `make test-slow`: **578 passed, 1 skipped**
- late correction validation: **focused 49; paired 89; UI 49; terminal 54; graph 32**
- lifecycle-intent correction validation: **independent validation passed; continuation 9; selected graph suite 175; qualification 8+63; real-SQLite unchanged-head PAUSE/CANCEL barriers; probe/static passed**
- Ruff, Pyright, module imports, graph projection, graph lifecycle, signal routing, transition ownership, delegation boundaries and diff checks: **passed**
- behavior, terminal, forward-tracker, safety and graph-continuation probes plus deterministic lifecycle: **passed**
- normal commit hooks: **passed — Ruff check/format, secrets, Pyright, graph projection/lifecycle, transition ownership, pytest, module imports, signal routing and UI; enum drift N/A**
- fresh Astra Medium full-spec verdict: **ACCEPTED — no R1–R8/F1–F8 or P/M/G/O/A/V implementation gaps; independent 95, 584, 72, safety 21, UI 49, all five probes, deterministic lifecycle and atomic rollback passed**

The earlier 7,561/8+35/UI-502 setup gate remains historical chronology only.
The current final-source counts above supersede it. The exact implementation commit and completed review evidence are recorded above.

Reports: [builder](builder.md), [independent reused verifier](independent-verifier.md),
[fresh Astra Medium setup review](astra-review.md). The reused verifier report
predates the final broad-gate result and fresh-review availability; this section
supersedes its limitations about those later checks, without claiming they were
independently run by that verifier.
