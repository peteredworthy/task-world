# AGENTS.md

This file provides guidance to coding agents working with code in this repository.

## Project Overview

**Orchestrator** coordinates LLM-powered coding agents through structured workflows. It uses a **Routine/Run** model where git-versioned routine templates define multi-step tasks, and runs execute them with a user-selected active runner: OpenHands local/Docker, CLI subprocess, or Codex Server. External REST/MCP clients are interaction surfaces, not selectable agent-runner backends. Each task goes through a builder/verifier cycle with fresh LLM context per phase.

Design documentation lives in `docs/intent/`. Implementation follows the phased plan in the slice documents. Phases 1-8 are implemented.

## Run Execution Model (Worktrees + Agents)

- Each run executes in its own git worktree under `worktrees/run-<run-id>/`.
- The selected runner (OpenHands local/Docker, Claude or Codex via CLI subprocess, or Codex Server) operates inside that run worktree, not the main checkout. External REST/MCP clients can interact with runs but are not selectable backends.
- Routine-declared orchestrator MCP access is scoped per task. Runners should use the scoped MCP config generated from `available_tools` instead of exposing the full `/mcp/sse` tool set by default.
- [Static browser checks](scripts/browser/README.md) use a per-session Playwright MCP server. Only servers explicitly marked `include_verifier: true` are shared with verification. The verifier gets a fresh instance in its own checkout.
- Artifacts created by agents are written inside the run worktree first (for example `worktrees/run-<run-id>/docs/<feature>/...`).
- Auto-verify and verification steps run against the run worktree path.
- Graph worktree commits use `workflow/worktree_mutations.py` for process-external checkout ownership. Keep Git work off the API event loop and drain cancelled operations before releasing ownership; do not replace this with shared API/executor memory locks.
- Run commits (`start_commit`/`end_commit`) are recorded from the worktree branch (`orchestrator/run-<run-id>`), then merged back according to completion actions.
- If expected files are not visible in the main repo root, check the run worktree before assuming generation failed.
- Graph runs use graph commands and events for applied lifecycle. `graph_runtime/lifecycle_acceptance.py` owns identified signal obligations; `graph_runtime/lifecycle_view.py` derives public status; `workflow/graph_finalization.py` owns accepted-tree commit receipts. `WorkflowService` does not own graph lifecycle mutations. See `docs/ARCHITECTURE.md` for transaction and quiescence boundaries.
- Paused graph back-merge conflicts use durable auxiliary jobs in `graph_runtime/conflict_resolution.py`; they own the selected runner and worktree without advancing the graph DAG.
- `graph_runtime/worktree_preparation.py` owns graph start/resume worktree seeding and stale-base refusal before lifecycle acceptance.
- `graph_runtime/lifecycle_service.py` owns graph lifecycle signal requests and run readback for API, CLI, and driver callers.
- `graph_runtime/gate_ownership.py` and `graph_runtime/semantic_workspace_ownership.py` record disposable workspace ownership through preparation, execution, and cleanup. Recovery uses the exact owner marker from `graph_runtime/owned_workspace_paths.py` before removing a checkout. `graph_runtime/snapshot_checkout.py` compares disposable checkouts with accepted Git objects.
- Run `git worktree` commands through `run_worktree_command` in `git/process.py`. They die when another worktree appears or vanishes while they read its entry. Repeat an `add` only with `checkout_never_began`, because a checkout can start repository filters. `git checkout <branch>` and `git branch -f` read the same entries: use `run_branch_command`, which repeats only when Git names the entries as its reason.
- `graph_runtime/check_ownership.py` records checkout ownership and supervised command identity for built-in checks and their dependency installs. Restart reconciliation settles the exact workspace and lease before a replacement check can proceed.
- Graph run creation emits no legacy step/task events or rows. The run API derives `steps[].tasks[]` from the embedded routine and bounded graph snapshot in `api/presenters/graph_steps.py`.
- Graph history uses `graph_runtime/execution_history.py` for bounded canonical runner receipts. Detail and digest share graph step summaries; activity labels use explicit ownership in `api/presenters/graph_readback.py`. Missing or truncated summaries remain unavailable; never restore legacy attempt hydration.
- Planner patch task-unit membership and run-wide final-obligation scoping live in `graph/patch_task_units.py`; `graph/commands/patches.py` emits the declaration in the accepted patch transaction. Planner-built runs default to task units after the two-horizon qualification in the task revision-loop plan; explicit `task_units: false` retains legacy behavior.
- `graph/final_audit_evidence.py` resolves the exact candidate cited by accepted final checks for audit scheduling, verification, and recovery.
- `graph/verification_assessment.py` assesses frozen verifier obligations and mandatory receipts for compilation and revision feedback. Use `task_revision_feedback_view` for repair prompts. The public report projects only requirement grades.
- Named graph programs use `config/program.py` and `config/coding.py`. `api/program_launch.py` freezes the source, commands and runner assignments. The compiler and `graph/delivery.py` expand authored and proposed work. `graph/program.py` checks typed inputs and result provenance. `graph_runtime/data_command.py` supervises observations. `graph_runtime/runner_evidence.py` and `execution_trace.py` retain and read protected transport evidence.
- Use the [backend operator guide](docs/reviews/backend-recovery/operator.md) for opt-in launch, recovery, rollback and scripted qualification. Keep paid trials separate. `make test-backend-recovery` runs disposable controls and `make check-backend-recovery-release REPORT=...` checks the complete evidence.

