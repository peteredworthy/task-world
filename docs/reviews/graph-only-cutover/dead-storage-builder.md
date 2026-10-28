# Dead run execution storage closure

This pass closes the remaining dead creation-storage chain for G2/G3/G4 and
preserves the graph-derived public cursor for G5. The standalone CLI timeout
below was subsequently diagnosed and corrected; see
[lifecycle-smoke-builder.md](lifecycle-smoke-builder.md) for the measured cause,
red/green CLI qualification, and independent-validation handoff.

## Removed contracts

- Removed `Run.current_step_index`, `Run.transition_tracker`, `TransitionTracker`
  and its public export. Graph transition/decision events and their payloads
  remain authoritative and unchanged.
- Removed those two fields from `RunCreated`, `CreateRunCommand`, command
  construction, SQL projection, `RunModel` columns, repository hydration, and
  isolated fixture row construction. `CreateRunCommand` now refuses unknown
  fields, matching `Run` and `RunCreated`.
- Removed unused status-based repository queries `list_by_status`,
  `list_by_repo_and_status`, `list_liveness_records_by_status`, the
  `RunLivenessRecord` type/export, and the two dead `WorkflowService` wrappers.
  Current graph liveness enumeration remains available and obtains lifecycle
  state from graph facts.
- The projection-boundary Builder removed the matching materialized metadata
  tracker validation and SQL select in its owned files.

Public API, evidence digest, response schemas, UI, and CLI retain
`current_step_index`. Both API producers calculate it from canonical graph step
summaries; no execution cursor is persisted in creation metadata. Existing
ownership-checker examples still reject attempted legacy cursor writes.

## Behavioral evidence

Before deletion, all seven new counterexamples failed as expected:
`tests/unit/test_graph_run_metadata_contract.py` demonstrated that domain,
creation event, and creation command accepted each removed field, and a fresh
SQL database contained both columns. Log:
`/private/tmp/dead-storage-red.log`.

After deletion, the seven cases pass. The focused creation/event/repository/SQL
regression command passed **76 tests**:

```sh
UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-graph-only-venv \
UV_CACHE_DIR=/private/tmp/task-world-fleet-uv-cache \
uv run pytest -n 0 tests/unit/test_graph_run_metadata_contract.py \
  tests/unit/test_command_handlers.py tests/unit/test_pydantic_events.py \
  tests/unit/test_repositories.py tests/integration/test_repositories.py \
  tests/integration/test_database.py
```

Log: `/private/tmp/dead-storage-focused.log`.

A separate product usage command,
`uv run python /private/tmp/dead-storage-api-proof.py`, created supported run
metadata through `WorkflowService.create_run`, appended canonical planner graph
events, then called the real detail and evidence-digest HTTP routes. Both
returned **200**, both returned **current_step_index=1**, and detail reported
step completion `[true, false]`. The index therefore survives removal of the
stored cursor. Run: `metadata-cursor-5405f92c`; database:
`/private/tmp/dead-storage-api-proof-06a17187ecdf4cda9c93b03dc600e141.db`.
Output: `/private/tmp/dead-storage-api-proof.log`.

The broader graph API/history/decisions, decision-answer replay, FR02/03/06/07/
08/09/10/11, and event-log durability regression passed **132 tests** with
`--run-slow -n 4`. Log:
`/private/tmp/dead-storage-graph-regression-green.log`.

That run exposed and corrected fixture/assertion gaps rather than suppressing
failures: a raw runtime-observation row now follows canonical creation version
1; FR09 manually assembled dispatch fixtures seed real default agents; FR08
accepted repair payload assertions include canonical compound task identity;
FR09 compares the preserved original prompt receipt while positively asserting
its current task-progress enrichment. The historical-only duplicate workflow
creation fixture test was retired because unsupported legacy history is no
longer a supported read path. Current uninitialized graph drafts and strict
unsupported-history refusal retain direct coverage. Legacy tracker and dead
status-query tests were retired with their removed contracts.

Ruff passes for all files changed in this pass. The transition ownership
boundary command passes. The graph-projection boundary command was interrupted
at root's handoff request; root owns the final gate.

## Lifecycle product probe (superseded diagnosis)

Two invocations of the existing standalone no-model CLI reached its built-in
60-second outer timeout:

```sh
UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-graph-only-venv \
UV_CACHE_DIR=/private/tmp/task-world-fleet-uv-cache \
uv run python examples/recovery/deterministic_lifecycle.py \
  --workspace /private/tmp/dead-storage-graph-lifecycle
```

First retained database:
`/private/tmp/dead-storage-graph-lifecycle/lifecycle.db`; run
`stage3-deterministic-9973a3ae9968`; output
`/private/tmp/dead-storage-lifecycle.log`.

Second workspace was `/private/tmp/dead-storage-graph-lifecycle-seeded`;
database `lifecycle.db`; run `stage3-deterministic-19faa9821ece`; output
`/private/tmp/dead-storage-lifecycle-green.log` (the filename does not imply a
pass). Explicit agent seeding was briefly tried and then removed as redundant:
the production `seed_run` already seeds factory agents.

Real HTTP readback of the first retained database returned 200 for detail and
runtime health, with five `finalized_accepted` executions, zero active leases,
and graph position 222. It showed no `AgentNotFound` failure. Exact API readback
is retained in `/private/tmp/dead-storage-lifecycle-diagnosis.log`. No cause is
claimed by this original probe. A third public-workflow-function probe was interrupted at root's
handoff request; its disposable state is
`/private/tmp/dead-storage-lifecycle-workflow/lifecycle.db` and output
`/private/tmp/dead-storage-lifecycle-workflow.log`.

No main persistence, repository Git state, or commits were modified by this
pass. All runtime probes used disposable state.

Follow-up diagnosis proved that the public CLI's 60-second total timeout
cancelled healthy work before its existing 240-second outcome budget. The
unchanged direct lifecycle qualification passed in 127.74 seconds; the CLI
counterexample failed with return 2 / `TimeoutError` in 69.08 seconds. With a
300-second total budget, the CLI qualification passed in 58.22 seconds with all
exact candidate, mechanical-check, finalization, and quiescence assertions
retained. Production graph/runtime modules were unchanged. The full evidence
and remaining independent-validation handoff are in
[lifecycle-smoke-builder.md](lifecycle-smoke-builder.md).
