# I2 selective integration builder report

Target `/Users/peter/.codex/worktrees/transition-completion/task-world`, preserving dirty `codex/transition-completion`; donor `/Users/peter/.codex/worktrees/transition-ownership-completion/task-world` read-only. Binding criteria were `/tmp/transition-integration-criteria.md` I1–I7, not full original completion. I read target AGENTS and the comparison. No commits, resets, archives, donor writes, live system access, or paid transport.

## Integrated I2 functionality

- `StepRepeated` records typed, deep-copied repeat identities/configuration/item variables. Mechanical projectors remove original tasks/step, reorder later steps and materialize copies using the existing accepted-snapshot projection adapter. Both runtime and fresh-history replay preserve expansion.
- `RunStepAdvanced` records nonadjacent configured destinations explicitly. `RunStepBackward.reset_steps` records exact deep-copied task/checklist/attempt/step resets. Histories without reset payload keep previous projection semantics.
- `_apply_configured_transition` now uses frozen `decide_transition_conditions`, which copies its run before changing the tracker. `evaluate_condition` consumes explicit file facts and performs no filesystem I/O. Removed only the obsolete public `evaluate_transition_conditions`; other target compatibility adapters remain for bounded I4 cleanup.
- Duplicate next/last condition evaluation was removed from `_progress_step_copy`; its loop head now expands repeats before evaluating each item's condition. Exact StepCompleted then rewind ordering replaces filtering away earlier accepted completion facts.
- Shared async `workflow/artifacts/conditions.py` observation is threaded through target initial progression, both verification preview and guarded redecision, force acceptance, script completion, fanout completion, recovery skip/abandon and manual-skip progression.
- Added `_apply_initial_step_progression` after accepted START, using the target's `_reserve_and_reload_legacy_run` and existing `_persist`; no-routine runs retain their old flow. Added an optional error_detail argument to the existing buffered run policy adapter to preserve condition diagnostics.

The target's failure dispositions, fanout expansion/admission policy, executor safety, two-phase verification/reload logic, graph-admitted paths, durable terminal effect IDs/recovery episode handling and external-result receipt revalidation were preserved. No whole service, engine, policy or projector module was replaced. `/tmp/port_i2.py` and `/tmp/port_i2_tests.py` retain the scripted, scoped transfer process.

## Tests transferred/adapted

`tests/integration/test_legacy_progression_persistence.py` contains six portable donor cases, with its verifying-run fixture made local rather than importing an unrelated donor suite. It proves consecutive expansion and per-item conditions, original/future task rejection, fresh SQLite replay, verification/force-accept/recovery artifact rewinds, entering repeats after verification, and persisted forward destination. The known unresolved donor manual-skip completion case was not activated as part of I2; root retains its source/reproduction in handoff.

`tests/unit/test_legacy_progression_facts.py` proves deterministic copied expansion facts and unauthorized repeat/forward producers. `tests/legacy_decision_helpers.py` retains donor fixture-only adaptation for pure APIs. Existing target backward-transition tests retain reset assertions, but now expect exact StepCompleted then RunStepBackward with reset payload. Their file-dependent evaluator fixtures read observations in test code, not production policy.

## Exact validation

All commands ran from target with `UV_CACHE_DIR=/tmp/transition-integration-uv-cache` and `uv run --no-sync`.

1. Before production port: `pytest -n 0 -q tests/integration/test_legacy_progression_persistence.py --tb=short` → **6 failed**. Missing repeat copies; artifact verification/force/recovery incorrectly completed; repeat-on-entry incorrectly completed; forward index 1 instead of 2. Log `/tmp/transition-integration-i2-before.log`.
2. Same command after port → **6 passed**, 1.11s.
3. `pytest --run-slow -n 0 -q tests/integration/test_legacy_progression_persistence.py tests/integration/test_conditional_steps.py tests/integration/test_repeat_for_edge_cases.py tests/integration/test_projection_recovery.py tests/unit/test_backward_transitions.py tests/unit/test_repeat_for_expansion.py tests/unit/test_legacy_step_decisions.py tests/unit/test_legacy_progression_facts.py --tb=short` → **156 passed**, 6.10s. Log `/tmp/transition-integration-i2-focused.log`.
4. `PYTHONDONTWRITEBYTECODE=1 ... python /tmp/transition_compare_tests.py /Users/peter/.codex/worktrees/transition-completion/task-world` → **21 passed / 125 deselected**, 12.15s; the protected target safety cases. Log `/tmp/transition-integration-i2-safety.log`.
5. Identical portable production probe `PYTHONDONTWRITEBYTECODE=1 ... python /tmp/transition_compare_behaviors.py` → repeat 2/original start409; forward index2; unresolved-artifact backward ACTIVE index0 with both tasks pending; clarification and approval interventions preserve manual pause and diagnostics. Manual-final-skip remains ACTIVE with no continuation signal, explicitly unresolved. Log `/tmp/transition-integration-i2-portable.log`.
6. Final focused `pytest -n 0 -q tests/integration/test_legacy_progression_persistence.py tests/unit/test_legacy_progression_facts.py --tb=short` → **9 passed**, 2.74s.
7. Portable durable-terminal probe `PYTHONDONTWRITEBYTECODE=1 ... python /tmp/transition_compare_terminal.py` → canonical environment **VALUE=repaired**, snapshot count6. Log `/tmp/transition-integration-i2-terminal.log`.

Affected-file format completed. Root owns current integrated lint/types/architecture, clarification tests, full gate results and any broad failures. Earlier test failures during this port were resolved: two obsolete single-rewind-event assertions updated to exact ordered facts; target buffered run adapter lacked a diagnostic keyword, so a compatible optional argument was added and portable manual start rerun successfully.

## Remaining scoped handoff

I2 is implemented with public/replay evidence; this does not claim original R1–R8/F1–F8 completion. Retain root's bounded tasks for manual-gate signal rearming/final completion, graph automatic continuation ownership, broader obsolete adapter removal/checker reconciliation, UI/request availability and full acceptance. The added initial progression applies at START; any later approval/manual-gate continuation must be completed through the owning accepted signal contract, preserving target approval-origin protection.

### Full-gate fixture repair (seven attempt fixtures)

Parent's full `make test` identified seven tests whose BUILDING/VERIFYING tasks omitted the accepted attempt required by the task owner. Scoped script `/tmp/fix_integration_attempt_fixtures.py` added `current_attempt=1` and a real timestamped `Attempt` to two checklist-gate cases in `tests/unit/test_task_transitions.py`, the no-verification reason case in `tests/unit/test_config_models.py`, and four successful completion/checkout-cleanup cases in `tests/integration/test_completion_integration.py`. Behavioral assertions and production policy remain unchanged.

Validation from target:

```text
UV_CACHE_DIR=/tmp/transition-integration-uv-cache uv run --no-sync pytest --run-slow -n 0 -q tests/unit/test_task_transitions.py tests/unit/test_config_models.py tests/integration/test_completion_integration.py --tb=short
80 passed in 1.89s
```

No active processes remain from this role.
