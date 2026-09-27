# Legacy removal ledger

This ledger tracks the deletion waves specified in `LEGACY_REMOVAL_PROMPT.md`.
All work is on branch `legacy-removal` in `worktrees/legacy-removal`. The live
`orchestrator.db` and run worktrees are outside this work.

## Baseline and Wave 0

| Measure | Starting state |
|---|---|
| Starting commit | `a4134972b250f4513b83ebcde49ecebd36daded0` |
| Non-legacy production importers of legacy modules | 65 (`legacy_deps.py --names`) |
| Import-linter forbidden import violations | 61 (includes indirect paths through package barrels) |
| `make test` | Pass: 7,649 Python passed, 5 skipped; 71 graph qualification passed; 504 UI tests passed |
| `uv run pyright` | Pass: 0 errors, 0 warnings |
| Graph-only deterministic smoke | Pass: `completed`, 7 finalized executions, 0 active leases, 0 owned processes |

Wave 0 adds the `import-linter` dev dependency and a forbidden-import contract
for graph packages against the initial `LEGACY_PREFIXES` inventory. The
contract is run manually until its violations reach zero. The review prompt,
decisions, and dependency report tool were copied into this worktree because
they were present only in the source checkout and are needed to execute the
work here.

No production code, tests, or routines have been removed in Wave 0.

### Open product decision

The create-run UI sends `execution_mode`. The dashboard, run detail, graph
panel, review, recovery and activity views read `run.steps[].tasks[]`. Wave 2c
therefore requires the owner's choice before graph run creation stops writing
those rows. The question is pending: retain the rows until the UI redesign, or
serve equivalent graph-derived data through the existing API response.

### Wave tracking

| Wave | Starting commit | Ending commit | Importers before → after | Deleted tests | Ported tests | Result |
|---|---|---|---|---|---|---|
| 0 | `a4134972` | pending | 65 → 65 | 0 | 0 | In progress |
