# F01 / R01 — current graph readback

Implemented in the isolated architecture follow-through worktree; no commit,
live database changes, migration code or paid model transport.

## Contract and changes

- `/api/runs/{id}/trace` now returns canonical graph runner executions, newest
  first, with explicit availability, `graph_position`, `has_more` and exclusive
  `next_before` cursor. `limit` is constrained to 1–100 (default 50). Each entry
  identifies its execution/node/lease, baseline timestamp/position, latest
  recorded boundary, explicit ownership, and available labels. Finalization is
  an execution receipt, not a claim that its task passed verification.
- `graph_runtime/execution_history.py` reads scalar canonical event fields.
  Baselines, latest facts and node labels are bounded queries; manifests and
  checkpoints are never loaded or replayed. Repeated executions of one node
  remain separate. Canonical `node_usage_recorded` facts are deduplicated by
  immutable usage identity and aggregated per execution with completeness and
  unavailable cost when rates are missing. No usage facts means `usage: null`.
- Run detail and evidence digest use the same bounded graph step/task summary.
  Missing, stale, invalid or truncated summary state exposes unavailable/null
  counts rather than invented zero or pending counts. The digest now uses the
  existing maintained graph summary (not the full projection checkpoint); its
  bounded-read regression was updated to protect that distinction.
- Activity and SSE use embedded routine labels plus explicit `(step_id,task_id)`
  ownership. Task-only output is labeled only when its owner is unambiguous.
  They no longer inspect deliberately empty hydrated `Run.steps`.
- History UI displays worker/verifier/planner execution receipts, retained usage,
  pagination and unavailable states, and opens the actual graph node evidence.
  It labels node evidence as current because one node may have multiple
  executions. It polls every ten seconds for nonterminal statuses and stops at
  completed/failed/cancelled. Historical prompt/tool transcripts are explicitly
  unavailable. Existing node usage is now rendered instead of claiming it is
  universally unavailable.
- Removed legacy attempt trace presenter/schemas, normalization client, dead
  task detail/prompt/log read clients, log hooks/renderers/accounting and orphan
  backend task/attempt read-response schemas. Current graph node evidence and
  separately used task-action clients remain.
- Removed run metric fallback through empty legacy attempts and guessed model
  pricing. Maintained duration/action aggregates survive missing usage. Missing
  usage/rates means cost unavailable; a captured zero cost remains zero.

F03 supplies explicit ownership on all initial task-owned nodes and retains it
in bounded node read models. F01 uses those fields and never parses a region ID.

## Baseline and counterexamples

With `UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src` and
`uv run --no-sync --offline`:

1. Baseline: schema presenter, digest presenter/API and the original production
   graph observability test: **36 passed**.
2. Added the intended API parity assertions to the real driver integration.
   Before implementation, the completed graph returned the legacy trace shape:
   `KeyError: availability`; previous recovery evidence records `attempts=[]`.
3. Parent gap check found the related aggregate-metrics fallback. Added
   `test_current_run_aggregate_timing_survives_missing_model_usage` before fixing
   it: actual detail API returned duration **0 instead of 741 ms** (and erased
   seven recorded actions).

## Regression evidence

The focused command was:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src uv run --no-sync --offline pytest --run-slow -n 0 -o cache_dir=/private/tmp/task-world-architecture-pytest-cache tests/unit/test_run_schemas.py tests/unit/test_graph_readback_labels.py tests/unit/test_run_evidence_digest_presenter.py tests/unit/test_token_fallback_from_entries.py tests/integration/test_graph_history_api.py tests/integration/test_graph_default_carrier.py::test_graph_run_observability_parity_through_run_apis tests/integration/test_run_evidence_digest_api.py tests/integration/test_api_activity.py tests/integration/test_graph_activity_stream.py
```

Result: **70 passed**. It covers real graph completion; trace pagination;
worker/verifier identity and usage; detail/digest parity; paginated/SSE titles;
draft versus unavailable history; invalid cursor/page limits; truncated-summary
unavailability; and retained metrics without legacy hydration. It includes the
existing graph activity, clarification, process-exit and archival detail tests.
New deterministic Python graph acceptance tests carry `graph_qualification`.

UI command:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache npm --prefix ui test -- src/components/detail/__tests__/RunTraceExplorer.test.tsx src/components/dashboard/__tests__/RunEvidenceDigest.test.tsx
```

The history tests spawn the real disposable production graph/API probe and
render its exact serialized responses, including separately fetched pages and
current node evidence; they do not stub HTTP success or invent an attempt DTO.
Additional checks: focused Pyright, Ruff, UI TypeScript and `git diff --check`.
Final UI result: **5 passed**; focused Pyright: **0 errors**. The full merged
gate and fresh independent validator remain parent-owned.

## Product proof

[readback-proof.json](readback-proof.json) contains a fresh independent invocation:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline python tests/integration/graph_readback_probe.py --output docs/reviews/architecture-followthrough-2026-10-01/readback-proof.json
```

The probe uses disposable Git and SQLite, production compiler/driver/dispatcher/
submission/finalizer, and two scripted runner executions. Each HTTP read is
asserted 200. It retains detail, full and paged trace, digest, activity and node
responses. Observed: completed run, worker then verifier dispatch; two finalized
execution receipts; one completed task in detail and digest; both activity
outputs labeled “Task 1” / “Step 1”; first page `has_more=true`, second false.
The scripted runners record 13 input and five output tokens each; trace shows
those execution-bound facts and missing model pricing remains unavailable.
The probe can also `--serve PORT` for browser inspection of the same isolated
app. This demonstrates deterministic infrastructure, not model reliability.


## Integrated UI gate follow-through

The first full UI gate exposed nine obsolete test fixtures: seven task-card
cases injected legacy attempt DTOs through mocked hooks, and two graph/activity
cases supplied slash-derived regions without the current explicit owner fields.
No product defect was demonstrated by these failures.

Replaced all seven task-card hook mocks with current node-evidence assertions.
Both task-card and trace tests execute the disposable production graph/API probe
through `ui/tests/graphReadbackProof.ts`, then supply its exact serialized node
response to a real QueryClient. Coverage now checks execution identity, role and
state; recorded token/action/duration facts; accepted outputs, file evidence and
input identities; retained prompt context; partial evidence; and explicitly
missing usage, prompt, output and file evidence. Bounded/missing cases modify
only the relevant response fields. There are no mocked hooks or transports in
these tests.

Graph/activity fixtures now provide explicit `step_id` and opaque
`task_region_id`. Tests still assert graph-node selection, correct worker and
verifier output under repeated task IDs, and preservation of ambiguous output
outside both cards. Historical-owner-unavailable coverage remains separate.

Validation:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache npm --prefix ui test -- tests/components/TaskDetailCard.agent.test.tsx src/components/__tests__/GraphPanel.activity.test.tsx src/components/detail/__tests__/RunTraceExplorer.test.tsx
npm --prefix ui run lint
npm --prefix ui run typecheck
git diff --check
```

Result: **17 tests passed across three files**; lint, TypeScript and diff checks
passed. These repairs changed test fixtures/helpers only. The parent owns the
final integrated gate and shared requirement ledger.