## Quick Navigation

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for:
- **Directory map** - Full project structure with file descriptions
- **How to run** - Backend (port 8000), frontend (port 5173), and all service URLs
- **Event & Signaling System** - Event taxonomy, dual-write flow, signal queue, agent callbacks
- **Tech Debt** - Known legacy patterns, stubs, and mismatched abstractions (TD-01 through TD-11)
- **API routes** - Complete REST endpoint reference
- **CLI commands** - All orchestrator commands
- **Tech stack** - Python/FastAPI backend, React/Vite frontend

Historical transition decisions are replayed from accepted repeat, forward-jump
and backward-reset events. See
`docs/reviews/centralize-transition-decisions-ownership.md` for current owners,
physical-stop evidence, retained exceptions, and protected integration contracts.

Graph automatic clarification continuation is bound to canonical identified
obligations. Resume input readback requires an explicit operator-selected runner
when replacement is necessary. Retired mutable `transition_*`/`check_*`
adapters must not return to production. The transition-ownership checker
remains the permanent gate for producer and writer boundaries.

## Working Directory Discipline

**Always use `uv run` for Python commands.** Never use bare `python3` or `python` — they may not resolve the project's virtual environment or `pyproject.toml` correctly, especially in worktrees. Use `uv run python`, `uv run pytest`, etc.

**Never `cd` outside your working directory.** If you are running in a worktree (`worktrees/rNN/`), stay there. Do not `cd` to the main project root, parent directories, or sibling worktrees. All source files, `pyproject.toml`, and dependencies are available in the worktree — use `uv run` to access them.

**Use the API for live orchestrator state.** Do not touch `orchestrator.db` directly. Use `curl` to the orchestrator's REST API endpoints. Agents may modify server code and start or restart the local server when needed to implement and verify requested work.

Maintenance servers permit reads and run deletion only. `DELETE /api/runs/{id}?discard=true` requires `serve --maintenance`; it writes the normal `RunDeleted` tombstone, retains canonical history and artifacts, and does not apply graph cancellation or infer runner quiescence. Stop the normal server and its owned processes before starting maintenance mode; restart normally after cleanup.

**Do not run git operations on the main working tree.** Git commands should only operate on the current worktree's branch. Never run `git stash`, `git checkout`, or `git reset` from the main project root.

**Use scoped automation for repetitive refactors.** When the same change spans many locations, use a narrowly scoped script, codemod, or search-and-replace instead of editing each occurrence individually. Inspect the matched sites first, preview the resulting diff, and run focused tests plus the required checks. Keep intentional exceptions and differences between call sites.

## Commands

```bash
# Package management (ALWAYS use uv, never pip)
uv sync
uv add <package>
uv add --group dev <package>

# Tests
uv run pytest                                              # all tests
uv run pytest tests/unit -v                                # unit only
uv run pytest tests/integration -v                         # integration only

# Type checking and linting
uv run pyright
uv run ruff check .
uv run ruff format .

# Server
uv run orchestrator serve --reload
# Administrative cleanup only: disables all execution and background recovery
uv run orchestrator serve --maintenance

# CLI
uv run orchestrator routine list
uv run orchestrator run list --status active
uv run orchestrator runs create <routine> --repo <name> --branch <branch> --agent <type> --config-json '<json>'
uv run orchestrator run agents <run-id>
uv run orchestrator runs start <id>
uv run orchestrator --json server-status
```

## Architecture

### Core Flow

```
User creates Run → Selects Agent Runner → Start (create worktree, acquire lock)
  → Builder Phase (fresh context) → submit → Gates check
  → Verifier Phase (fresh context) → grade each requirement → complete-verification
  → Pass: next task | Revision: back to Builder (fresh context, attempt++)
```

### Agent Runners

An **Agent Runner** is the execution backend that performs work inside a run's worktree. The user selects a runner when creating (or resuming) a run. Runners are discovered at runtime via `src/orchestrator/runners/agent_detector.py` (ToolDetector availability checks; agent_factory.py owns construction registration) and exposed through `GET /api/agent-runners`.

Available runner types (`AgentRunnerType` enum in `src/orchestrator/config/enums.py`):

