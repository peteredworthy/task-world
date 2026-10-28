# Persistence correction builder evidence

Functional rows: **G2** (complete supported schema, refusal before use), **G3** (atomic recovery and semantic creation validation), **G5** (current failure diagnostics and recovery).

The independent validator found that a current journal envelope could carry a draft `run_created` with an embedded routine declaring `execution_mode: legacy`. The outer event accepted that dictionary without applying `RoutineConfig`. It also found that importing only `orchestrator.db` and calling `init_db` in a fresh process omitted the runner-owned `agent_configs` table; importing graph runtime afterward made the already-stamped database incomplete. The first full integration audit additionally exposed strict tuple diagnostics being validated as Python dictionaries after JSON decoding, dropping public `agent_error` receipts during recovery.

## Counterexamples before production edits

Command (all commands ran in the graph-only-cutover worktree with `UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-graph-only-venv` and `UV_CACHE_DIR=/private/tmp/task-world-fleet-uv-cache`):

```sh
uv run pytest -n 0 tests/unit/test_graph_storage_contract.py tests/integration/test_jsonl_bootstrap.py tests/integration/test_decision_recovery_crash_matrix.py -k 'segmented_import or nested_legacy or standalone_database or retains_legacy_interaction or noncorrectable_environment_rejection or noncorrectable_runner_failure' -q
```

Result: **13 failed, 3 passed, 36 deselected**, `/private/tmp/graph-only-persistence-correction-red.log`. Failures showed nine unsupported semantic creation cases importing successfully, nested legacy creation accepted on marked-database reopen, standalone initialization missing `agent_configs`, and both noncorrectable recovery paths lacking their public error receipt. The import cases retain a supported earlier segment and catch the refusal before committing the caller's transaction, so a later successful refusal must leave both `runs` and `events_v2` empty.

## Correction

- `db/format.py` applies existing domain schemas to embedded routines, routine source, runner type, merge strategy, environment specs, usage, transition/time metadata and bounded run policies. JSON-shaped nested data remains intact; validation does not rewrite the routine or convert its execution mode. Free-form routine inputs remain free-form, including values named `legacy`.
- `db/access/connection.py` loads public `runners.AgentConfigModel` before metadata creation, format stamping or schema comparison. The runtime import avoids the `db`/runner initialization cycle. The format marker write is the explicit static `PRAGMA user_version=1`, covered by the marker test and accepted by transition ownership checks.
- `workflow/events/__init__.py` validates normalized serialized JSON through `model_validate_json`, preserving strict diagnostic tuple wire semantics and existing retired-runner normalization. Graph envelopes/payloads use the same JSON validation mode.
- `config/__init__.py` exports the existing `EnvFileSpec` domain schema instead of bypassing the public module boundary.

No live persistence, server process, worktree or Git history was changed by this pass. No migration or compatibility schema registry was added.

## Supporting regression and checks

```sh
uv run pytest -n 0 tests/unit/test_graph_storage_contract.py tests/integration/test_jsonl_bootstrap.py tests/integration/test_decision_recovery_crash_matrix.py -q
```

Result: **52 passed in 38.06s**, `/private/tmp/graph-only-persistence-correction-green.log`. Includes fresh subprocess initialization before graph/runtime imports, no-model graph seeding, all three factory agents, and supported database reopen. Also includes current graph draft import/reopen and both real noncorrectable error/recovery workflows.

Scoped `uv run ruff check` and `uv run pyright` passed. `uv run python scripts/check_module_imports.py` and `uv run python scripts/check_transition_ownership_boundaries.py` passed. The full repository gate remains the root agent's integration responsibility after these edits.

## Product usage proof

```sh
uv run python /private/tmp/graph-only-persistence-correction-probe.py
```

The probe invokes the maintained `scripts/restore_from_journal.py --db ... --journal ...` product command in fresh subprocesses, then reopens each disposable store:

- Mixed segmented journal: supported graph creation followed by nested legacy routine creation; restore **exit 1**, **0 runs**, **0 events**, complete `agent_configs` table present.
- Current graph draft: restore **exit 0**, **1 run**, **1 event**, complete `agent_configs` table present, supported reopen succeeds.

Evidence: `/private/tmp/graph-only-persistence-correction-product.log`. Disposable artifact directory: `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-persistence-correction-v37upg52`.

These results support G2/G3 and the diagnostic recovery portion of G5. Independent validator reconciliation and the final full gate remain required before those ledger rows are marked validated.
