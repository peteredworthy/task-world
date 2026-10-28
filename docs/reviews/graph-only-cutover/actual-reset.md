# Actual development-state reset

The user explicitly authorized this backed-up reset after disposable validation and required gates. Final `make test` passed6,427 Python/5 skipped,213 graph qualification and516 UI tests with lint/typecheck. Static checks and independent product validation also passed before active history was moved.

## Verified backup and scope

Backup: `/Users/peter/code/task-world/.orchestrator/backups/graph-only-cutover-20261028T132148Z/`.

`manifest.json` records **179 files /69,634,653,775 bytes**: the configured7,196,573,696-byte database, all176 active/range/hash JSONL journals, journal delivery checkpoint and lock. No WAL/SHM sidecars were present. Environment/dotenv/global configuration discovery found no database or journal override. Older inactive backups remain untouched.

Each original and APFS-cloned copy had matching SHA-256 and stable size/mtime. Backup SQLite integrity returned **ok**. The script rechecked open persistence handles and exact scope before moving anything. Original inputs now reside in `quarantined-originals/`; the separately verified clones remain in `verified-copy/`. The manifest phase is `quarantined`. No old active recovery input remained before normal startup.

Private execution logs: `/private/tmp/graph-only-actual-backup.log`, `/private/tmp/graph-only-actual-quarantine.log`. The source-application receipt is `/private/tmp/graph-only-source-application.json`; the initial application verified207 changed paths/13 deletions with no concurrent checkout conflict. Final documentation is synchronized using that trusted receipt. Only deltas from the preserved starting overlay were applied; no main-checkout Git command was used.

## Fresh actual application

The actual normal supervisor/backend was started on127.0.0.1:8000 using the main source and environment, with the UI on127.0.0.1:5173. Startup explicitly logged that an empty run database retains existing checkouts. It initialized supported fresh persistence rather than importing quarantined history.

`/private/tmp/graph-only-actual-api-first.json` records real health **200/ok**, fleet **[]**, total/fleet/running/unknown-attention counts **0**, both completeness flags **true**, `has_more:false`, and a formerly retired legacy ID **404**.

Preservation checks compare private before/after hashes of configuration/secrets/authentication and inventories of9 repository entries,25 routine entries and59 worktree entries. All match. Per-run home env snapshot inventory remains empty. Reset operations touched only the manifest's persistence paths; no worktree files or source repositories were deleted.

## Restart and post-reset graph proof

The first actual supervisor exited0 on normal interruption; its server lock was released. A new normal supervised backend started against the same fresh state. `/private/tmp/graph-only-actual-api-restart.json` again records healthok, empty fleet, all counts0, complete status/attention and old-run404. Old quarantined journals did not reappear. Preservation hashes/inventories still match after this restart. Final server/UI logs are `/private/tmp/graph-only-actual-server-restart.log` and `/private/tmp/graph-only-actual-ui.log`; both services remain running.

After reset, the documented command ran from the cutover worktree using a new disposable workspace:

```bash
uv run python examples/recovery/deterministic_lifecycle.py --workspace /private/tmp/graph-only-post-reset-smoke-20261028T1324
```

Exit0. Run `stage3-deterministic-693a694e58d8` completed graph/workflow with7 finalized **scripted** phases, exactly `stage3-smoke.txt`, clean checkout, all mechanical/final checks and completion passed. Public readback has0 active/suspended leases,0 owned processes,0 pending outbox and no unfinished nodes. JSON evidence: `/private/tmp/graph-only-post-reset-smoke.json`; diagnostic log: `/private/tmp/graph-only-post-reset-smoke.log`. No paid model transport was used. Its isolated Git/SQLite files did not add history to the actual app.

Independent validation confirmed all179 verified/quarantined files and their sizes, sampled active-input SHA matches in both copies, protected-file hashes and directory inventories, and the actual restarted API. Chrome visibly displayed “Running across fleet:0 · Matches:0 · Displayed:0” and “No runs exist yet. Create a run” after the second normal restart. The dashboard tab is marked as a deliverable and left open. See `final-validation.md` for the independent G8 evidence. All G8 acceptance criteria are validated; no remaining gap is recorded.