| Type | Name | Notes |
|---|---|---|
| `openhands_local` | OpenHands (local) | In-process via openhands-ai SDK |
| `openhands_docker` | OpenHands (Docker) | Isolated Docker container |
| `cli_subprocess` | Claude CLI / Codex CLI | Subprocess via stdin/stdout |
| `codex_server` | Codex Server (local) | Managed `codex app-server` process (stdio/JSON-RPC) |
| `retired` | Retired runner | Historical readback only; not selectable, discoverable, or dispatchable |

The four selectable runner types are `openhands_local`, `openhands_docker`,
`cli_subprocess`, and `codex_server`. Historical `claude_sdk` values normalize
to `retired` at read boundaries. Codex Server is the supported replacement for
former Claude SDK runs, and an operator must select it explicitly when resuming.

All active/selectable runner implementations satisfy the `AgentRunner` protocol (`src/orchestrator/runners/interface.py`): `execute()`, `cancel()`, and optional `get_quota()`. `retired` is compatibility/readback state only and has no runner implementation.

**API endpoints** (prefix `/api/agent-runners`):

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/agent-runners` | List available runners with availability and config schema |
| `GET` | `/api/agent-runners/local-models` | Discover models from a local OpenAI-compatible server |
| `GET` | `/api/agent-runners/{type}/model-profile-defaults` | Get Agent Runner Model Defaults for a runner type |
| `PUT` | `/api/agent-runners/{type}/model-profile-defaults` | Set Agent Runner Model Defaults for a runner type |

### Model Profiles

A **Model Profile** is a named cognitive role that maps to a specific model on a given runner. Profiles let routines declare what *kind* of intelligence a task requires without hard-coding a model string.

Four profiles (`ModelProfile` enum in `src/orchestrator/config/enums.py`):

| Profile | Intended use |
|---|---|
| `architect` | High-level planning, design decisions, broad context |
| `designer` | UX/API design, interface contracts |
| `coder` | Implementation, code changes, debugging |
| `summarizer` | Distillation, note-taking, lightweight analysis |

**Agent Runner Model Defaults** — each runner stores a `profile → model` mapping in the database (`AgentRunnerModelProfileDefaultModel`). When a task specifies a profile, resolution proceeds:

1. Agent Runner Model Defaults (`GET /api/agent-runners/{type}/model-profile-defaults`)
2. Runner built-in default model (from `agent_runner_config`)
3. `None` (no model override)

The effective profile is the task specification's `profile`, or the bound Agent's
`model_profile` when the task omits it. Production dispatch reads these defaults
for the operator-selected runner and falls back to that runner's configured model.
Sealed reliable-plan assignments remain authoritative. Resolution logic lives in
`src/orchestrator/runners/detection/profile_resolution.py` and is used by graph dispatch.

### Agents

An **Agent** (distinct from an Agent Runner) is a named configuration combining a **system prompt** and a **model profile**. Agents are stored in the database and selected per-phase in routine YAML. They control *what instructions* the runner receives and *which model profile* applies.

**Factory defaults** (seeded automatically on first startup):

| Stable ID | Initial display name | Profile | Role |
|---|---|---|---|
| `default-planner` | `Planner` | `architect` | Breaks goals into actionable steps |
| `default-builder` | `Builder` | `coder` | Implements requirements from the checklist |
| `default-verifier` | `Verifier` | `coder` | Grades completed work objectively |

**CRUD API** (prefix `/api/agents`):

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/agents` | List all agent configs |
| `POST` | `/api/agents` | Create a new agent config (409 if name exists) |
| `GET` | `/api/agents/{id}` | Get agent by ID |
| `PUT` | `/api/agents/{id}` | Update agent (name, system_prompt, model_profile) |
| `DELETE` | `/api/agents/{id}` | Delete agent |
| `POST` | `/api/agents/{id}/reset-prompt` | Reset system_prompt to default_prompt |

Each agent record has: `id`, `name`, `system_prompt`, `default_prompt`, `model_profile`, `created_at`, `updated_at`.

**Cascading resolution** — when a task needs an agent for a phase, the orchestrator walks this priority chain (first non-`None` wins):

```
task-level builder_agent / verifier_agent
    ↓
step-level builder_agent / verifier_agent
    ↓
routine-level builder_agent / verifier_agent
    ↓
system default ID ("default-builder" / "default-verifier")
```

ID inheritance uses `resolve_agent_id` exported from `orchestrator.config`;
`src/orchestrator/runners/profiles/resolution.py` resolves prompt and effective profile. Compiled nodes
persist IDs, and dispatch loads the current prompt/profile by ID. Renaming preserves
bindings. Missing referenced IDs raise `AgentNotFoundError`; no name lookup or silent
prompt fallback is supported. Factory Agents are seeded on app startup and graph creation.

**Routine YAML schema** — agent overrides are optional at every level:

```yaml
# Routine level
builder_agent: "default-builder"   # Agent ID — overrides system default for all tasks
verifier_agent: "default-verifier" # Agent ID, never display name

steps:
  - title: "Step 1"
    builder_agent: "15b9d515-ce85-4c1e-8b75-c133c8fbf571" # ID from /api/agents
    verifier_agent: null
    tasks:
      - title: "Task A"
        builder_agent: "fdbf22f7-4b1b-4ba9-9d22-aaf1b35d3129" # task override ID
        verifier_agent: null
```

