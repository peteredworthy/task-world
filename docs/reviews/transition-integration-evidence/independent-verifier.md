# Independent selective-integration verification

2026-09-26. Target `/Users/peter/.codex/worktrees/transition-completion/task-world`, branch `codex/transition-completion`, HEAD `6036199916962852b10f3505fa8f20dfa94ac86d` plus preserved dirty work and selective integration. Donor `/Users/peter/.codex/worktrees/transition-ownership-completion/task-world` was read-only.

## Verdict

**PASS for the requested selective-integration behavior, preservation and bounded implementer handoff.** This is an integration/setup verdict under the identical I1–I7 criteria, not completion of original R1–R8/F1–F8, not a clean full-gate certification, and not a fresh Astra Medium review. Root is still correcting/rerunning the broad gate and owns final lint/type/gate accounting. No new integration-specific behavioral defect was found in the independent probes or 32 selected tests.

This validator is an independently operating reused agent. Fresh-agent creation was unavailable (`agent thread limit reached`); its reuse must not be described as the required fresh Astra Medium review. The original final review remains pending after implementation tasks M/G/O/A/V.

## Independent mechanical evidence

All commands ran in the target and printed/imported its production package. Temporary files/SQLite/Git and real production service/REST/signal paths were used; no live server, live database, model transport, mock or monkeypatch.

```sh
PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR=/tmp/transition-comparison-uv-cache uv run --no-sync python /tmp/transition_compare_behaviors.py
PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR=/tmp/transition-comparison-uv-cache uv run --no-sync python /tmp/transition_compare_terminal.py
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. UV_CACHE_DIR=/tmp/transition-comparison-uv-cache uv run --no-sync python docs/reviews/transition-integration-evidence/graph_continuation_probe.py
```

| Product observation | Independently observed result |
| --- | --- |
| Two-item repeat | Two persisted steps, original task start HTTP 409, active run |
| Nonadjacent forward jump | Active at index 2, explicit `run_step_advanced` accepted fact |
| Unresolved artifact backward jump | Active at index 0, both tasks pending, `run_step_backward` fact |
| Legacy clarification continuation after operator pause | Remains paused/manual_pause/`operator intervened` |
| Approval continuation after operator pause | Remains paused/manual_pause/`operator intervened` |
| Failed promotion → restart → recovery → repaired completion | Canonical environment contains `VALUE=repaired`; six retained snapshots |
| Final manual gate skip | Known remaining defect: active, only original run_start signal; task M |
| Graph automatic clarification after manual pause | Known remaining defect: queued True then active/cleared reason; task G |

Logs: `/tmp/transition-integration-verifier-behaviors.log`, `/tmp/transition-integration-verifier-terminal.log`, `/tmp/transition-integration-verifier-graph.log`. The final two observations are documented unresolved defects, not assertions of desired behavior. I3/I5 explicitly permit handing these off in this setup scope.

```sh
PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR=/tmp/transition-comparison-uv-cache uv run --no-sync pytest -n 0 -q -p no:cacheprovider tests/integration/test_legacy_progression_persistence.py tests/integration/test_clarification_continuation_acceptance.py tests/unit/test_legacy_progression_facts.py --tb=short
```

**11 passed in 1.75s.** Real repeat/forward/backward projection and fresh replay, changed-artifact replay independence, force-accept/recovery skip artifact observations, repeat-before-item-condition behavior, pre/post-preparation clarification races and ordinary event-producer boundary fixtures pass. Log: `/tmp/transition-integration-verifier-focused.log`.

```sh
PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR=/tmp/transition-comparison-uv-cache uv run --no-sync python /tmp/transition_compare_tests.py /Users/peter/.codex/worktrees/transition-completion/task-world
```

**21 passed, 125 deselected in 5.66s.** This repeats the exact intended safety selection across recovery, Git receipt/checklist/attempt races, subprocess auto-verification without a SQLite writer, replacement/downstream-reset result rejection, fan-out callbacks, empty expansion, executor pause ownership, approval and durable terminal identity/recovery. Log: `/tmp/transition-integration-verifier-safety21.log`.

## I1–I7 reconciliation

| Criterion | Verdict and evidence |
| --- | --- |
| I1 | PASS within integration scope. Compared service/consumer/policy against the pre-integration archive: changes are selective artifact/progression plumbing and legacy clarification context; intended approval diagnostics and reserve/reload remain. Exact 21 safety tests and repaired terminal probe pass. Target environment implementation was not replaced by donor ordinal identity. |
| I2 | PASS. Product probes observe repeat2/old409, forward2 and backward pending resets; 11 focused tests prove mechanical replay and guarded fact producers. |
| I3 | PASS. Both legacy clarification and approval interventions preserve manual pause; graph-owned admission was retained. Shared graph automatic continuation defect is independently reproduced and explicitly assigned to G. |
| I4 | PASS for selective setup. Pure condition evaluator cleanup and new event ownership entries integrated; other public mutable adapters remain deliberately and are specified in O with owned functions, migration constraints and checker acceptance. No wholesale service/consumer/policy replacement. |
| I5 | PASS. Rechecked final handoff, evidence README and leading ledger status. They distinguish current observations from historical donor logs, supersede stale validated rows, preserve evidence sources, and define M/G/O/A/V with owners, inputs/outputs, protected contracts, dependencies and product acceptance tests. |
| I6 | PASS for independent bounded integration evidence, with final broad-gate limitation. Exact product probes and 32 tests pass. Root records failed-before-port evidence, builder156 tests and Pyright0; initial full gate had 12 failures/7551 passed/5 skipped, followed by ongoing corrections and rerun. This report does not turn that into a passing full gate or independently certify root's final lint/type work. Root must record exact final results and remaining failures. |
| I7 | PASS preservation; explicitly constrained review provenance. Verified both snapshot tar archives against every SHA-256 manifest entry. Intended archive29 and donor archive81 match; all81 donor current files remain unchanged. Target HEAD/branch remain intended checkpoint. No commit/reset/discard/archive performed by validator. Fresh review unavailable; reused independent validation is identified accurately. |

## Handoff review

`docs/reviews/transition-completion-handoff.md` gives useful bounded work. M owns manual-skip current-evidence reservation plus exact progression/terminal resolution/rearm, protecting target terminal IDs; G owns canonical graph continuation source evidence and preserves operator reopen/obligations/quiescence; O removes unused mutable adapters with scoped test migration and representative architecture counterexamples; A reconciles typed required-input readback with paired UI/backend requests; V owns full original acceptance and fresh review. Large shared files are limited by named functions, and dependencies prevent whole-file transplantation.

The leading `Current integration status` in the ledger now supersedes historical completed claims. The evidence README's previously missing link was rechecked after it landed. It clearly reports first-gate failure and does not certify original completion. Root will append final gate outcomes after its rerun; this report remains the independent bounded evidence above.

Independent production architecture scan also passed:

```sh
PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR=/tmp/transition-comparison-uv-cache uv run --no-sync python scripts/check_transition_ownership_boundaries.py
```

Result: `transition ownership boundary: passed`. This protects ordinary producer boundaries; it does not replace task O's remaining adapter cleanup or full runtime acceptance.
