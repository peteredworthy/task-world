# Independent correction validation

Fresh validator; production source was read-only. All commands ran from
`/Users/peter/code/task-world/worktrees/graph-only-cutover` with
`UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-graph-only-venv`
and `UV_CACHE_DIR=/private/tmp/task-world-fleet-uv-cache`. All data was disposable;
no paid transport, actual development database, journals, reset, source worktree
or Git history was changed by this validator.

## Independent product probes

| Requirement | Exact command and observed product behavior | Evidence |
|---|---|---|
| G1/G3 | `uv run python /private/tmp/graph-only-correction-validation.py` invokes real `scripts/restore_from_journal.py --db <fresh> --journal <segmented-current>` in separate processes. Seven unsupported cases (nested legacy routine, malformed nested routine, missing env-file path, invalid usage, boolean execution budget, removed top-level legacy mode, completed creation) each returned exit **1**, with **0 runs / 0 events**. A valid earlier segment was present in every case. The same seven inputs through `bootstrap_from_jsonl`, catching the refusal and committing the caller transaction, also left **0 / 0**. | `/private/tmp/graph-only-correction-validation.log`; `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-validator-corrections-8a_qfgnu/results.json` |
| G2/G3 | Same command launches a fresh process that imports only `orchestrator.db` before `init_db`. It observed all **22** model tables, including `agent_configs`; imported runtime afterward; seeded a current graph at position **4**; observed **3** default agents; reopened using a new engine and read an **equal** projection. Supported graph draft restored through the CLI with **1 run / 1 event** and reopened successfully. A free-form interaction-contract value named `legacy` remained preserved. | Same correction log/results. |
| G2/G3 | `uv run python /private/tmp/graph-only-startup-backup-validation.py`: real normal and maintenance application lifespan both refused an unmarked historical database and a current-format journal containing nested legacy routine metadata **before yielding/serving**. Historical table and its one row remained; failed current import left **0 runs / 0 events**. Real `uv run orchestrator --json db restore-backup <metadata> --target-db <current>` returned **1** for the historical backup, with existing target SHA-256 unchanged. | `/private/tmp/graph-only-startup-backup-validation.log`; `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-validator-startup-velp8wr9/results.json` |
| G5 | Correction probe created a strict `FailureDiagnostic` with nonempty tuple evidence refs, serialized/deserialized its public `AgentErrorEvent`, appended it through the current event store, reopened the database, and read the equal event with tuple refs intact. | Correction log, `strict-diagnostic-json-persist-reopen` result. |
| G5 | `PYTHONPATH=/Users/peter/code/task-world/worktrees/graph-only-cutover uv run python /private/tmp/graph-only-runner-diagnostic-validation.py` used the repository's real/scripted recovery collaborator through production controller, dispatch executor and outbox recovery. Both environment and process failure reached recovered attempt / revoked lease / failed node. A new-engine `init_db` accepted the persisted store. Independently querying the real public `/api/runs/decision-environment-rejection/activity?event_type=agent_error&payload_mode=full` route returned **200**, preserving respectively `infrastructure_environment / resolve_environment` and `execution / retry_or_recover`, both `correction_allowed: false`. | `/private/tmp/graph-only-runner-diagnostic-validation.log`; `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-validator-runner-m7n0ydp1/results.json` |

The recovery probe imports scripted collaborators from a test module, but executes
production graph runtime and independently reads its persisted result through
the public API. It does not replace runtime with a successful stub response.

## Independent counterexample requiring another correction

G2 was still incomplete after the nested-event correction:

```sh
uv run python /private/tmp/graph-only-projection-refusal-probe.py
```

The probe creates a supported format-1 database, appends a valid current
`RunCreated`, and changes only disposable `runs.routine_embedded` to a routine
with `execution_mode: legacy`. The original canonical creation remains valid.
It then starts the real **normal** application lifespan and queries the real
API. Startup served; detail returned **200** and exposed the unsupported
routine; fleet returned **200**, `draft`, start available, and status/attention
complete. Log: `/private/tmp/graph-only-projection-refusal-probe.log`.

