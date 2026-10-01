# Astra v15 independent review evidence

Run from the implementation worktree, with `PYTHONPATH=.` and `PYTHONDONTWRITEBYTECODE=1`; Python commands use `UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync`.

Source texts are stored as `.py.txt` / `.ts.txt`. Copy the own-probe files to `/private/tmp/astra-v15-review/` with their original `.py` / `.ts` suffix before executing; their retained output paths are there. No production or original review evidence should be overwritten. Outputs below are fresh reviewer runs, even when an inspected earlier program was reused.

- `python cross-region.py` creates disposable real DBs, accepts both actual worker callbacks and reads the real API/full nodes before/after both rebuild owners. `cross-region.json` is raw API/event evidence. The draft missing-file-state rejection is intentionally preserved separately.
- `python lifecycle-diagnostic.py` runs production decision-v1 lifecycle with a logging Handler (no patching), captures ERROR records/tasks/thread observations, and returns final evidence. It requires ordinary local subprocess/Git permissions; no models. `lifecycle-diagnostic.json` includes exact workspace/result.
- `python core-probe.py.txt`, `qualification-probe.py.txt`, `import-probe.py.txt WORKTREE` repeat the inspected core/route/fresh-import programs. `core.json`, `qualification.json`, `import.json` retain results; paired `.log` files retain stderr.
- `python a02-probe.py.txt`, `a04-probe.py.txt`, and `a03-fields.py` exercise public node semantics, historical API readback and phase-field omissions. The last imports `/private/tmp/astra-v15-review/a03.py` from the retained phase program.
- `python reused-cycle.py.txt`, `current-counter.py.txt`, `old-cache.py.txt` invoke the inspected current callback/maintained API/owner rebuild probes. Raw `.json` responses and `.log` stderr are retained.
- `python expected-values.py` applies separate exact expectations to the actual JSON outputs; see `expected-values.json`.
- `ui/node_modules/.bin/esbuild /private/tmp/astra-v15-review/render.ts --bundle --platform=node --jsx=automatic --outfile=/private/tmp/astra-v15-review/render.cjs`, then `node /private/tmp/astra-v15-review/render.cjs` renders actual RunBoard from cross-region API responses. `render.json` contains HTML. Compiled bundle omitted. Initial classic-JSX build failure is retained separately.

Fresh foreground tests (each with `uv run --no-sync pytest --run-slow -n 0 -p no:cacheprovider`):

1. `tests/integration/test_graph_progress_retry_ownership.py tests/integration/test_graph_progress_failure_ownership.py tests/integration/test_route_cache_isolation.py tests/integration/test_codex_owned_process.py tests/integration/test_clarification_continuation_acceptance.py tests/unit/test_graph_task_work_ownership.py` —61 passed; `regression.log`.
2. `tests/integration/test_graph_decision_runtime.py::test_cli_subprocess_reaches_configured_mcp_scope_and_joins_owned_process tests/integration/test_decision_recovery_crash_matrix.py::test_decision_v1_crash_after_witness_replays_finalization_once tests/integration/test_decision_recovery_crash_matrix.py::test_cancel_signal_commit_is_serialized_with_finalization_commit tests/integration/test_decision_recovery_crash_matrix.py::test_restart_drains_exact_owned_writer_before_recovery_capture tests/unit/test_make_graph_runner.py` —6 passed; `submission-process.log`.

Source snapshots cover exactly the1174 final-gate15 files and agree before/after. `retained-ui-binding.json` separately confirms378 UI files unchanged from gate8 browser-tested source. No databases, artifacts/CAS blobs, compiled bundles or copies of large journals are included. Full original proof attribution and limits are in the review report.
