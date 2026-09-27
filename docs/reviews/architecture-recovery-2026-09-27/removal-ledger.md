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
| 0 | `a4134972` | `79d086e2` | 65 → 65 | 0 | 0 | Passed; pre-commit hooks passed |
| 1 | `79d086e2` | pending | 65 → 48 | 0 | 0 | `make test`, Pyright, Ruff, boundary checker passed |

## Wave 1: shared modules moved

The dependency report measured 65 non-legacy production importers before the
moves and 50 after the code moves. Refining `LEGACY_PREFIXES` to classify
`api.mcp.graph_dispatcher` and `runners.runtime.monitor` as shared leaves 48.
The import-linter violations fell from 61 to 57. The moves are:

| Old path | Shared home | Reason |
|---|---|---|
| `runners/execution/usage.py` | `runners/usage.py` | Graph dispatch and the legacy phase handler use the same usage extraction. |
| `runners/execution/output_batcher.py` | `runners/output_batcher.py` | `api.deps.make_graph_runner` uses the batcher. |
| `workflow/engine/errors.py` | `workflow/errors.py` | Graph finalization, runner agents and API error translation use these types. The old module remains as a compatibility export until the engine is removed. |
| Worktree command classes and handlers in `workflow/commands/run_lifecycle.py` | `workflow/worktree_commands.py` | Graph finalization uses the commit receipts. |

`workflow/commands/run_lifecycle.py` retains run creation, deletion, snapshot
expansion and task creation. Its initial snapshot event producers are tied to
an existing transition checker rule keyed to that exact path. Moving the
whole file would require a new checker exemption, so this split keeps those
producers in place pending the graph creation work in Wave 2c. No new checker
exemption was added. `api.mcp.graph_dispatcher` and
`runners.runtime.monitor` remain shared modules; the latter still has legacy
methods to remove in Wave 4.

No tests or production behavior were intentionally removed. Focused runner
tests passed (81), and focused workflow/graph/boundary tests passed (518).
The transition ownership checker, Ruff and Pyright passed. `make test` passed:
7,649 Python tests passed and 5 skipped (unchanged from baseline), 71 graph
qualification tests passed, and 504 UI tests passed. The API import smoke also
passed. There are no test reductions or new skips in this wave.