All three levels (`RoutineConfig`, `StepConfig`, `TaskConfig`) support `builder_agent`
and `verifier_agent` stable ID fields. Copy the ID from `/api/agents` or the Agents
settings page. Omit or set `null` to inherit from the level above.

## UI/UX Constraints

**No inline confirm/cancel in tight spaces.** Never place confirm/cancel button pairs directly inside a list item, table row, card header, or any compact UI element. These belong in a proper modal dialog with a title, description of consequences, and clearly labelled buttons. Cramming action confirmation into the same visual space as the content being acted on destroys usability and is never acceptable.

**Action menus via three-dot (⋯) button.** When a compact item (task card, list row, etc.) needs contextual actions, use a ⋯ button in the corner that opens a small dropdown menu. The menu items then trigger a proper modal for any destructive or irreversible action.

**Modals for destructive actions.** Any action that deletes, resets, or irreversibly modifies data must open a full overlay modal — centred on screen, dark backdrop, clear title, description of what will happen, optional reason/note field if useful, and Cancel + confirm buttons in the footer.

## Database

**Never delete `orchestrator.db` without an explicit user request.** The database contains run history, events, and state that cannot be recovered. Even when the user explicitly asks to wipe the database, **back it up first** (`cp orchestrator.db orchestrator.db.bak`).

The application supports graph-only database format 1 (`PRAGMA user_version`)
and journal record format 1 (`format_version`). `init_db()` creates the current
ORM schema only in a fresh database. Existing databases must have the supported
marker, exact current table/column structure and supported event payloads;
otherwise startup refuses before serving. Journals are validated across all
segments before atomic bootstrap; old envelopes, run snapshots and legacy
execution records are rejected even in a current wrapper. Make schema changes
in the ORM models and validate them against a fresh temporary database. Do not
add migration frameworks, revision files, upgrade/downgrade code, or automatic
database deletion/recreation.

- `*.db` is in `.gitignore` — database files are never tracked and cannot be restored from git

## Non-Negotiable Design Constraints

**No mocking tools in tests.** Never use `unittest.mock`, `MagicMock`, `AsyncMock`,
`patch`, pytest's `monkeypatch` or `mocker`, Vitest/Jest mocks and spies, Sinon,
or equivalent tools. Inject real dependencies such as temporary Git repositories,
in-memory SQLite and real files. For controlled responses, inject a small explicit
implementation of the collaborator's interface. Exercise the actual component
whose behavior the test claims to prove.

**No global state.** All dependencies injected explicitly. Time is a dependency (inject clocks for testing).

**Fresh context per phase.** Builder and verifier never share LLM context. Each phase gets a clean prompt.

**Pure functions for logic.** Separate logic from I/O. Caller handles I/O, passes data to pure functions.

**Pydantic for all data.** Validation at boundaries, type-safe models throughout.

**Async by default.** No blocking I/O operations.

**Explicit error types.** Domain-specific exceptions (e.g., `RoutineNotFoundError`), never generic `Exception`.

**Simplified YAML schema.** No `ref:` or `use:` inheritance in routine definitions. Everything explicit.

**User selects agent.** Never auto-select. Detect available tools, present options, user chooses.

**Git-versioned routines.** Routines must be committed (warn if dirty). Record git SHA as version.

**Validate all inputs at the API boundary.** Every field that represents a constrained value (enums, strategies, modes, grades) must be validated via Pydantic `Literal`, `field_validator`, or `Field(pattern=...)` on the schema — never via bare enum conversion inside the endpoint body. Invalid values must return 422 with a message listing valid options. Free-form string fields used as filesystem paths, URLs, or identifiers must be sanitized against traversal and injection. Query parameters used for enum filtering get the same treatment.

**Pessimistic locking.** Lock tasks when agent starts working, release on completion. The lock is in-memory and process-local: a single server process is the supported deployment (two uvicorn processes sharing the DB is a known death loop).

**Event sourcing for recovery.** SQL events are canonical for normal writes. Versioned graph-only JSONL is a secondary sink and an empty-DB bootstrap source. Unsupported history must fail without partial import; never skip invalid records or expand historical snapshots. See `docs/reviews/graph-only-cutover/storage-and-recovery.md` for the explicit backup/reset/recovery procedure.