Owner notified immediately. A fresh builder is correcting semantic validation
of materialized metadata. This report does not mark G2 validated before an
independent rerun confirms refusal while preserving supported drafts.

The first independent validator also reported a full first-start path caveat:
a pre-seed `GraphFinalizationBaselineAccepted` could be mistaken for initialized
graph evidence and temporarily block the first lifecycle obligation with
`history_incomplete`. This is a G5 gap until the real API → worktree preparation
→ signal consumer → scripted graph completion path has clean proof. Removing
all initialized-graph evidence checks would not satisfy the corruption contract.

## Full-target deletion and documentation audit

- Production search found no retirement-policy file, `operational_run_predicate`,
  legacy snapshot expansion, `legacy_run_facts`, legacy run reset command or
  execution discriminator in runtime/state/frontend run models. The only
  execution-mode fields remaining are graph-only validation guards in API,
  routine and global configuration. The ORM has no legacy step/task/attempt or
  clarification tables. Workflow event deserialization has an explicit current
  metadata event map; unsupported event names fail. Current graph append,
  validated metadata append, startup, segmented import, SQL backup restore and
  projection rebuild have explicit refusal boundaries.
- Remaining `legacy` names match the live graph interaction, runner receipt,
  cache/usage and worktree contracts documented in `retained-contracts.md`.
  They do not select or recreate legacy run execution.
- Graph lifecycle ownership remains in graph service/commands and events.
  Readback uses bounded health and explicitly unavailable current evidence;
  query access no longer filters individual historical IDs.
- `AGENTS.md`, the storage/recovery procedure and architecture's storage section
  describe format 1, refusal instead of migration, segmented atomic validation,
  graph-owned recovery, environment-based path discovery and complete backups.
  The procedure correctly distinguishes a single SQL backup from the complete
  database/journal backup needed for the authorized reset.
- Concrete obsolete review-event references were found in architecture lines
  978 and 1423 (`BackMergeCompleted`, `AgentFixStarted`, `AgentFixCompleted`);
  owner notified for removal. No actual reset/backup outcome is claimed here.

The other independent validator owns the live HTTP/Chrome lifecycle, decisions,
fleet and segmented graph recovery evidence in `independent-validation.md`.
That report plus the proofs above cover distinct requirements; a passing unit
suite alone is not treated as product proof.

## Supporting checks and acceptance state

Each exited **0** on the inspected tree:

```sh
uv run python scripts/check_module_imports.py
uv run python scripts/check_graph_lifecycle_boundaries.py
uv run python scripts/check_graph_projection_boundaries.py
uv run python scripts/check_transition_ownership_boundaries.py
```

Root owns the final foreground `make test` gate after all corrections. At this
point G1/G3 and the corrected schema-registration/diagnostic parts of G2/G5 have
independent product evidence. G2 materialized metadata, G5 first-start proof,
final documentation reconciliation and final gate still require closure. G8
has not been performed and remains gated on those closures.

## Correction reconciliation

The materialized-metadata correction was independently verified after the
builder completed it:

```sh
uv run python /private/tmp/graph-only-projection-correction-validation.py
```

Exit **0**. A supported uninitialized current draft served detail **200/draft**
and fleet **200**, with complete status/attention. Changing only its
materialized embedded routine to `execution_mode: legacy` then caused **both
normal and maintenance startup to refuse before serving**, with explicit
`Unsupported materialized run metadata` / graph-only literal validation.
The same valid canonical creation remained in the store. Evidence:
`/private/tmp/graph-only-projection-correction-validation.log` and
`/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-validator-projection-corrected-n2_2pv6o/results.json`.
This closes this validator's concrete G2 materialized-row finding; required
final checks still belong to root. The obsolete review-event documentation
references identified above have also been removed by root.

Remaining at this handoff: G5 first-start baseline false-positive correction
needs fresh independent product proof, and final deletion cleanup / full gate
needs its own final validation. Root is additionally pruning unused internal
historical transition/cursor and raw-status filter helpers; this validator has
not reviewed those future edits. G8 remains unperformed by this validator.
