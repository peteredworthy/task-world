# Graph-only storage and recovery

The application has one execution model. Graph events own lifecycle, decisions,
runner attempts and finalization. Run metadata supplies configuration and
checkout locations. The store has no execution-mode discriminator, historical
snapshot expansion, legacy lifecycle replay, separate clarification rows or
retirement-ID exceptions. Graph drafts are valid before graph initialization.
A damaged initialized graph is unavailable, including fleet counts and attention;
missing authority is never a new draft or zero pending actions.
Current readers and startup recovery share scalar contiguity/high-water checks.
Recovery preserves retained evidence beyond a truncated stream instead of
replacing it with apparently healthy shorter views. Intact canonical history
can still rebuild missing disposable caches.

Database format **1** uses SQLite `PRAGMA user_version`. Initialization creates
the ORM schema only when the database is fresh. Existing files require the
supported marker, current tables/columns and supported canonical events.
Unmarked/unsupported files fail before requests are served. There is no upgrade,
automatic reset or legacy migration.

Every JSONL outbox record requires **`format_version: 1`**. The active journal
and all discovered range/hash segments are checked before import. Current graph
envelopes and supported metadata facts have distinct validation; old envelopes,
legacy snapshots/events, inconsistent identities, gaps and conflicting records
are refused. A failure leaves no partially imported operational store, even if
a caller catches it and commits. A populated SQL store remains authoritative,
but startup still checks its recovery inputs. Current graph projections and
runtime views recover through graph-owned replay rather than task hydration.

The graph interaction contract called `legacy`, graph runner process receipts,
usage semantics and retired-runner replacement rules are independent contracts.
Their retained names do not enable legacy execution. Replacement of an
unavailable runner still requires the operator's explicit selection.

## Reset disposable development history

Reset requires explicit authorization. Never use it to work around a failed
check. Validate the new implementation against disposable state first.

1. Resolve the actual launch configuration. `scripts/serve.py` uses
   `ORCHESTRATOR_DB_PATH` (otherwise the project database); journal resolution
   uses `ORCHESTRATOR_EVENT_JOURNAL_PATH` (otherwise the database directory's
   `.orchestrator/state/history.jsonl`). Check environment, `.env`, global
   configuration and process arguments. CLI `--db` does not configure `serve`.
2. Stop the normal server/supervisor and its verified owned execution processes.
   Confirm listeners and database writers are gone; do not signal unrelated
   Codex desktop processes based only on their names.
3. Back up the database, WAL/SHM sidecars if present, active journal, every
   discovered segment, delivery checkpoint, lock and rotation artifacts. The
   ordinary `db create-backup` command copies the database and records a marker;
   it is insufficient alone for this complete reset backup. A filesystem clone
   on the same APFS volume is a recoverable copy without doubling disk use.
   Verify a path/size/SHA-256 manifest and SQLite integrity of the backup.
4. Move the old database and all active recovery inputs into the backup's
   quarantine directory, outside discovery paths. Preserve existing backups,
   source repositories, routines, worktrees/files, artifacts, configuration,
   secrets and authentication. Do not delete worktrees to reset history.
5. Start normally. Initialization creates format 1 and empty supported state;
   verify health, fleet counts and the dashboard empty state. Exercise a
   disposable graph path without model transport, then remove its test history
   and verify restart does not restore old records.

Record the exact backup location, scope, manifest and observed results in the
[requirements ledger](requirements-ledger.md). Never restore legacy records
into the new operational store.

## Recover supported current graph history

Keep the server, supervisor and every database writer stopped throughout
recovery. A verified standalone format-1 backup can restore into a fresh target
or replace a safely closed existing target:

```bash
uv run orchestrator db restore-backup /path/to/backup.backup-meta.json --target-db /path/to/fresh.db
```

Restore validates the complete metadata and an isolated database copy before
replacing the target. Source database, metadata and target must be distinct
regular files; final symbolic links and hard-link aliases between these inputs
are refused. Parent directory aliases such as macOS `/tmp` are resolved to the
actual directory. A missing target is supported.
The target must also avoid the backup database's `-wal`, `-shm` and `-journal`
paths, even when those recovery companions do not exist.

Any source or target `-wal`, `-shm` or `-journal` directory entry causes refusal,
including orphan files, directories and dangling links. Restore never opens the
target to recover/checkpoint it and never deletes these recovery files. Retain
the original database and companions as evidence, verify that all writers have
stopped, and choose a fresh target path and a verified standalone backup. Do not
remove sidecars merely to make the command accept a path. Safety is checked
again immediately before replacement; this is an offline recovery contract,
not a concurrent-writer lock. Invalid metadata or an unsupported source leaves
the original target and backup unchanged.

Alternatively, restore versioned current journals into a fresh target:

```bash
uv run python scripts/restore_from_journal.py --db /path/to/fresh.db --journal /path/to/history.jsonl
```

Keep all segments beside the active journal and retain their names. An
unsupported-input error means stop and correct the chosen recovery source; do
not strip version fields, rewrite snapshots, skip records or edit a marker to
force acceptance. Startup recovery rebuilds disposable graph views from the
accepted current graph events. Missing canonical evidence remains unavailable.