**Graph projections are grouped and deeply immutable.** Schema-37 `GraphProjection`
uses frozen Pydantic groups, `FrozenMap` dynamic indexes, recursively frozen JSON,
and tuples for ordered values. Reducers must never mutate a reachable value:
create replacement models with `model_copy(update={...})` and persistent maps with
`map_set`, `map_delete`, or `map_update`, preserving unchanged group identity.
Canonical accepted/output record models are the sole full-record values in
`RecordStore.by_id`; no duplicate projected record/value schemas or conversion
registry is retained. Other groups store IDs or summaries. Checkpoints are
disposable envelopes containing schema version, position, directly validated
serialized grouped state, and checksum; authoritative event acceptance keeps
producer and relationship validation. Physical grouped storage is limited to
`projection_models.py`, `projection_collections.py`, `projection_queries.py`,
`projection_codec.py`, and `projections.py`; modules outside the graph package
import public queries/types through `orchestrator.graph`. The permanent
`graph-projection-boundaries` hook enforces this boundary.

**Import from module top-level only.** Never reach into a module's sub-packages from outside that module. Import from the public API the module exposes via its `__init__.py`:
- CORRECT: `from orchestrator.config import discover_routines`
- WRONG:   `from orchestrator.config.routines.discovery import discover_routines`
- CORRECT: `from orchestrator.runners import AgentService`
- WRONG:   `from orchestrator.runners.profiles.service import AgentService`

The 10 top-level modules are: `api`, `cli`, `config`, `db`, `envfiles`, `git`,
`graph`, `runners`, `state`, and `workflow`. Code within the same module may use
direct sub-module imports to avoid circular imports. If a symbol you need is not
yet exported from the module `__init__.py`, add it there — do not bypass the
public API.

## Handling Errors and Failing Checks

**Every failing check is your responsibility.** The commit process runs linters, type checks, and tests via pre-commit hooks. If any check fails, you must fix it before proceeding. Do not dismiss failures as "pre-existing" — the checks only run against your changes, so all failures are new.

The most common reason an issue appears "pre-existing" is that it was introduced earlier in the current session (possibly by a sub-agent) and then forgotten. Take ownership: read the error, find the cause, and fix it. If a lint error is in a file you didn't intend to modify, check your git diff — you almost certainly did modify it, or a sub-agent did on your behalf.

**NEVER bypass pre-commit hooks.** Using `git commit --no-verify` is strictly forbidden under any circumstances — including sandbox permission errors, time pressure, or the belief that the failure is unrelated to your changes. If pre-commit cannot run due to an environmental issue (e.g. a permission error writing to `~/.cache/pre-commit`), stop and report the problem rather than bypassing it. Bypassing hooks defeats the entire safety net: type errors, lint violations, and broken tests will silently enter the codebase and cause failures that are much harder to diagnose later.

**Do not skip, suppress, or work around failing checks.** Do not use `--no-verify`, add `# noqa` / `# type: ignore` to silence errors you introduced, or delete tests that fail because of your changes. Fix the underlying problem.

## Testing

**Run tests in the foreground — never as background Tasks.** `make test` runs
the default suite and graph qualification together, then the UI checks. It
takes a few minutes; await the running command rather than launching
sleep-and-log pollers. `make test-integration` runs only `tests/integration` and
graph qualification. `make test-slow` runs every other opt-in slow/e2e test in
parallel (about a minute); CI runs it as a separate job.

**Nightly run.** No commit hook runs `make test-slow` or `make test-codex-e2e`.
On the maintainer's Mac a launch agent, `local.task-world.nightly-tests`, runs
[scripts/nightly_tests.py](scripts/nightly_tests.py) at 03:00. It tests the
committed `main` in its own clone under `~/.cache/task-world-nightly`, skips a
commit that has already passed, and shows a dialog only when a test fails or the
run could not start. `latest.log` in that folder holds the output. Start it now
with `launchctl kickstart gui/$(id -u)/local.task-world.nightly-tests`. Remove it
with `launchctl bootout gui/$(id -u)/local.task-world.nightly-tests` and delete
`~/Library/LaunchAgents/local.task-world.nightly-tests.plist`.

**Time limits.** A test that passes its `pytest-timeout` limit fails with `Timeout`,
whatever it does afterwards: `tests/time_limits.py` repeats the interrupt until the
test ends. The interrupt is raised inside the code that happens to run, so the run's
events can show it as a product failure, such as `ProjectionCheckpointCodecError:
immutable projection serialization failed: Failed in _serialize_frozen_map`. Look for
what made the test slow, not for a defect in the interrupted code.

**Managed Task World checks.** When the execution prompt declares
`make test-host` as Task World's host validation command, use
`make test-builder` in the builder workspace. This runs the default, graph
qualification, and UI checks assigned to the builder. The Makefile's
`HOST_VALIDATION_TESTS` list assigns the three process tests to Task World's
submission gate. Run the builder checks and submit the ready changes with host
validation pending. Task World runs the declared command on the exact submitted
snapshot and rejects candidates with failed host checks. Report the host outcome
from the recorded receipt once available. If validation stops at its deadline,
Task World retains the candidate for operator review. In independent verification,
use the recorded host result for the exact candidate and perform the remaining
review checks.
For work without this handoff, run `make test` in a host-capable environment.
`make test` and CI continue to run the complete suite.

Three strict levels:

