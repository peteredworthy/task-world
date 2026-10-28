# Surface builder pass — G1, G4, G6

Worktree: `/Users/peter/code/task-world/worktrees/graph-only-cutover`.

## Boundary and preserved contracts

- Graph is the only execution model. `CreateRunRequest.execution_mode`, routine YAML `execution_mode`, and global `execution.default_execution_mode` retain only `Literal["graph"]` input fields so unsupported legacy/alias values cannot disappear through Pydantic's extra-field behavior. Their silent legacy normalization is removed.
- Runtime `Run`, API run/digest responses, CLI output, and UI types have no execution discriminator. `Run` forbids extra fields, including removed `execution_mode` input. The CLI no longer offers `--execution-mode` and its resume strategy accepts only `continue`.
- The create modal has no carrier picker. Run card actions use canonical pending action summaries; a configured/unreached approval gate is not evidence of an actionable decision. Graph approvals open the graph decision panel.
- Removed legacy-only RecoveryPanel, recover client/request/error types/hooks, manual step skip controls/client (routes were already absent), resume checkout-reset control/helper, and workflow clarification websocket adapters with no production event producers.
- Removed retirement predicates from fleet, repository, and cost-rollup queries after the persistence invariant landed. The lifespan drain no longer accepts untrusted legacy audit rows.
- CLI projection rebuild initializes/validates the supported DB and validates every stored workflow/graph event before any projection mutation. Unsupported facts are no longer swallowed.
- `is_graph_backed` remains meaningful: graph history exists, versus a valid graph draft that has not started. Digest UI describes those states and reports unavailable facts explicitly rather than displaying zero blockers/scheduler counts as complete information.
- Graph interaction contract `legacy` is separate and remains supported. Retired runner readback/operator-selected replacement, graph worktree merge/back-merge, finalization retries, and graph clarification flows remain intact.
- Aggregate usage display remains useful when current graph receipts contain totals without a per-model breakdown; it now says aggregate usage and never invents model prices.

## Failing evidence before implementation

All commands used `UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-graph-only-venv UV_CACHE_DIR=/private/tmp/task-world-fleet-uv-cache`.

- `uv run pytest -n 0 tests/unit/test_config_models.py::test_historical_routine_mode_is_rejected tests/unit/test_global_config.py::test_legacy_execution_configuration_is_rejected tests/integration/test_graph_run_start_routing.py::test_legacy_create_field_is_rejected_before_creating_a_run`: 3 failed. Both config validators silently accepted legacy; real API POST returned 201 and created a draft instead of 422.
- `npm test -- --maxWorkers=2 src/components/dashboard/__tests__/CreateRunModal.graphOnly.test.tsx`: failed because real rendered create modal offered a legacy button. This test uses real components/hooks and a real seeded QueryClient, without mocks.
- Later missing-current-evidence UI counterexample `RunEvidenceDigest.test.tsx::discloses unavailable current graph facts without presenting zero as a complete count` failed because unavailable data rendered `No blockers reported` and `0 blocked / 0 ready`; implementation now discloses unavailable.

## Passing evidence

- `uv run pytest --run-slow -n 0 tests/integration/test_cli.py tests/integration/test_graph_default_carrier.py tests/unit/test_run_factory.py tests/integration/test_api_runs.py`: **83 passed**. Includes real API rejection of explicit and embedded legacy values (even a graph request cannot override an invalid legacy routine), supported graph create/readback, real CLI creation/list/status routing/rejection, and a scripted no-model production GraphRunDriver workflow that completes ordinary, fan-out, auto-verify, and checklist-gated graph routines. Its observability case consumes real run/activity/trace/digest/graph APIs.
- `uv run pytest -n 0 tests/integration/test_cli_graph_only_storage.py`: **1 passed**. Real CLI rebuild refuses unsupported SQL events before clearing projection rows; original graph draft and both event rows remain intact.
- Full UI suite after initial surface changes: **515 passed**, 69 files. All graph decision UI-to-FastAPI probes and real graph readback proof passed. UI lint and typecheck passed.
- Digest unavailable counterexample after fix: **3 passed** in `RunEvidenceDigest.test.tsx`.
- The 121/122 earlier focused API/config/presenter run had only a stale test expecting removed `run_snapshot`; corrected to assert the absence of snapshot/discriminator fields. Final larger focused run pending below.

The parent owns independent validation, full repository gate, live persistence reset, and browser proof. This builder did not modify active state, commit, or perform main-checkout Git operations.

## Final pass reconciliation

- Larger focused surface run selected **163 cases**, with **161 passing** and exactly two obsolete historical-corruption digest fixtures failing after the shared completeness invariant correctly returned 503. Those fixtures were replaced with supported acceptance: 250 canonical current node events still produce bounded node payload windows; an oversized UTF-8 event is refused by the production writer before position advances and the digest remains readable.
- `uv run pytest -n 0 tests/integration/test_run_evidence_digest_api.py tests/integration/test_api_websocket.py`: **27 passed** after replacement. The 15 websocket transport tests now use retained worktree metadata events; unsupported workflow clarification payload tests were removed because graph clarification notifications have their independent live production path.
- `RunEvidenceDigest.test.tsx`: **3 passed**, including the added unavailable-current-evidence red/green case. Total expected UI suite is now 516 tests.
- Remaining parent work: independent validation, required full gate/architecture checks, disposable/browser fleet proof, and authorized backed-up live reset. Surface implementation has no known remaining gap.

## Maintenance startup closure

- Added `tests/integration/test_api_persistence_startup.py::test_maintenance_startup_refuses_unsupported_journal`. Its real maintenance lifespan initially accepted an unsupported `{}` journal (expected exception did not raise). The maintenance lifespan now calls the same staged journal validator with `validate_only=True` before yielding; it imports no history, starts no background work, and still disposes its engine.
- `uv run pytest -n 0 tests/integration/test_api_persistence_startup.py`: **1 passed** after the change. Focused API/config/state/CLI ruff checks passed. Fixed a repository-stats predicate-removal typo found by root pyright (`name()` to `name`).
