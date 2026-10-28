# Persistence Builder evidence

Ownership: `db/`, workflow event definitions/registry/exports, run creation metadata, and persistence regression coverage. No active application state changed.

## Deletion boundary

Removed the operational retirement policy, 58-ID list and all repository predicates. Deleted `RunCreated.run_snapshot` expansion and execution-mode discriminator in ORM/repository/creation metadata. Removed dead step/task/checklist/fan-out/lifecycle event definitions, aliases, registry entries and exports, parent oversight replay constants/projector, legacy clarification tables/repository/mutations, reset-only worktree events (no live graph caller), and unused direct `save_run`/`delete_run`/inverse-model compatibility helpers. The remaining metadata, runner output/error, worktree commit/creation, review, merge receipt, signals and graph runtime events have current graph consumers. Clarification authority remains the graph envelope/payload registry; the unused workflow clarification bridge events were removed with the API builder.

## Storage contract

`db/format.py` owns `DATABASE_FORMAT_VERSION = 1`, `JOURNAL_FORMAT_VERSION = 1`, typed `JournalRecord`, `UnsupportedPersistenceFormatError`, and `validate_stored_event`.

- Fresh empty SQLite is initialized and stamped with `PRAGMA user_version=1`.
- Existing nonempty unmarked/other-version databases are refused before `create_all`; marked databases require the current table/column set and every stored event to validate.
- Every journal record requires `format_version: 1`, a positive strict integer position, typed identity/timestamp/payload and a supported event model. Graph aggregates validate as `EventEnvelope` plus canonical payload model and schema version 1; workflow event names never decide graph shape. Graph `clarification_requested` validates through graph payloads, with the removed workflow event refused.
- `RunCreated` forbids unknown fields, including either mode or a snapshot. Non-draft creation is refused by the stored-event boundary.
- Bootstrap stages every discovered segment and active file before operational writes. It rejects malformed/unknown records, conflicting global positions, duplicate creation, incomplete graph sequences and missing creation metadata. A savepoint makes insertion/projector failure atomic even if callers catch it and commit. Identical rotated overlaps deduplicate. Current graph versions preserve envelope positions.
- Populated stores still validate journals. `validate_only=True` validates maintenance startup without importing or starting recovery.
- Workflow append validates the complete supplied batch before staging rows and projects validated typed models. Removed event names cannot enter through arbitrary workflow event instances.
- Backup restoration validates an isolated candidate before replacing its target; refusal leaves the target intact. No migration or automatic reset was added.
- Journal delivery checkpoints now store one verified prefix (checkpoint version 3); legacy adoption/deferred audit machinery is removed.

## Behavioral counterexamples and regression evidence

Before implementation, `tests/unit/test_graph_storage_contract.py` produced 8 expected failures: unmarked DB accepted/modified, no explicit marker, removed creation fields accepted, mixed segmented current-envelope legacy imports accepted, unversioned journal accepted.

After implementation, focused persistence command (including slow durability cases) passed 122 tests. Expanded storage negatives reached 20 passing cases, including current-envelope legacy payloads, unknown formats/types, marked DB poisoned history, append batch refusal, conflicting positions, populated SQL with unsupported recovery inputs, projection failure followed by caller commit, validation-only maintenance, and graph clarification shape.

The focused source pyright check over `db/`, workflow events and run lifecycle passed with 0 errors. Ruff check passed for owned code; formatting applied.

Current graph recovery regression uses the actual graph creation/write path: canonical run metadata append, `seed_run`, `GraphController.accept_run`, forced outbox rotation, fresh database bootstrap, `GraphEventStore.read_run` equality, repository lookup of a formerly retired ID, and `init_db` reopen. `tests/integration/test_graph_run_identity.py` uses the real ASGI fleet API with three current drafts (two former retirement identities), checks pagination/counts, and reads every listed ID via `/api/runs/{id}`. A combined run of that API case, expanded storage negatives and slow event durability passed 32 tests before the last two storage cases were added.

The final repository gate, independent validation and live backup/reset are parent responsibilities; this Builder does not claim those complete.