| Level | Dependencies | Speed |
|-------|-------------|-------|
| Unit | None (pure functions, injected deps) | <1s per test |
| Integration | Real DB/files, injected real or scripted collaborators | <10s per test |
| E2E | Full running system | <60s per test |

Integration tests requiring credentials use `@pytest.mark.skipif(not os.getenv("OPENAI_API_KEY"), reason="No OPENAI_API_KEY")`. OpenHands tests also require a running server.

### Choose tests by risk

Start with the user decision or outcome that could go wrong. Plan how to
observe it. Once the implementation exists, follow the actual calls and choose
the smallest combination of checks that exercises the risk.

- For each new or changed function, cover multiple input/output pairs through
  its public behavior. Read the code to find branches, cutoffs and interactions.
  Choose inputs just below, at and above each meaningful boundary. Derive
  expectations independently from the contract or a worked example.
- Where a rule holds across many inputs, test that invariant. Include equivalent
  representations, round trips or operations that should leave state unchanged.
  Use deterministic generated cases when they add useful coverage.
- For workflows, cover the happy path and each defined failure. Check the
  returned result, observable state and required recovery or absence of side effects.
- Use unit tests for individual rules, integration tests where real components
  exchange or transform values, and end-to-end journeys for critical user outcomes.
  Exercise private helpers through their callers. Keep assertions valid across
  implementations that meet the same contract.

The `no-python-mocks` and `no-js-mocks` pre-commit hooks check staged source
files, including helpers. Existing JavaScript and TypeScript calls are compared
with the same file in HEAD so unrelated edits can proceed. Replace legacy mocks
when revising those tests. The prohibition also covers tools the hooks cannot identify.

### Behavioral proof before acceptance

- Start from the observable failure and name the owning boundary. A UI test
  that stubs a successful API response proves request construction, not backend
  acceptance; pair it with validation of the exact serialized request against
  the real backend route or schema. A runner capability flag does not prove
  process completion or quiescence; use a real subprocess probe for that claim.
- Add a counterexample that fails for the reported bug before changing code.
  Include interacting conditions in one test when the bug arises from their
  combination (for example one grant, two ready nodes, and one cache mismatch).
  A test name and assertion must describe the intended behavior. Keep known
  defect characterization separate from acceptance tests; do not gate a fix by
  asserting the defect persists.
- Verify a builder's fix independently through the same API, UI request path,
  CLI, driver, or artifact that a user consumes. Record the observed status or
  output in the requirement ledger. A passing focused suite is regression
  evidence, not product proof by itself.
- New deterministic graph acceptance cases belong in the
  `graph_qualification` marker, which `make test-graph-qualification` runs in
  parallel. A worker gets whole files, except that a long test listed in
  `tests/test_costs.json` runs on its own, longest first; tests that share an
  expensive fixture across files, or in a file with listed tests, carry one
  `xdist_group`. Refresh the list with `uv run pytest --run-slow --run-e2e --timeout=300
  -m "not external_model" --record-test-costs tests/unit tests/integration`. A run replaces
  every entry of the files it measures, so leave no tests of those files out. Paid model
  tests require explicit opt-in and never belong in that marker. `make test` and the pre-commit gate must fail if required UI test
  dependencies are missing; do not silently skip UI behavior tests.
- See `docs/dynamic-graph/testing-methodology-ledger-2026-09-24.md` for the
  current cross-boundary proof gaps and their acceptance criteria.

### Impact-selected runs during the edit loop

`make test-changed [ARGS=tests/unit]` runs only the tests whose covered code changed since the previous run, via pytest-testmon's per-test coverage map (`.testmondata`, gitignored). The first run builds the map (~90s for `tests/unit`); a no-change run afterwards takes under a second, and a typical single-module edit selects a few hundred tests instead of several thousand.

It is a dev-loop accelerator, not a merge gate — `make test` stays the gate, and pre-commit still runs the full suite. Two constraints are baked into the target: testmon cannot run under `pytest-xdist`, and it silently disables selection when `-m` is passed, so the target clears the default `addopts` and raises the timeout to 180s to absorb coverage-tracing overhead. Run `make test-changed-reset` after dependency upgrades or if selection looks wrong.

Key test fixtures: `tmp_dir` (temp directory), `fixed_time` (deterministic datetime), `in_memory_db` (SQLite `:memory:`), `routine_repo` (git repo with test routines).

The no-model recovery lifecycle entry point is
`uv run python examples/recovery/deterministic_lifecycle.py`. It uses disposable
Git/SQLite state and scripted runners through production graph dispatch,
submission, checks and finalization. It does not start the live server or a model.
The deterministic smoke uses the current graph decision-v1 contract. `graph_runtime/joined_reliable_plan_driver.py` assembles disposable
typed cases over the existing `GraphRunDriver`, signal consumer, dispatcher and
scripted runner routing. `run_reliable_plan_joined_cases` is the public qualification
entry point. A scripted result proves deterministic infrastructure, not model reliability.
Rejected reliable-plan requests are captured by
`graph_runtime/rejection_evidence.py` in private artifacts; replay must use a
fresh isolated database and matching orchestrator source. The separate
`model_phase_probe.py` commands execute paid model phases and are not part of
deterministic validation.

Frozen model-evaluation inputs, launch authority and independent correctness
checks live in `graph_runtime/evaluation_fixtures.py`, `evaluation_authority.py`
and `evaluation_oracle.py`; public preparation/readback is owned by
`api/routers/model_evaluation.py`. Evaluation limits share the strict config
model in `config/budgets.py` and canonical admission in
`graph_runtime/run_budget.py`/`controller.py`. Preserve ordinary starts-only
budgets, task-based runner liveness, and single-use case/batch authority. Keep
protected checks outside candidate worktrees and use the frozen tasks for both
scripted infrastructure proof and any separately requested model evaluation.
See `docs/reviews/real-model-qualification/requirements-ledger.md` for current
acceptance evidence and remaining work.

`examples/recovery/successor_planner_probe.py` separately prepares the production
successor boundary with scripted setup. Its default/deterministic command uses
no model transport. Its paid command requires explicit authorization and an
opt-in flag; see `docs/reviews/recovery-successor-experiment.md` for the bounded
experiment contract. Retain protected rejection evidence and replay it locally
before considering further paid execution.

For immutable graph-projection changes, use the focused pure behavior,
flexible-JSON, every-split replay, immutability, query, duplicate-ID, codec,
integrity, boundary, and direct-performance test files. The permanent
`uv run python scripts/check_graph_projection_boundaries.py` command and its
pre-commit hook enforce the storage and public-import boundary. During edit
loops, use focused tests or `make test-changed`; commit hooks run the default
suite once, so a separate pre-commit full run immediately before committing is
redundant.

Copyable focused pure-projection command (the ten current closure files):
```bash
uv run pytest --run-slow -n 0 tests/unit/test_graph_projection_behavior.py tests/unit/test_graph_projection_flexible_json.py tests/unit/test_graph_projection_replay_equivalence.py tests/unit/test_graph_projection_immutability.py tests/unit/test_graph_projection_queries.py tests/unit/test_graph_projection_duplicate_ids.py tests/unit/test_graph_projection_codec.py tests/unit/test_graph_projection_integrity.py tests/unit/test_graph_projection_boundaries.py tests/unit/test_graph_projection_performance.py
```

### Unit / Integration boundary rules

**Unit tests** (`tests/unit/`) must NOT:
- Import `create_app` from `orchestrator.api.app` — this boots a full ASGI application stack
- Import `TestClient` from `starlette.testclient` or `fastapi.testclient` — this is an HTTP + WebSocket test harness reserved for integration tests
- Import `StaticPool` from `sqlalchemy.pool` — shared-pool in-memory pattern used only in integration fixtures

Unit tests may use real in-memory SQLAlchemy sessions (`create_engine(":memory:")`) and may call `WorkflowService` and other domain objects directly. They must not spin up the full HTTP layer.

**Integration tests** (`tests/integration/`) may use all of the above freely.

**Enforcement**: `tests/unit/conftest.py` registers a `pytest_collect_file` hook that inspects every `test_*.py` file under `tests/unit/` and raises a `pytest.UsageError` at collection time if any forbidden import is detected. This makes violations impossible to miss. A handful of pre-existing files are grandfathered (see `_GRANDFATHERED_FILES` in that conftest); do not extend the grandfather list — move the test to `tests/integration/` instead.

**Injecting the WebSocket ConnectionManager in tests**: The `get_connection_manager` dependency (in `orchestrator.api.deps`, exported from `orchestrator.api`) can be overridden with `app.dependency_overrides[get_connection_manager] = lambda: my_manager` in integration tests. Unit tests should wire a real `ConnectionManager` subclass directly into the `PersistentEventEmitter` listener without starting the HTTP layer — see `tests/unit/test_clarification_ws_events.py` for the pattern.

## Environment Variables

Store secrets in `.env` at project root (never committed -- protected by `.gitignore`). See `.env.example` for the template.

### WARNING: Do Not Touch ~/.codex/auth.json

**DO NOT write an API key into `~/.codex/auth.json`.** This file is managed by the Codex Desktop app and the Codex CLI. Writing an API key there breaks the ChatGPT subscription auth that `gpt-5.3-codex` requires — the Desktop app will not automatically recover it, and you will lose access to the model entirely.

If you need to supply credentials to a `codex app-server` subprocess, use the `OPENAI_API_KEY` environment variable or the `account/login/start` JSON-RPC method. Never touch `~/.codex/auth.json` directly.

| Variable | Purpose | Required |
|----------|---------|----------|
| `OPENAI_API_KEY` | LLM provider key used by OpenHands agent | For Phase 5 agent tests |

## Tech Stack

- **Backend**: Python 3.12+, FastAPI, SQLAlchemy 2.0, Pydantic v2, GitPython, httpx, Click
- **Frontend**: React 19, TypeScript, Vite 7, TailwindCSS 4, TanStack Query, React Router 7
- **Dev tools**: uv (package mgmt), pytest + pytest-asyncio, pyright, ruff, Vitest

## Debugging a Run

When investigating a run by ID, use these data sources:

**1. API (primary source of truth when server is running):**
```bash
# Run status, pause_reason, last_error, agent_runner_type, worktree_path
curl -s http://localhost:8000/api/runs/<run-id> | python3 -m json.tool

# All tasks with status, attempts, grades
curl -s http://localhost:8000/api/runs/<run-id>/tasks | python3 -m json.tool

# Activity/event timeline (compact by default; keep it bounded)
curl -s 'http://localhost:8000/api/runs/<run-id>/activity?limit=50&payload_mode=summary' | uv run python -m json.tool

# Pending actions (approvals, escalations)
curl -s http://localhost:8000/api/runs/<run-id>/pending-actions | python3 -m json.tool
```

**2. Server logs** — `.orchestrator/logs/server/latest/process.log` contains
merged backend output and `.orchestrator/logs/server/latest/lifecycle.jsonl`
contains supervisor/child PID, restart, exit-code/signal, and shutdown evidence.
When launched through `dev.sh`, `server.log` and `server_output.log` in the
project root are compatibility symlinks to the latest process log. Search for
the run ID to find executor events, pause reasons, agent spawns, and errors.

**3. Journal** — `.orchestrator/state/history.jsonl` contains every event (status changes, health checks, task transitions). Search by run ID:
```bash
grep <run-id> .orchestrator/state/history.jsonl | python3 -m json.tool
```

**4. Worktree state** — if the run has a `worktree_path`:
```bash
# Check for uncommitted agent work
git -C <worktree_path> status --porcelain
git -C <worktree_path> diff --stat

# Check branch and last commit
git -C <worktree_path> log --oneline -5
```

**5. Key fields on RunResponse:**
- `status` — `draft`, `active`, `paused`, `stopping`, `completed`, `failed`, `cancelled`
- `pause_reason` — why it paused (`server_shutdown`, `gate_blocked`, `agent_execution_error`, `waiting_for_approval`, etc.)
- `last_error` — detailed error message when paused due to failure
- `worktree_path` — filesystem path to the run's worktree (null if no worktree)
- `agent_runner_type` — which agent runner is executing

## Documentation Maintenance

When adding new modules, API routes, or CLI commands, update `docs/ARCHITECTURE.md` (directory map, API routes table) and the key modules table above in this file. Keep the directory map and route table in sync with the actual codebase.

## Signal Queue and Runner Isolation

These rules lock in the invariants of the single-queue signal model. Violations are caught by `scripts/check_signal_routing.py` (enforced as a pre-commit hook).

**Rule 1 — Retired active-workflow registry names stay removed.**
`register_active_run`, `unregister_active_run`, and `has_active_workflow` were
removed by the event-backed signal transport. Production code and tests must
not reintroduce, import, or call those names. The permanent signal-routing
check enforces their absence.

**Rule 2 — No process-local shared state that crosses the API/executor boundary.**
In-memory state (sets, dicts, locks) must not be shared between the HTTP request handlers and the executor/consumer. Dependencies are passed via constructor injection or FastAPI `Depends`. Never read another component's internal `_` fields from a different component.

**Rule 3 — No `app.state` access from SignalConsumer or graph execution.**
`SignalConsumer` and graph execution components must not access `app.state` or `request.app.state`. All dependencies (session factory, lock manager, connection manager, etc.) are injected via their constructors. This makes these components testable without a running ASGI app.

**Rule 4 — All lifecycle transitions go through the signal queue.**
`start`, `pause`, `resume`, and `cancel` transitions must be enacted by enqueuing a signal via `SignalQueue` / `EventSignalTransport`. `WorkflowService` must not directly mutate run status for lifecycle transitions. The signal consumer is the sole writer of lifecycle state in the DB. CLI `runs start` also enqueues a graph start signal; the REST API is the contract the UI binds to (202 = accepted, not applied).

## Routine Authoring

Step and task `id` values are persistent keys; `title` is the editable label.
Step IDs are unique within a routine and task IDs within a step. Task-region IDs
come from `graph/task_identity.py`: a stable UUID over the lossless owner tuple,
scoped by the containing run. Never split or concatenate IDs to infer ownership.
Graph nodes and bounded progress carry explicit `step_id` and `task_id`; dynamic
patch admission preserves existing region owners and assigns explicit owners to
new regions. Clarification task paths accept escaped slashes.

When writing or reviewing routine YAML files, keep `step_context` short (one or two sentences). It is duplicated into every task prompt in the step, so verbosity multiplies quickly. See **[docs/step-context-guide.md](docs/step-context-guide.md)** for guidance and good/bad examples.
