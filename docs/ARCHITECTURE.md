# Architecture Overview

This document provides a high-level overview of the Orchestrator project structure, how to run it, and guidance for navigating the codebase.

## Quick Start

### Running the Application

**Backend API Server (FastAPI):**
```bash
# Start the supervised backend on port 8000
uv run orchestrator serve

# Explicit development-only reload (Uvicorn is the single restart owner)
uv run orchestrator serve --reload --no-supervisor
```

Every official `orchestrator serve` launch creates a timestamped session under
`.orchestrator/logs/server/`. `latest` points to the current session, whose
`process.log` contains merged Uvicorn/application output and whose fsynced
`lifecycle.jsonl` records supervisor/child PIDs, commands, attempts, exact exit
codes or signals, restart delays, clean shutdown, and crash-loop exhaustion.
`supervisor-state.json` is atomically replaced and lets readback classify a dead
or identity-mismatched owner as `abrupt_supervisor_loss`. It includes supervisor,
serving-child, and collector creation/command identity so a subsequent supervisor
can reclaim orphans without signaling reused PIDs. The supervisor independently
checks the serving HTTP endpoint and restarts a process group after a configurable
bounded failure count, even when a non-serving parent remains alive. The new
session records whether stale children and collectors were reclaimed, already
gone, or unsafe to signal; an unsafe match aborts startup. A child exit accompanied
by a Python traceback is also recorded as `fatal_python_exception`. Use
`--log-dir PATH` to relocate this evidence. `--reload` is development-only and is
accepted only with `--no-supervisor`, preventing competing restart owners.
`orchestrator --json server-status` provides a bounded operator readback and
revalidates the recorded supervisor PID, process group, creation time, and command
before reporting an active state; a dead or mismatched owner is reported as
`abrupt_supervisor_loss` even when the atomic state file still says `running`.
Every child attempt appends a fsynced `log_collector_drained` record with its
attempt, collector PID, return code, and any signal needed for bounded draining.
When reclaiming legacy supervisor state, the recorded collector PID is inspected
before identity completeness is required: a definitively absent PID is safe to
classify as `not_running`, while a live PID or unavailable inspection still
requires the full recorded PID/process-group/create-time/command identity and
otherwise refuses startup.

For a failure, inspect these in order:

1. `.orchestrator/logs/server/latest/lifecycle.jsonl` for process lifecycle and exit cause.
2. `.orchestrator/logs/server/latest/process.log` for Python/Uvicorn tracebacks and fatal output.
3. `.orchestrator/logs/server/supervisor-state.json` for the latest atomic process state.
4. `.orchestrator/state/history.jsonl` for domain/run events after application startup.

The supervisor restarts unexpected backend exits with capped exponential
backoff and stops after a bounded crash loop. `SIGINT` and `SIGTERM` are
forwarded to the backend process group so application shutdown completes before
the supervisor records a clean stop.

**Frontend UI (React/Vite):**
```bash
# In a separate terminal
cd ui
npm install   # first time only
npm run dev   # starts on port 5173
```

**Access Points:**
| Service | URL | Description |
|---------|-----|-------------|
| Web UI | http://localhost:5173 | React frontend (Vite dev server) |
| API Server | http://localhost:8000 | FastAPI backend |
| Health Check | http://localhost:8000/health | Server health endpoint |
| WebSocket | ws://localhost:8000/ws/runs/{run_id} | Real-time run updates |
| Graph MCP SSE | http://localhost:8000/mcp-graph/{token}/sse | Per-execution graph tool transport |
| Graph MCP Streamable HTTP | http://localhost:8000/mcp-graph/{token}/mcp | Per-execution graph tools for Codex CLI |
| API Docs | http://localhost:8000/docs | OpenAPI/Swagger docs |

### Environment Setup

1. Copy `.env.example` to `.env`
2. Set required variables:
   - `OPENAI_API_KEY` - Required for OpenHands agents
   - `AUTH_DISABLED=true` - For local development

---

## Cache-authority routine binding

Graph routines may declare `file_state_policy` with bounded `declarations` and
the historical `scan_budget` (`max_entries`, `max_bytes`). Compilation canonicalizes this
policy, stores its versioned preimage and SHA-256 digest only in the routine snapshot,
and copies the digest to every node, lease, and dispatch intent. Runtime
dispatch verifies all copies against the projected snapshot before it accesses
the worktree. Pattern-library learning remains classification-only and cannot
alter this compiled authority. The format is exhaustive: all of version,
preimage, and hash absent is legacy; all present with version
`cache-authority-v1` and a verified digest is new-format; every partial or
unknown-version combination is rejected. V1 built-in tool-cache and secret
detector fields are frozen constants, while routine configuration can supply
only custom declarations and scan budgets. Runtime materializes boundary
policy from the verified snapshot, never from mutable defaults. Older facts
with all three fields absent resolve to `LEGACY_CACHE_AUTHORITY_V1`.

Recognized built-in and routine-declared tool-cache directories are opaque:
collection records and checks the cache root itself, then prunes the directory
without walking, stating, hashing, reading, or charging any descendant. Git
status still reports tracked changes inside mixed cache roots, while unknown
directories retain recursive secret and symlink checks. The v1 scan-budget
fields and historical terminal cache-budget error remain supported for durable
replay compatibility, but new cache-root collection does not spend that budget.

Runner snapshot boundaries persist `RunnerCacheRoot` objects (`path` plus
`untracked` or `ignored` source kind), not bare path strings. Roots are sorted,
non-overlapping concrete first ancestors derived from actual worktree status;
tracked paths, source-kind mismatches, learned patterns, and broad arbitrary
paths cannot authorize omission. Baseline, staged, final, and recovery-observed
sets remain separately attributable on an execution attempt and recovery uses
their validated union. Hashless string roots are replay-only legacy evidence:
they are grandfathered for their existing attempt under the frozen legacy
policy, while new root facts must be typed and policy-authorized.

---

## Directory Map

```
task-world/
├── src/orchestrator/          # Python backend modules
│   ├── time_utils.py          # Time utilities (injectable clocks for testing)
│   │
│   ├── api/                   # All external interfaces
│   │   ├── app.py             # Application factory, lifespan, graph startup recovery
│   │   ├── program_launch.py  # Exact committed source, approved invocations and coding grant identity
│   │   ├── auth.py            # JWT authentication
│   │   ├── deps.py            # Dependency injection
│   │   ├── errors.py          # Exception handlers
│   │   ├── metrics.py         # Token counting and USD cost estimation
│   │   ├── websocket.py       # WebSocket connection manager
│   │   ├── mcp/               # Per-execution graph MCP transport
│   │   │   └── graph_dispatcher.py # Token-scoped graph MCP dispatcher
│   │   ├── routers/           # API endpoints
│   │   │   ├── agents.py      # GET/POST/PUT/DELETE /api/agents
│   │   │   ├── runners.py     # GET /api/agent-runners
│   │   │   ├── model_profiles.py # GET/PUT /api/agent-runners/{type}/model-profile-defaults
│   │   │   ├── routines.py    # /api/routines CRUD + validate
│   │   │   ├── cost_rollup.py # GET /api/runs/cost-rollup graph usage aggregation
│   │   │   ├── runs.py        # /api/runs CRUD + lifecycle
│   │   │   ├── model_evaluation.py # Frozen five-case preflight and independent result readback
│   │   │   ├── model_evaluation_batch.py # Explicit verdict settlement, batch sequence and stop readback
│   │   │   ├── repos.py       # /api/repos (repository browser)
│   │   │   ├── config.py      # GET /api/config
│   │   │   ├── clarifications.py
│   │   │   ├── envfiles.py
│   │   │   ├── review.py      # Review & merge workbench, including graph conflict jobs
│   │   │   └── graph.py       # Graph projections and authorized artifact reads
│   │   ├── presenters/         # API-owned bounded response presenters, including graph_steps.py and graph_readback.py
│   │   │   ├── graph.py, health_patch.py, evidence_digest.py, node_evidence.py
│   │   └── schemas/           # Pydantic request/response models
│   │       ├── runs.py, tasks.py, steps.py, routines.py
│   │       ├── repos.py, clarifications.py, envfiles.py
│   │       ├── model_profiles.py, activity.py, review.py, cost_rollup.py, graph.py, base.py
│   │
│   ├── cli/                   # Click CLI commands
│   │   ├── main.py            # Entry point (orchestrator command)
│   │   ├── server_supervisor.py # Durable server process supervision and evidence
│   │   ├── server_log_collector.py # Orphan-safe server stdout capture process
│   │   ├── runs.py, routines.py, agents.py, repos.py
│   │   ├── approve.py         # Human approval commands
│   │   └── db.py              # Database commands
│   │
│   ├── config/                # All configuration: enums, models, routine loading
│   │   ├── enums.py           # RunStatus, TaskStatus, AgentRunnerType, ModelProfile, etc.
│   │   ├── program.py         # Versioned ports, receiver contracts, parameters and command bindings
│   │   ├── coding.py          # Coding declarations, bounded proposals and review answer
│   │   ├── budgets.py        # Shared strict runner-start, rejection, and execution-time bounds
│   │   ├── required_batch_commands.py # Typed per-batch executable checks and sealed alias normalization
│   │   ├── pause.py          # Public pause kinds derived from retained reasons
│   │   ├── failures.py        # Provider-neutral bounded failure diagnostics
│   │   ├── global_config.py   # config.json loader
│   │   ├── loader.py          # Config loading helpers
│   │   ├── models.py          # RoutineConfig, StepConfig, TaskConfig, NudgerConfig, etc.
│   │   ├── path_validation.py # Pure canonical routine path-pattern validation
│   │   └── routines/          # YAML routine loading (absorbed from routines/)
│   │       ├── loader.py      # YAML routine parser
│   │       ├── discovery.py   # Directory scanning
│   │       ├── versioning.py  # Git SHA versioning
│   │       └── errors.py
│   ├── artifacts/             # Durable content-addressed artifact storage
│   │   ├── models.py          # Stored artifact reference model export
│   │   ├── store.py           # ArtifactStore protocol and filesystem CAS
│   │   ├── gc.py              # Typed-reference mark-and-sweep collector
│   │   ├── coordination.py    # Cross-process publish/sweep root locking
│   │   ├── resolution.py      # Run-scoped main-CAS and project-GC composition
│   │   └── errors.py          # Artifact storage errors
│   │
│   ├── db/                    # Persistence: ORM, repositories, event store
│   │   ├── orm/               # SQLAlchemy ORM definitions
│   │   │   ├── base.py        # SQLAlchemy Base class
│   │   │   └── models.py      # Graph run metadata, graph read models, events and settings
│   │   ├── access/            # Data access layer
│   │   │   ├── connection.py  # Async engine + session factory
│   │   │   ├── repositories.py # RunRepository, locked JSON merge mechanics, etc.
│   │   │   ├── reliable_plan_qualifications.py # Single-use durable qualification grants
│   │   │   ├── event_store_v2.py # SqliteEventStore: event sourcing via events_v2
│   │   │   └── jsonl_outbox.py # JsonlOutboxObserver: post-append JSONL writer
│   │   ├── projections/       # Read-model projections rebuilt from events_v2
│   │   │   ├── registry.py    # ProjectionRegistry: fan-out + rebuild_all
│   │   │   └── run_state.py   # RunStateProjector → runs projection table
│   │   ├── format.py          # Graph-only database/journal versions and event validation
│   │   ├── bootstrap.py       # Validate all journal segments, atomically recover graph-only data
│   │   ├── recovery/          # Backup utilities
│   │   │   └── backup.py      # DB backup / restore helpers
│   │
│   ├── envfiles/              # Environment file management
│   │   ├── models.py, store.py, lifecycle.py
│   │   ├── resolution.py, security.py, cleanup.py, tools.py
│   │
│   ├── git/                   # All git & repository operations
│   │   ├── worktree.py        # Git worktree management + ensure_exists()
│   │   ├── project_init.py    # Project initialization
│   │   ├── utils.py           # Git utility functions
│   │   ├── errors.py          # Git-specific error types
│   │   ├── objects.py         # Object reads and tree comparison through one Git process
│   │   ├── repos.py           # RepoInfo, BranchInfo, list_repos, get_repo, list_branches
│   │   ├── diff/              # Diff generation (absorbed from diff_ops, cached_diff_ops, cache)
│   │   │   ├── diff_ops.py    # Diff generation (branch/commit/task scopes)
│   │   │   ├── cached_diff_ops.py # LRU-cached diff operations
│   │   │   ├── lru_cache.py   # Generic LRU cache
│   │   │   └── models.py      # Diff domain models (DiffScope, ModifiedFile, etc.)
│   │   ├── ops/               # Branch, conflict, prune operations (absorbed from review)
│   │   │   ├── branch_ops.py  # Branch operations (merge, back-merge)
│   │   │   ├── conflict_ops.py # Merge conflict detection and resolution
│   │   │   └── prune_ops.py   # Selective change removal (file/hunk/line granularity)
│   │   └── testing/           # Async test execution (absorbed from review/test_runner)
│   │       └── test_runner.py # TestRunner with polling and result tracking
│   │
│   ├── graph/                 # Pure dynamic execution graph kernel
│   │   ├── cache_authority.py # Immutable cache policy, hashing, and matching
│   │   ├── command_bindings.py # Opaque check-command binding resolution
│   │   ├── command_types.py    # Shared clock, ID-generator, and event-factory types
│   │   ├── command_models.py   # Strict command payloads and command contexts
│   │   ├── region_presentation.py # Shared pure task-region snapshot representation
│   │   ├── event_emission.py   # Canonical event payload serialization and factory
│   │   ├── recovery_policy.py   # Agent-death failure/recovery record policy
│   │   ├── commands/           # Typed command registry and family implementations/adapters
│   │   │   ├── records.py      # Join and final-gate evaluation plus record handlers
│   │   │   └── final_gate_policy.py # Cohesive final-gate semantic evidence policy
│   │   │   └── patches.py      # Patch application, authority, rejection, and event helpers
│   │   │   └── schedule.py      # Seeding, scheduling, recovery, and repair command handlers
│   │   ├── compiler.py        # Routine-to-graph compiler
│   │   ├── program.py         # Input binding, publication checks and typed result
│   │   ├── delivery.py        # Coding template, coverage, exact receipts and audit authority
│   │   ├── task_identity.py   # Stable opaque task-region IDs from lossless declared owner tuples
│   │   ├── contracts.py       # Typed node/port contract registry
│   │   ├── decision_contracts.py # Authored decision answer models and immutable schema identity
│   │   ├── decision_support.py # Shared typed decision authority, evidence binding, and receipt mechanics
│   │   ├── final_audit_evidence.py # Exact candidate identity from final-check citations
│   │   ├── decisions.py       # Decision-v1 facade, family dispatch, and receipt acceptance
│   │   ├── batch_decision.py   # Batch-decision context resolution and compilation
│   │   ├── correction_decision.py # Correction-decision context resolution and compilation
│   │   ├── discovery_brief.py # Discovery-brief context resolution and compilation
│   │   ├── implementation_plan.py # Implementation-plan context resolution and compilation
│   │   ├── verification_decision.py # Verification-decision context resolution and compilation
│   │   ├── verification_assessment.py # Frozen obligations, grade thresholds, mandatory checks and linked revision evidence
│   │   ├── work_result.py       # Work-result context resolution and compilation
│   │   ├── macros.py          # Planner-facing macro expansion to low-level patch ops
│   │   ├── reliable_plan_horizon.py # Controller-owned reliable-plan horizon construction
│   │   ├── reliable_plan_amendment.py # Controller-owned amendment and correction construction
│   │   ├── reliable_plan_finalization.py # Controller-owned final acceptance, audit, and gate construction
│   │   ├── patch_task_units.py # Planner-patch unit membership, candidate bindings, and run-wide obligation scope
│   │   ├── patch_validator.py # Ordered structural, authority, and semantic patch-validation coordinator
│   │   ├── reliable_plan_policy.py # Pure reliable-plan topology, amendment, correction, and finalization policy
│   │   ├── semantic_applicability.py # Fact-backed write-worker semantic classification
│   │   ├── projection_collections.py # FrozenMap and persistent update primitives
│   │   ├── projection_models.py # Frozen grouped GraphProjection and canonical record ownership
│   │   ├── projection_queries.py # Public, copy-out projection query boundary
│   │   ├── projection_codec.py # Disposable schema/position/state/checksum checkpoint codec
│   │   ├── projections.py     # Event reducer and projection policy/read models
│   │   └── scheduler.py       # Pure readiness and lease scheduling helpers
│   │
	│   ├── graph_runtime/         # Effectful graph runtime bridge
	│   │   ├── clarifications.py # Graph clarification events, answers, and readback
	│   │   ├── conflict_resolution.py # Durable auxiliary runner jobs for paused back-merge conflicts
	│   │   ├── worktree_preparation.py # Graph start/resume worktree seeding and stale-base policy
	│   │   ├── check_execution.py # Disposable check workspace, dependencies, output, and cleanup
	│   │   ├── data_command.py   # Supervised JSON input and observation publication
	│   │   ├── runner_evidence.py # Packet, turn, command and tool callback observations
	│   │   ├── execution_trace.py # Bounded execution readback over durable observations
	│   │   ├── check_ownership.py # Built-in check workspace and supervised command receipts
	│   │   ├── gate_ownership.py # Canonical ownership receipts for submission-gate workspaces and processes
	│   │   ├── semantic_workspace_ownership.py # Semantic checkout receipts through restart and cleanup
	│   │   ├── owned_workspace_paths.py # Stable temporary location and exact owner markers
	│   │   ├── snapshot_checkout.py # Compare raw checkout bytes and modes with accepted Git objects
	│   │   ├── completion.py      # Completion witness, staged-payload, finalization, and recovery owner
	│   │   ├── controller.py      # Applies graph commands and appends events/outbox rows
│   │   ├── dispatch.py        # Outbox-to-runner/controller execution bridge
│   │   ├── lifecycle_acceptance.py # Identified graph signal obligations and applied/blocked receipts
│   │   ├── lifecycle_view.py # Graph product status from canonical facts and receipts
│   │   ├── lifecycle_service.py # Graph lifecycle signal requests and run readback
│   │   ├── execution_history.py # Bounded canonical runner execution receipts and pagination
│   │   ├── prompts.py         # Bounded prompt packets and explicit artifact excerpts
│   │   ├── rejection_evidence.py # Private bounded rejected-plan capture and isolated replay
│   │   ├── outbox.py          # Durable side-effect outbox mapping/dispatcher
│   │   ├── reliable_plan_qualification.py # Grant issuance, consumption, runtime binding
│   │   ├── evaluation_fixtures.py # Frozen model-facing tasks, commands, and five-case card
│   │   ├── evaluation_authority.py # Durable batch/case grants and launch/input admission
│   │   ├── evaluation_oracle.py # Protected candidate checks and causal product verification
│   │   ├── evaluation_probe.py # Disposable no-model proof through the frozen evaluation APIs
│   │   ├── run_budget.py      # Durable effort/deadline admission and accounting
│   │   ├── run_history.py     # Finds secrets in the commits that merging a run would add
│   │   ├── reliable_plan_scenarios.py # Graph interaction-contract and joined decision-v1 qualification
│   │   ├── joined_reliable_plan_driver.py # Disposable typed-case fixtures over GraphRunDriver
│   │   ├── health_evidence_readers.py # Shared scalar history integrity and bounded health/evidence reads
│   │   ├── node_detail_readers.py # Session-owned bounded node-detail summary/collection reads
│   │   ├── archival_readers.py # Session-owned bounded archival and patch-attempt reads
│   │   ├── file_state_readers.py # Session-owned bounded file-state and artifact authorization reads
	│   │   ├── maintained_writers.py # Transaction-scoped event-summary and artifact-reference writers
│   │   ├── snapshot_contents.py # Checks a prepared snapshot against the trees a run has accepted
│   │   ├── snapshot_publication.py # Outbox-owned exact snapshot-ref publication effect
│   │   ├── snapshot_cleanup.py # Outbox-owned snapshot and managed-ref cleanup effect
│   │   ├── runner_recovery.py # Outbox-owned runner baseline restoration and acknowledgement effect
│   │   ├── process_observation.py # Conservative platform I/O adaptation and bounded exact-stop ownership
│   │   ├── process_ownership.py # Process-local runner ownership, exact identity, and quiescence
│   │   ├── process_settlement.py # Durable post-cleanup receipts and independent exact-root observations
│   │   └── store.py           # Graph event store and summary read models
│   │
│   ├── runners/               # Agent execution: all runner types, detection, profiles
│   │   ├── interface.py       # AgentRunner protocol definition
│   │   ├── types.py           # ExecutionContext, ExecutionResult, etc.
│   │   ├── agent_factory.py   # Registry-based agent factory; each package self-registers
│   │   ├── agent_detector.py  # ToolDetector availability checks and runner configuration contracts
│   │   ├── errors.py          # Runner-specific error types
│   │   ├── output_batcher.py  # Graph runner-output batching
│   │   ├── usage.py           # Shared execution metrics and token-usage extraction
│   │   ├── graph_tool_catalog.py # Typed immutable graph-tool specifications shared by adapters
│   │   ├── planner_tools.py   # Authorized planner-tool ordering and reliable-plan preflight
│   │   ├── agents/            # Concrete agent implementations
│   │   │   ├── claude_cli/    # CLIAgent + ClaudeCliQuotaAgent (subprocess)
│   │   │   ├── codex/         # CodexServerAgent (stdio/JSON-RPC)
│   │   │   ├── openhands/     # OpenHandsAgent (local) + DockerOpenHandsAgent
│   │   │   └── mock/          # Mock agent for testing
│   │   ├── detection/         # Compatibility exports and runner configuration helpers
│   │   │   ├── __init__.py    # Re-exports ToolDetector; no separate detector registry
│   │   │   ├── config_utils.py
│   │   │   └── profile_resolution.py # Model profile → model string resolution
│   │   │   ├── phase_handler.py   # Wires agent callbacks to WorkflowService
│   │   │   ├── attempt_store.py   # Persists attempt metrics and agent metadata
│   │   │   └── event_broadcaster.py # Persists AgentOutputEvent per batch
│   │   ├── parsers/           # Stream parser protocol
│   │   │   ├── base.py        # Parser protocol (implementations live in agents/*/parser.py)
│   │   ├── profiles/          # Agent config CRUD (absorbed from agents/)
│   │   │   ├── models.py      # AgentConfigModel ORM model
│   │   │   ├── schemas.py     # AgentSchema, CreateAgentRequest, UpdateAgentRequest
│   │   │   ├── service.py     # AgentService CRUD + seed_default_agents()
│   │   │   ├── resolution.py  # Cascading agent resolution (task→step→routine→default)
│   │   │   └── errors.py
│   │   ├── runtime/           # Runner nudger, quota, repetition detection
│   │   │   ├── nudger.py      # Stuck runner nudging (timeout, nudge, kill)
│   │   │   ├── quota.py       # Agent quota tracking and enforcement
│   │   │   └── repetition_detector.py # Detects agent stuck in output loops
│   │   └── scaffolding/       # Project scaffolding (absorbed from scaffolding/)
│   │       ├── copier.py      # Copier integration
│   │       └── models.py
│   │
│   ├── state/                 # Runtime domain models (in-memory, not persisted by this module)
│   │   ├── models.py          # Run, StepState, TaskState, ActionLog, ActionEntryKind
│   │   ├── factory.py         # Create Run from RoutineConfig
│   │   └── errors.py
│   │
│   └── workflow/              # Workflow engine: state machine, signals, events, prompts
│       ├── service.py         # WorkflowService (async wrapper; owns DB session)
│       ├── errors.py          # Shared workflow and graph finalization errors
│       ├── worktree_commands.py # Shared worktree creation, commit, and reset events
│       ├── run_lifecycle.py # Shared run creation and deletion commands
│       ├── clarifications.py # Shared clarification models, validation, and formatting
│       ├── dry_run.py         # Dry run execution
│       ├── locks.py           # Task-level pessimistic locking
│       ├── worktree_mutations.py # Process-external checkout ownership; drains cancelled Git work
│       ├── graph_driver.py    # Production driver for graph-mode runs
│       ├── graph_finalization.py # Graph accepted-tree commit request and receipt owner
│       ├── events/            # Event models + persistence
│       │   ├── types.py       # All WorkflowEvent subclasses
│       │   └── logger.py      # PersistentEventEmitter: event persistence + listener fan-out
│       └── signals/           # Durable signal transport and graph lifecycle consumer
│           ├── signals.py     # WorkflowSignal enum, SignalTransport ABC, EventSignalTransport
│           └── consumer.py    # Graph lifecycle signal acceptance and delivery
│
├── ui/                        # React frontend
│   ├── src/
│   │   ├── App.tsx            # Root component + routes
│   │   ├── main.tsx           # Entry point
│   │   ├── api/               # API client functions
│   │   │   ├── client.ts      # Core API client (runs, tasks, routines, etc.)
│   │   │   └── reviewClient.ts # Review API client (diff, prune, conflicts, tests, merge)
│   │   ├── components/        # React components
│   │   │   ├── dashboard/     # Run list, filters, create modal, timeline, run board
│   │   │   ├── detail/        # Run detail, task cards, inspector, logs
│   │   │   │   ├── AttemptContent.tsx          # Shared attempt grades, prompts, feedback, and body content
│   │   │   │   ├── FanOutContent.tsx            # Shared fan-out progress, child headers, and metadata
│   │   │   │   ├── RunTraceExplorer.tsx         # Paged graph runner history and current node evidence
│   │   │   ├── guidance/      # Agent guidance panel
│   │   │   ├── routines/      # Routine cards
│   │   │   ├── run/           # Run control (resume dialog)
│   │   │   ├── review/        # Review & merge workbench (22 components)
│   │   │   │   ├── ReviewMergeTab.tsx          # Master container; coordinates all sub-panels
│   │   │   │   ├── FileListSection.tsx          # Changed file list with stats
│   │   │   │   ├── DiffViewer.tsx               # Unified diff renderer (binary + large diff support)
│   │   │   │   ├── DiffDialog.tsx               # Modal diff viewer with expand/collapse
│   │   │   │   ├── HistoryPanel.tsx             # Commit history list for the run branch
│   │   │   │   ├── TaskFilesPanel.tsx           # Per-task file attribution and diff links
│   │   │   │   ├── BranchStatusSection.tsx      # Ahead/behind indicator + back-merge option
│   │   │   │   ├── MergeReadinessBar.tsx        # Four-gate merge readiness display
│   │   │   │   ├── BackMergeBanner.tsx          # Back-merge status and revert button
│   │   │   │   ├── BackMergeModal.tsx           # Trigger back-merge with conflict preview
│   │   │   │   ├── MergeConfirmModal.tsx        # Final merge confirmation dialog
│   │   │   │   ├── ConflictFileList.tsx         # Conflict file sidebar with keyboard nav
│   │   │   │   ├── ConflictResolverDialog.tsx   # Per-block conflict resolution dialog
│   │   │   │   ├── ConflictBlock.tsx            # Single conflict block renderer
│   │   │   │   ├── AgentResolveConflictsModal.tsx # Dispatch agent to fix conflicts
│   │   │   │   ├── TestPanel.tsx                # Test execution UI with run/results
│   │   │   │   ├── TestLogsDrawer.tsx           # Scrollable test output log drawer
│   │   │   │   ├── AgentFixTestsModal.tsx       # Dispatch agent to fix failing tests
│   │   │   │   ├── PruneModeProvider.tsx        # Context provider for prune selection state
│   │   │   │   ├── PruneToolbar.tsx             # Preview/Apply/Cancel prune actions
│   │   │   │   ├── PrunePreviewModal.tsx        # Shows resulting diff before applying prune
│   │   │   │   └── PruneGutter.tsx              # Clickable gutter for hunk/line selection
│   │   │   └── *.tsx          # Shared UI (Layout, Sidebar, StatusBadge, etc.)
│   │   ├── context/           # React contexts (create-run, settings)
│   │   ├── hooks/             # Custom React hooks
│   │   │   ├── useReview.ts                     # TanStack Query hooks for all review operations
│   │   │   ├── useReviewKeyboardShortcuts.ts    # Keyboard shortcuts (j/k/[/]/Shift+P/t)
│   │   │   └── (other hooks)
│   │   ├── lib/               # Utilities (formatting, etc.)
│   │   ├── pages/             # Page components
│   │   └── types/             # TypeScript type definitions
│   ├── tests/                 # Vitest tests
│   ├── vite.config.ts         # Vite configuration + API proxy
│   └── package.json           # npm dependencies
│
├── tests/                     # Python tests
│   ├── unit/                  # Pure function tests (fast)
│   ├── integration/           # Real DB/file tests
│   ├── e2e/                   # End-to-end tests
│   └── fixtures/              # Test data
│       └── routines/          # Sample routine YAML files
│
├── routines/                  # Production routine definitions (YAML)
├── examples/routines/         # Example routine templates
├── examples/recovery/         # No-model lifecycle/successor preparation, bounded diagnostics and opt-in isolated model probes
├── docs/                      # Documentation
│   ├── ARCHITECTURE.md        # This file
│   ├── intent/                # Design documents (PRD, slices)
│   ├── ui/                    # UI-specific documentation
│   ├── planner/               # Planner system documentation
│   └── plan-runner/           # Plan runner documentation
├── scripts/                   # Development scripts
│   ├── backend_recovery/      # Disposable control, release observations and independent workspace grader
│   ├── browser/               # Scoped static preview, browser checks and model-free preflight
│   ├── serve.py               # Server entry point
│   ├── restore_from_journal.py # Restore empty DBs from JSONL via events_v2
│   └── seed_db.py             # Obsolete; create seed data through CLI/API lifecycle
├── docker/                    # Docker configuration
│   └── Dockerfile.agent-server
│
├── AGENTS.md                  # Coding agent instructions
├── CLAUDE.md                  # Redirects to AGENTS.md
├── pyproject.toml             # Python project configuration
└── config.json                # Global app configuration
```

---

## Core Concepts

### Routine/Run Model

- **Routine**: A git-versioned YAML template defining a multi-step workflow
- **Run**: An execution instance of a routine against a specific project
- **Step**: A group of related tasks within a run
- **Task**: An individual unit of work (building, verifying)
- **Attempt**: A single try at completing a task (tracks tokens, duration)

### Named graph programs

The loader accepts either `steps` or `graph.version: 1`. A data program names
receivers, producers and a terminal result. The consuming port determines
the schema. Bound record IDs, the effective schema and the approved command
are checked again on publication. A successful observation can describe a
product failure. Only the declared mechanical check decides its own duty.

The opt-in `coding-v1` preset uses the same task expansion for fixed work and
accepted proposals. The graph command that accepts the proposal also writes
the operations, edges and units. Writers follow the accepted predecessor.
Optional inspection results join before the writer. The audit resolves
each original handoff, revision chain, verifier and required command on its
exact snapshot. A concurrent audit covers a fixed prefix. The final result
requires the audit for the current prefix and the applicable integration
observation. Checkout ownership still serializes physical mutations.

With `review: feature`, a task contributes to a product goal. Its reviewer
grades the assigned objective. The goal stays open for an independent audit.
The planner's `finish` requests that audit. The graph can open one corrective
planning decision on a failed audit of current work, preserve the accepted
prefix and bind the exact finding to the correction. A fixed program or
exhausted decision allowance stops with a reason. See the
[ownership rules](plans/backend-recovery/design.md#where-coding-policy-goes).

Creation and start go through the API for online clients. A coding grant
binds the committed inputs, approved commands, configured agents, model
assignments and launch choices. Consuming it and creating the run share a
transaction. This preflight gives no evidence of model performance. Legacy
reliable-plan scenarios retain their own qualification. See the
[operator guide](reviews/backend-recovery/operator.md) and
[evidence ledger](reviews/backend-recovery/requirements-ledger.md).

### Workflow States

**Run Status:** `DRAFT` → `ACTIVE` ↔ `PAUSED` → `COMPLETED`/`FAILED`

**Task Status:** `PENDING` → `BUILDING` → `VERIFYING` → `COMPLETED`/`FAILED`

### Builder/Verifier Cycle

Each task goes through:
1. **Builder Phase** - Agent implements the task (fresh LLM context)
2. **Gates Check** - Verify checklist items are complete
3. **Verifier Phase** - Agent grades each requirement (fresh LLM context)
4. **Pass/Fail** - Either proceed to next task or retry with revision

### Cost and Token Telemetry

`ModelTokenUsage` is a frozen, append-oriented **execution × model** fact; it
is not a provider-call trace because the current runners cannot reliably retain
provider-call identity. Its canonical OpenTelemetry GenAI fields are
`gen_ai_usage_input_tokens`, `gen_ai_usage_output_tokens`,
`gen_ai_usage_cache_read_input_tokens`,
`gen_ai_usage_cache_creation_input_tokens`,
`gen_ai_usage_reasoning_output_tokens`, and
`gen_ai_response_finish_reasons`. Cache token components are included in input;
reasoning tokens remain observable but are not charged a second time. Each fact
also preserves `cost_usd`, `latency_ms`, and `rate_missing` at execution time.

Phase 1 persists graph `node_usage_recorded` facts idempotently and exposes only
their graph rollup through `GET /api/runs/cost-rollup`. Provider-billed built-in
runner defaults must resolve to a matched, nonzero rate in `model_costs.yaml`.
Local/no-provider-cost models must instead be represented by an explicit
zero-rate table entry; a missing rate is surfaced as `rate_missing=true`, never
silently classified as local. Runners with no baked-in model default are
classified separately as `no_static_default`, so runtime discovery is not
mistaken for a zero-cost provider. Budget blocking, alert thresholds, and
per-profile effort configuration remain Phase-2 work.

### Graph Planning

Graph-mode runs are the default execution carrier. `GraphRunDriver` seeds a
routine into graph events, drives scheduler ticks, dispatches leased executable
nodes, records file-state boundaries, and bridges terminal graph state back onto
the run read model. Planner-chain support replaces the retired parent/child
oversight carrier: delegated child-style work is represented as graph planner
generations and horizon regions inside one run, not as separate child runs.

The old live parent/child oversight API and UI have been removed. Historical
fields such as `parent_run_id` and `oversight_state` remain read-only so archived
runs and event logs can still be replayed.

### Managed graph submission protocol

Managed runner submission is a four-boundary durable protocol:
`baseline_captured` → `submission_staged` → `completion_witnessed` →
`finalized`. The submit tool runs while the runner turn is still active and can
therefore report only `rejected` or `durably_staged`; it must never synchronously
claim `finalized_accepted`. Successful runner return triggers a separate final
worktree capture and `runner_completion_witnessed` event. Only that witness can
authorize the later atomic finalization that records `runner_execution_finalized`,
accepts callback/output records, completes the node, binds downstream inputs,
and releases the lease. `finalized_accepted` is consequently a durable activity
and runtime-health readback disposition, not an in-turn tool acknowledgement.

Restart reconciliation validates the exact staged CAS hash/size, staged and
final Git ref/commit/tree identities, execution and lease generation, and final
boundary before finalizing a witnessed attempt exactly once. A staged attempt
without a completion witness fails closed into managed restoration and retry;
legacy histories never infer a witness. Recovery retains the staged Git ref and
CAS identity for inspection while cleaning only transient baseline/final/recovery
refs. Durable dispositions distinguish `restored_unwitnessed`,
`restored_boundary_mismatch`, `restored_artifact_missing`, and
`restored_artifact_corrupt`, so missing/corrupt evidence is not mislabeled as a
worktree-boundary mismatch.

A boundary lists the same changes whether or not the agent committed them. What
`git status` no longer reports after a commit comes from comparing the captured
tree with the baseline tree, and from what the baseline itself listed. Write
authority, recovery and candidate inspection all work from that list. Recovery
restores files and leaves the agent's commits on the run branch. When a failed
attempt changed more files than one event can list, recovery restores the whole
baseline, which also removes ignored files such as installed dependencies.

Before a worker starts, the runtime executes the same required commands declared
by the routine's `auto_verify` contract plus the configured repository merge
gate and records a tree-bound baseline. Submission reruns that contract against
the exact candidate tree before staging. A failure remains blocking unless its
complete stable fingerprint was present in the baseline and that fingerprint is
explicitly authorized by the durable node contract; prose claims that a failure
is "unrelated" have no effect. `graph_submission_gate_audited` workflow events
are canonical for baseline, failed, and successful attempts. The
`graph_submission_gate_audits` SQL table is a disposable bounded read model keyed
by canonical event position, not an independent source of truth.
Submission witnesses bind command outcomes to the staged snapshot and cite the
canonical candidate audit. When the full reports would fill the graph event
envelope, the witness records command summaries with command and output hashes.
The canonical baseline and submission audits retain the available diagnostics.

The repository's supervised project test command caps pytest's automatic worker
count at six and relies on the command deadline for tests without explicit timeout
markers. Repositories can set `test_command_timeout_seconds` in
`.task-world/config.yaml` for their validation host. When the supervisor stops a
command at its deadline, Task World records a validation blockage with the audit
reference and retains the candidate for operator review. It rejects the incomplete
check without charging the model's repair allowance.

A repository can set `host_validation_command` in `.task-world/config.yaml`.
This adds a required project command to the same gate. Task World tells the
managed builder about the command from its durable pre-agent baseline. The
builder completes its own checks and submits with host validation pending.
The gate records the host result for the exact candidate tree. A failed host
check blocks staging even when its failure also occurred at baseline. The
verifier can use the host check receipt for the candidate snapshot it receives.
This command covers the host tests declared by the repository. The repository
instructions still specify any additional builder-owned checks.

For static pages, [the browser helper](../scripts/browser/README.md) runs
Playwright in a separate stdio MCP process in each assigned checkout. Codex
Server supplies the named servers in `thread/start` under `config.mcp_servers`.
A task or step can set `include_verifier: true` on one server to give its
verifier an independent instance. Other builder servers stay private. The
host command replays saved interactions against the submitted tree. A
successful preview alone does not satisfy a declared host check.

Submission gates and disposable semantic runner checkouts record physical
ownership before Git prepares their workspaces. Python processes can reuse
bytecode in each workspace's private runtime cache, which is removed with that
workspace. A gate's supervised command can start after its process receipt is
committed. Ownership survives runner finalization until checkout removal is
confirmed. Startup and lifecycle effects
hold the checkout when process or Git settlement is uncertain. Recovery verifies
the exact owner marker in the stable system temporary directory before removing
a workspace. The run detail polls a bounded canonical tail for cleanup attention
and reports when the evidence is partial.

Built-in graph checks record ownership of their checkout and each supervised
dependency or check command. During restart reconciliation, the driver checks
the exact lease and recorded process group before removing a disposable
checkout and settling its lease. A missing supervisor identity or interrupted
Git operation retains the reservation for inspection. A settled interrupted
check enters the normal runtime-death recovery policy. A healthy check settles
its owner before publishing its result.

### Graph execution deadlines and liveness

Before submission, ordinary graph executions have no default wall-clock limit.
`max_runner_starts` counts starts. It never sets a timer. The baseline command
records the shorter of any explicit `execution_budget_seconds` and the run's
`graph_execution_budget.max_execution_wall_seconds`. The baseline timestamp
always records the start. Only a recorded duration creates a deadline, which
both submission admission and liveness reconciliation enforce. Lease renewals,
redelivery and restart preserve that deadline, including the former two-hour
default on existing attempts. Whole-run limits, individual check timeouts and
the staged close and recovery deadlines apply independently.

Independent liveness reconciliation scans ACTIVE graph runs in bounded keyset
pages. Its retry budget is derived from semantic graph progress and canonical
`graph_runtime_reconciled` events, so restarting the server or merely keeping an
async task alive cannot reset the budget. An owned driver with a staged,
unwitnessed execution past its durable staging deadline, an expired active
execution lease, or a canonically observed missing runner process is quiesced
and re-armed; exhaustion enqueues an ordinary pause signal. The scan also covers
`resuming` runs once their resume signal is settled, but there it only replaces a
missing driver: recovery before activation belongs to the driver that owns it.
Runner liveness is
deliberately simple: a runner is alive exactly while its `execute()` call runs
in this server process, and its lease is heartbeated for that time. Adapters
wait for the processes they start, so work after a process exits (submitting,
a CLI repair turn) is ordinary runner work. After a restart, runners from the
previous server process are dead; if a PID the runner reported is still alive,
it is stopped before recovery. Process trees are not otherwise tracked. Codex
Server, Claude CLI and OpenHands local are graph runners; OpenHands Docker is
not, because it has no teardown contract.
`graph_runtime_supervision` is the disposable observation cache used to
avoid unbounded event scans.

### Graph lifecycle and transaction boundaries

Graph runs use graph commands and canonical graph events for applied lifecycle
and transition legality. The shared run row still supplies configuration,
worktree location, and creation metadata; its `status` and
`pause_reason` do not authorize graph work. The graph driver, dispatch, callback
admission, supervision, and startup re-arm read graph facts and pending durable
intent. `scripts/check_graph_lifecycle_boundaries.py` enforces this source
boundary as a pre-commit hook.

Graph runs store their plan in the embedded routine and graph events. The
current ORM schema has no `steps`, `tasks`, or `attempts` tables.
Routine context names survive project API export and embedded run creation.
At dispatch, a missing name can be recovered from the run's embedded task
when its ordered sources match the compiled sources. The compiled bindings
still control which paths and sections the runtime reads.
`api/presenters/graph_steps.py`
serves the existing `run.steps[].tasks[]` response shape from the embedded
routine and current bounded graph task/node snapshot. Graph status, pause
reason, and available actions continue to come from the lifecycle view.
Run detail and the evidence digest share that bounded step/task summary; missing,
stale or truncated summary owners expose unavailable counts rather than zero.
`api/presenters/graph_readback.py` enriches activity/SSE and history from explicit
step/task ownership and the embedded routine. Ambiguous task-only labels remain
unavailable. `graph_runtime/execution_history.py` reads paged runner baselines
and each selected execution's latest boundary fact using scalar event fields;
it never loads boundary manifests or replays a checkpoint. History displays
worker/verifier/planner executions and keeps finalized execution distinct from
accepted task state. The History tab polls while the run is nonterminal and
loads older executions explicitly. Current node evidence is opened separately;
retained graph history does not claim historical prompts or tool logs. Usage is
aggregated from canonical execution-bound usage facts, with missing facts and
missing rates explicit.
Run metrics use maintained usage and aggregate timing/action facts. Missing
per-model usage or rates yields unavailable cost, never a guessed model price.
The supported store contains graph runs only. It has no legacy execution
discriminator, snapshot expansion, clarification-row store or retirement-ID
policy. See [Storage and recovery](reviews/graph-only-cutover/storage-and-recovery.md).

Graph lifecycle REST requests enqueue a durable signal and return `202 Accepted`.
That response establishes requested intent, not an applied transition.
`GraphRunLifecycleService` owns graph start, pause, cancel, resume, and run
readback for the REST API, CLI, and graph driver. It uses the injected signal
transport for API requests and the durable event transport for local callers.
`SignalConsumer` applies graph lifecycle policy. The graph
acceptor appends `GraphLifecycleObligationAccepted` and `SignalProcessed` in one
database transaction owned by the consumer. The lower-level acceptor does not
commit. Each obligation uses the enqueued signal position as its stable identity;
duplicate delivery with matching payload returns the same obligation, while a
conflicting payload is rejected. A pending stop signal or accepted stop
obligation fences new graph admission. The scheduler and baseline capture
recheck the stop fence within their graph event write transaction. Automatic
clarification continuation has the same stop fence; a graph position check
alone does not cover a newly enqueued or accepted lifecycle obligation.

The controller plans against immutable graph state before acquiring SQLite's
writer lock, then validates the following authority inside `BEGIN IMMEDIATE`:

| Command boundary | Authority owner | Required check before append |
| --- | --- | --- |
| All graph commands | `GraphEventStore` canonical graph stream | Expected graph position still matches. |
| `schedule_tick`, `record_runner_baseline` | `lifecycle_acceptance.has_pending_graph_stop` | Re-read queued and accepted unresolved stop intent; reject new admission when present. |
| Identified automatic `resume` | Lifecycle obligations and clarification identity | Re-read the stop fence even when graph position is unchanged; exact pause/answer identity remains required by the pure command. |
| `complete` | Transactional graph outbox | Re-read required effects; pending or failed effects block completion. |
| Callback and execution-bound commands, including `dispatch_failed` | Canonical lease and execution identity | Match the exact lease, generation and execution; stale delivery cannot act for a replacement owner. `dispatch_failed` additionally refuses a started execution. |

Graph events and outbox rows commit together. Physical runner/Git effects happen
after that transaction and provide their own completion receipts. When adding a
command that depends on facts outside the graph stream, identify its fact owner
and its commit-time check here; unchanged graph position is insufficient proof
that those facts remain valid. The unchanged-head stop races are exercised in
`test_clarification_continuation_acceptance.py`; the unchanged-head required-effect
race is exercised in `test_graph_controller_transactions.py`.

Deterministic configuration failures before runner start use `dispatch_failed`,
bound to the exact node, lease, generation and execution. It refuses an already
started execution, revokes the lease and records a non-retryable dispatch failure
with the original cause. Missing Agent bindings and invalid runner contracts do
not emit `agent_died`. Transient database/I/O delivery failures retain outbox
retries; executions that have started retain the existing recovery protocol.
Lifecycle readback exposes the current dispatch cause without changing graph
lifecycle authority or selecting a replacement Agent.

Pending graph signals are redelivered on startup.

Physical stop, runner recovery, graph commands, and Git work run outside that
acceptance transaction. For pause and cancel, the consumer first prevents new
driver admission, cancels and joins the driver and exact runner owners, drains
owned recovery work, and verifies that no owned writer or active lease remains.
Only then does the graph command apply `paused` or `cancelled`; an identified
`GraphLifecycleObligationResolved` event records `applied`. Failed quiescence
records a `blocked` receipt with an error and leaves the stop fence in force.
While stopping, public readback exposes the current stop obligation's blocked
error; an older blocked start or resume error cannot replace it.
Restart scans unresolved obligations and resumes or explicitly blocks their
work. Runner ownership covers registered tasks and processes, not arbitrary
detached processes.

Operator reopen is an identified resume request with an operator request ID
and human actor supplied to the graph command. Automatic restart, liveness
reconciliation, and clarification answers do not create that authorization.
When a graph resume requests a runner or configuration change, the consumer
commits a neutral `AgentChangedEvent` before accepting the graph resume command
or arming its driver. Redelivery compares the persisted selection and does not
repeat an identical change. Graph resume supports `continue`; the REST boundary
rejects `reset_worktree` for graph runs because destructive preparation has no
graph replay receipt.
A driver that refuses, crashes on or cannot recover a run asks for the pause with
`GraphRunLifecycleService.pause_undriven_run`. Unlike the operator's pause it also
applies while the run is `resuming`, so a refused resume ends `paused` with its
reason and can be resumed again once the cause is fixed. A
graph pause records its reason and optional error detail in the canonical
pause transition. Public pause diagnostics come from the latest applied graph
pause and clear on resume or replacement by a later pause; metadata row
`pause_reason` and `last_error` do not supply them.
The shared worktree preparer can create or recover a missing graph checkout
before start or resume. Its failure records a worktree effect and leaves the
graph obligation blocked for retry; it does not write row lifecycle state.
Startup recovery repairs disposable runtime and compact views before classifying
graph history, then uses graph state and outstanding obligations. Each run has
an independent recovery transaction; a rejected historical replay cannot stop
other runs from recovering. Archival maintenance rotates through dirty runs
with a caller-owned cursor so a failed rebuild cannot starve later generations.
Runtime and archival maintenance replay share bounded projection owner extraction
and enforce canonical event schemas and relationships.
Missing accepted records or physical quiescence evidence remain failures;
recovery does not invent records, edges, or worktree state.
Clarification answers remain bound to their pending task action. Graph work can
complete only with accepted outcomes, no open execution attempt or recovery,
and no outstanding required graph outbox effect. Outbox rows are required
effects (dispatch, publication, cleanup, recovery, and validation environment
work); token/output telemetry does not hold terminal completion.

Canonical graph `completed` means graph work passed its completion command.
`GraphRunFinalizer` then records a worktree commit request, performs Git under
process-external checkout ownership, and records a commit receipt or failure.
The accepted tree and receipt are checked on retry; if Git succeeded before
the receipt committed, recovery observes the matching branch tree and records
the missing receipt without repeating the commit. Public graph status is
`finalizing` before the receipt, `finalization_failed` after a failed attempt,
and `completed` only with the completed receipt. `GraphRunLifecycleView`
combines graph state, pending intent, blocked obligations, and finalization
events for API/CLI status and available actions. This read projection cannot
grant transition authority. Supported graph history remains readable; missing
current graph authority or summary gaps are unavailable, and cannot be replaced
by workflow-row status or fabricated draft/empty-count readback.

Startup worktree retention rechecks each run's lifecycle immediately before
Git deletion while holding a database write transaction. Only a graph whose
public lifecycle is `completed` with an accepted-tree finalization receipt can
expire; the receipt timestamp starts its retention period. Active, paused,
stopping, failed but resumable, finalizing, failed finalization, cancelled, and
unresolved graph worktrees remain retained. Row status cannot authorize checkout
deletion; only graph completion and its accepted-tree receipt can do so.

A managed staged submission emits `runner_submission_staged` followed by the
typed `runner_close_requested` event. Each canonical event owns one required
outbox effect: staged `snapshot_publish` and exact `runner_close`, respectively.
The close row is inserted first and uses its canonical event ID; existing
databases keep their unique `graph_outbox.event_id` index without schema
changes. Snapshot delivery waits while the exact close effect remains pending,
in backoff, or failed. The callback records a trusted
`graph_runner_close_delivery_observed` event before invoking the runner's stop
transport and records its acknowledged delivery separately. A restart never
resends a close whose first delivery began without a trustworthy acknowledgement;
it recovers the unwitnessed attempt. Outbox close and snapshot work defer while
the local runner owns the worktree, so neither effect waits on the runner's
worktree lock before the stop request can be delivered. Recovery and witnessed
finalization require the runner's owned process or task to have exited before
capturing or restoring the worktree. A host runner reports its exact process
identity; successful `runner.execute` return records exit only after that
identity is gone. Recovery drains observed owned resources and joins the local
runner task, then persists `process_tree_quiesced` before workspace transfer.
Missing metadata, an uninspectable process, or an active owner keeps the fence.
Detached children that escaped observation are outside this contract and are
not certified by the exit or quiescence event.

Graceful server shutdown uses that same full fence rather than cancelling only
the outer driver task. It binds `server_shutdown` recovery semantics before
cancellation, awaits every runner-owned execution, drains the safe recovery and
snapshot effects, proves owners and active leases absent, and only then records
the recoverable `PAUSED/server_shutdown` workflow state. A replacement consumer
can resume from the same database and worktree; recovery is complete before any
new lease is granted.

Controlled live recovery drills may arm one exact graph crash boundary through
`ORCHESTRATOR_GRAPH_CRASH_BARRIER`. The value is a strict JSON object containing
`schema_version: 1`, `authorization:
"operator-authorized-live-crash-drill"`, the exact `run_id`, exact
`execution_id`, and one `point`: `after_staging_pre_witness` or
`after_witness_pre_finalization`. The feature is disabled when the variable is
absent or blank; any other malformed or unauthorized value fails startup
closed. At the exact boundary the executor atomically writes a bounded state
record under `.orchestrator/state/crash-barriers/` and waits for the matching
opaque release token in its sibling `.release` file. This makes arrival and
release externally observable and deterministic without inferring timing. A
persisted `reached` record owned by a prior process is marked
`consumed_after_process_loss` and cannot stop recovery a second time.

Schema 2 preserves that exact-execution contract while supporting the production
case where execution IDs do not exist until scheduling. It requires the same
authorization literal, an exact run ID, a bounded nonce, the fixed target
`{"kind":"worker","semantic_stage":"effectful_batch"}`, and exactly the ordered
slots `after_staging_pre_witness` then `after_witness_pre_finalization`. A file
lock plus atomic replacement binds slot 1 to the first matching canonical
execution observation. Slot 2 can bind only to a distinct higher-generation
successor of that same node after the projection proves slot 1 recovered as
`restored_unwitnessed` with retry authorized. Each slot persists its node,
execution, lease/generation, serving PID/create-time, configuration hash, opaque
token, timestamps, and status. A replacement serving process consumes a reached
slot only when the old PID is definitively absent; live, reused, inaccessible,
or malformed identity/state fails closed.

Operators can use `orchestrator --json crash-barrier-status` or
`GET /api/runs/{id}/graph/crash-barrier` for bounded readback without disclosure
of release tokens. `orchestrator --json crash-barrier-crash --slot N` acts only
when the selected slot is reached and its PID/create-time exactly matches the
official supervisor's current isolated serving child after fresh kernel identity
verification. It signals only that child's process group and refuses missing,
stale, reused, uninspectable, or mismatched identities.

### Immutable Graph Projection

`GraphProjection` is a schema-37, grouped, deeply immutable read model. Its
root groups and every reachable projection model are frozen; dynamic indexes use
`FrozenMap`, ordered collections use tuples, and reducers make persistent
updates with `model_copy`/`map_set` rather than mutation. `RecordStore.by_id`
is the sole owner of complete canonical accepted/output records; other groups
retain identifiers or summaries. The projection does not maintain a duplicate
projected record/value hierarchy or conversion registry.

Every `outbox_requeued` event remains in run history, including its actor and
the preceding delivery failure. Only a human actor increments the manual
retry count used by evaluation. Older disposable checkpoints rebuild that
count from the original events.

Only `projection_models.py`, `projection_collections.py`,
`projection_queries.py`, `projection_codec.py`, and `projections.py` may read
physical grouped storage. Modules outside the graph package import query
functions and types from `orchestrator.graph`, never a graph submodule. Query functions own storage
access and return immutable values or fresh public copies.

`payload_registry.py` explicitly keeps or discards every serialized event field
in each of the projection, light, summary and node-detail read modes. The two
sets must be disjoint and exhaustive; adding an optional event field without a
read-contract decision fails registry validation. Worker `implementation_notes`
are retained for execution and node detail, while light and summary reads omit
them. The checkpoint source fingerprint includes this registry, so a retention
change invalidates old disposable checkpoints and rebuilds from canonical events.

Checkpoints are disposable accelerators. Complete runtime state lives in the
dedicated `graph_projection_checkpoints` owner with position, projection schema
version, serialized grouped state, and checksum. It is read only when its
metadata, direct Pydantic state validation, and checksum agree. Relationship
correctness remains at event acceptance and reducer/index writes. The
separate `graph_projection_snapshots` owner contains only response-bounded
public fields and is validated by position plus graph read-contract revision;
public packing therefore cannot disable checkpoint-plus-tail execution. Maintained node
progress at read-contract revision10 retains the canonical event position of
actual work admission (lease grant, or a progressed historical carrier). This
orders current versus superseded failure ownership independently of phase-local
attempt numbers. Exact current candidate producers and candidate-bound verifier
incarnations own current retry metadata before local counters are compared.
Within that family, equal local worker/verifier counters retain worker budget
precedence. Ready transitions retain their own event position, including retries
on an existing node; accepted reports retain their producing work incarnation.
Schema25 stores only scalar incarnation provenance in node runtime, leases and
candidate summaries. Semantic verification summaries retain the exact consumed
candidate record ID and event position, so a reused logical candidate ID cannot
transfer old reports or budgets to a new producing incarnation. Missing current
semantic record/position facts are explicitly ambiguous; a genuinely absent
semantic row can still support unique historical report-only readback. Prospective command events have no canonical position, so work/grant provenance stays absent until persistence. Public node and lease adapters exclude these internal scalars. Historical semantic verification naming a literal retained candidate record binds that exact record independently of pre-created node order. Accepted candidate
callbacks bind the trusted request lease,
execution and generation in the existing canonical provenance carrier. Candidate
selection orders producing work before receipt position, so late old outputs
cannot replace a current report. Serving candidate provenance is copied from a
public canonical scalar query. Missing exact or ambiguous reused execution facts
make progress unavailable. Schema24 checkpoints are rejected and replayed;
serving revisions7/8/9 remain unavailable until maintenance rebuilds both owners.
Canonical `CandidateRecord` and generic `OutputRecord` candidate carriers retain
the same exact producer ownership. Current work is ordered against the candidate's
producing incarnation, so a late accepted record cannot re-date an old execution.
Missing exact producing-incarnation facts keep progress unavailable. Fan-out
planner producers are fetched only by the bounded current candidate IDs.
An exact current verifier report can grade a worker with a different local counter,
while newer unverified work exposes unavailable grades and preserves revision
reasons. Pending sibling creation and late usage/output callbacks do not advance
that ownership. Older serving caches remain unavailable until the
explicit maintenance owner rebuilds them; API readers never repair them.
Missing, malformed, stale, or version-mismatched runtime checkpoints are
rebuilt by fixed-batch startup/maintenance replay from the durable event stream,
while request-time recovery remains bounded. The permanent
`graph-projection-boundaries` pre-commit hook rejects storage-boundary and
public-import violations. Executable closure evidence is the canonical event
behavior matrix, every-split incremental and checkpoint-tail replay,
model-derived flexible-JSON checkpoint coverage, and direct performance tests.
The direct performance gate replays each 10,000-event scenario after one warmup,
uses three samples, asserts exact behavior cardinality, and requires a median
under one second.
The same bounded snapshot retains exact current candidate/report identity, with
ambiguous owners unavailable. Report reasons explain the current candidate;
current grades and outcomes additionally require the matching work incarnation.
Independent verifier local attempt numbers and node names are not authority.
Historical reports remain in full-node details; unavailable serving owners are
rebuilt by maintenance, never repaired by API reads.

Implementation-plan authority comes from an accepted exact schema declaration
and the plan record selected by an independent plan-verification input binding.
Historical generic plans retain their existing exact report-based selection;
decision-v1 requires the binding. An unrelated artifact containing `batches`,
or an unselected same-role artifact, cannot change write admission or final-gate
obligations. Pending and failed plan verification still constrain work; effectful
construction separately requires a passing report. Bound consumers use their
exact plan and report, including correction lineage. Shared pure queries read
inline content or controller-validated referenced content and interpret the
supported batch identities consistently. Selected but invalid authority blocks
admission instead of silently becoming an absent plan.

Typed plan-verifier packets judge proposed work and substantive validation,
including ordered baseline preconditions, without requiring future implementation
results. Their original grade thresholds still determine acceptance. Correction
schema v3 is phase-bound: a rejected initial plan can supply a full `replace_plan`
before any independent plan acceptance or effectful authorization; accepted-plan
amendments retain addition-only preservation rules. Packets include the full
proposal, frozen requirements, exact failure evidence and applicable revision
rules. Schemas, choices and receipt hashes select the same phase. Each proposal
requires a fresh independent verifier before implementation. Batch-decision v2
describes the unchanged conservative amendment rules in its generated schema.
Corrective work uses `scope_items_to_repair` aliases enumerated from exact
accepted scope entries. Semantic scope text keeps its meaning and constraints;
the selector does not reinterpret prose as paths. The generated schema, frozen
context, compiler resolution and receipt hash share those choices.
DiscoveryBrief v3 permits an explicit empty question list with a substantive
rationale when the frozen facts suffice. Selected current-fact questions remain
mandatory: read-only discovery must answer them in the plan summary. Its actual
work contract and protected question context include those same obligations
and distinguish present observations from future implementation prerequisites.

Reliable-plan dogfood uses the public `usage_metrics_view` carrier query and
the `ReliablePlanEvaluationConfig`, qualification, result, comparison artifact,
and fixed model-evaluation manifest/report models exported by
`orchestrator.graph`. The incident-derived
`reliable-plan-fff4f6b7-v1` fixture is a strict typed manifest, not a passing
attestation. `run_reliable_plan_scenarios` executes every manifest entry and a
qualification can be built only from its returned product-path results; all ten
must pass before Luna successor planning may be enabled. Production issuance
runs those scenarios server-side and stores an opaque, single-use qualification
reference in `reliable_plan_qualifications`; `POST /api/runs` atomically binds
that reference to one run, and the graph driver revalidates the binding before
seeding the bounded sequential capability into the initial planner. The
supported profile has a controller-owned two-horizon budget. Each successor
inherits the skeleton and selected model/profile while the durable budget is
decremented; each horizon may materialize exactly one effectful batch, and a
successor may advance only to the next horizon after a passing predecessor
report. A third successor is rejected by the controller. Caller-supplied authorization
facts and copied, unknown, or already-consumed references cannot enable the
gate. The validated arm assignments are also compiled into the trusted planner
payload: the first planner receives its planner model and the authorized child
receives the declared successor-planner model, which the graph runner factory
uses as its per-node model override. Node-detail rows
durably own objective, work mode, scope, bound requirements, correction and
current-readiness reasons, actual check bindings/definitions, verifier rubrics,
usage, and hydration facts independently of the bounded event tail. Live evaluation is a
credential/server-gated API harness documented in
`docs/dynamic-graph/dogfood-reliable-plan-evaluation.md`; it does not start a
server or manufacture missing model evidence.

The default-collected sequential product-path integration module enters through
`POST /api/runs` and `POST /api/runs/{id}/start`, uses the durable event signal
transport and consumer, and drives two serialized horizons through
`GraphRunDriver`, `GraphController`, and `GraphDispatchExecutor` against a file
SQLite database and real Git worktree. It asserts that the second effectful
topology is absent until the first verifier and check are accepted, that the
selected runner configuration reaches runtime construction unchanged, and that
fresh verifier executions plus check receipts precede workflow completion. The
same default-collected module covers an exact-evidence corrective cycle, public
API cancellation while a runner is live, graceful shutdown and reconstruction
before redispatch, and oversized semantic output exhausting exactly three
attempts before a publicly observable `graph_blocked` pause. The superseded
scripted dynamic-E2E module was removed so the merge gate has one authoritative
joined product-path contract.

---

## Event & Signaling System

The system uses two separate mechanisms for communicating about workflow state: **Events** (what happened, immutable history) and **Signals** (what to do next, consumed once).

### Lifecycle decision ownership

Graph run lifecycle belongs to `graph/commands/lifecycle.py`. A queued signal records a request, accepted
events record a decision, projections show its applied facts, and runner
quiescence or accepted-tree receipts establish physical completion. The graph
workflow row is historical compatibility data and cannot authorize graph work.
Historical replay applies accepted repeat, jump, and reset payloads without
reading files.
The [transition ownership inventory](reviews/centralize-transition-decisions-ownership.md)
defines the completed P/M/G/O/A contracts; the integration handoff is historical setup evidence.

See the [field inventory, producer map, coordination invariants, and transition
table](reviews/centralize-transition-decisions-ownership.md) for the exact
contracts. `scripts/check_transition_ownership_boundaries.py` enforces
production producer and writer boundaries in the pre-commit gate, including
route-owned gate eligibility, monitor-owned lifecycle legality, and
caller-inferred step completion. Resume action readback can advertise a flow
that still requires explicit runner selection; request acceptance and signal
application validate that selected runner and configuration again.

Conditional progression persists the exact tracker snapshot returned by its
pure owner. Manual skip returns a typed terminal/stay-paused/rearm disposition
with a durable progression identity. Graph clarification continuation remains a
graph-kernel decision bound to identified PAUSE/RESUME obligations. The retired
mutable `transition_*` and `check_*` adapters are not public APIs; scenario tests
that need mutable fixtures adapt public pure decisions only under `tests/`.

Graph lifecycle requires identified quiescence and finalization receipts.
Request availability models an initiable flow; application rechecks physical
safety and the target effect's durable operation identity.

### Events

Canonical graph events use `EventEnvelope` and the typed graph payload registry.
They own applied lifecycle, node/task progress, approval and clarification
requests/answers, runner attempts and recovery. `run_lifecycle_changed` is the
lifecycle authority; run metadata never substitutes for it.

Shared metadata events inherit `WorkflowEvent` and carry `timestamp`, `run_id`
and `event_type`. The supported workflow map contains these live families:

| Family | Supported events / purpose |
| --- | --- |
| Run metadata | `RunCreated`, `RunDeleted`, `RunMetadataUpdated`, `AgentChangedEvent` |
| Worktrees | `RunWorktreeCreationRequested/Failed`, `RunWorktreeUpdated`, `RunWorktreeCommitRequested/Completed/Failed`, `RunMergeBackCompleted` |
| Graph effect receipts | `GraphFinalizationBaselineAccepted`, `GraphRuntimeReconciled`, `GraphLifecycleObligationAccepted/Resolved`, `GraphRunnerRuntimeObserved`, `GraphRunnerCloseDeliveryObserved`, `GraphSubmissionGateAudited` |
| Control intent | `SignalEnqueued`, `SignalProcessed` |
| Runner activity | `AgentOutputEvent`, `AgentErrorEvent` |
| Review | `PruneApplied`, `TestRunStarted`, `TestRunCompleted`, `ConflictResolved`, `BackMergeReverted` |

Legacy lifecycle, step/task/attempt/checklist/fan-out/approval workflow event
families are not deserializable or importable. Human decisions use graph-owned
request, answer and disposition events.

### How Events Flow

Accepted workflow events are stored in `events_v2`, and event-backed read-model
updates are applied through projectors. Graph lifecycle commands emit canonical
graph events. Legacy step/task/attempt, approval, fan-out and lifecycle mutation
events are unsupported; shared graph runner, worktree and review metadata
retain their live contracts.

```
Graph command or shared workflow writer
        ↓
SqliteEventStore.append()           ← writes to events_v2 table (primary store)
        ↓
ProjectionRegistry                  ← fan-out to registered projectors
  └── RunStateProjector             → updates runs read-model table
        ↓
JsonlOutboxObserver                 ← appends to .orchestrator/state/history.jsonl
        ↓
loop.create_task(manager.broadcast_event(event))   ← WebSocket fan-out to all connected UIs
```

**Storage compatibility and bootstrap:** Database format 1 is identified by SQLite `user_version`; each journal record requires `format_version: 1`. Startup refuses unsupported databases before serving or adding tables. Bootstrap validates every discovered segment and the active journal, including graph envelope identities and supported metadata payloads, before atomically inserting events and rebuilding run metadata. Unsupported envelopes, legacy snapshots/events and conflicting records fail the whole import. Populated SQL remains authoritative; its recovery inputs are still checked. Current graph runtime views are rebuilt through graph-owned recovery. There is no migration or automatic deletion/recreation. See [the backup/reset/recovery procedure](reviews/graph-only-cutover/storage-and-recovery.md).

**High-frequency output:** Graph dispatch batches runner output with `OutputBatcher` before persisting `AgentOutputEvent` records.

### Signals

Signals are durable control requests. Unlike applied lifecycle events, a queued signal records intent; for graph runs, acceptance creates an identified obligation and acknowledgement in one transaction, followed by a separate applied or blocked receipt.

**Signal types** (`WorkflowSignal` enum in `src/orchestrator/workflow/signals/signals.py`):

| Signal | Purpose |
|--------|---------|
| `PAUSE` | Pause the run |
| `RESUME` | Resume a paused run |
| `CANCEL` | Cancel and terminate the run |

**Transport abstraction:** `SignalTransport` ABC with two implementations:
- `EventSignalTransport` — stores `SignalEnqueued` / `SignalProcessed` events in `events_v2`
- `InMemorySignalTransport` — for testing

**Signal flow:**

```
API route (e.g. POST /api/runs/{id}/pause)
        ↓
Graph lifecycle request handler
        ↓
EventSignalTransport.enqueue()      ← writes SignalEnqueued event to events_v2
        ↓
SignalConsumer accepts the graph lifecycle obligation
        ↓
Graph command quiesces the runner, applies the transition, and records a receipt
```

### Interaction Between Signals and Agent Runners

Graph pause and cancel use the quiescence protocol described above to stop
registered runner owners and verify their exit before reporting the applied
stop. Runner output and usage records are persisted by graph dispatch using
the shared `OutputBatcher` and `extract_metrics_and_usage` helpers.

External clients may call the orchestrator REST API directly, but this is
not an active agent-runner backend. Graph runners use the per-execution MCP
transport for scoped callbacks.

---

## Module Import Discipline

The supported application surface is organized into **10 public modules**:

`api`, `cli`, `config`, `db`, `envfiles`, `git`, `graph`, `runners`, `state`, `workflow`

Each public module exposes its supported surface via its `__init__.py`. **Never
reach into a module's sub-packages from outside that module.** If a symbol you
need isn't exported yet, add it to the relevant `__init__.py` rather than
importing from the internal sub-path. Direct imports from a public module's
root implementation files are also unsupported; callers should use the public
facade.

```python
# ✓ correct — import from module top-level
from orchestrator.runners import CLIAgent, CodexServerAgent

# ✗ wrong — reaching into sub-packages
from orchestrator.runners.agents.claude_cli.agent import CLIAgent
```

`artifacts` and `graph_runtime` are immediate source packages with
`__init__.py`, but they are lower-level implementation surfaces rather than
additional public application modules. Existing callers still import some of
their root files directly. Migrating those callers and pruning the exposed
surface requires a separate caller inventory; they are not silently treated as
new public facades.

The pre-commit hook (`scripts/check_module_imports.py`) currently enforces only
cross-module imports that enter a sub-package directory for nine of the ten
public modules. It does not yet cover `graph`, direct imports from root
implementation files, or the `artifacts` and `graph_runtime` implementation
packages. Expanding that enforcement requires the explicit caller migration
above; new code must still follow the public-facade rule.

---

## Tech Debt

### ~~TD-01: Backward-compat Shims After Module Consolidation~~ — RESOLVED

Most backward-compat runner shim files were removed as part of module
consolidation phase 3 (commit `38102b4`): `runners/openhands.py`,
`runners/openhands_docker.py`, `runners/openhands_common.py`,
`runners/codex_server.py`, and `runners/codex_server_common.py`. The root-level
`orchestrator/executor.py` and the legacy `runners/executor.py` were removed
during execution-mode retirement. Parser shims were removed and parsers now
live in their respective runner packages behind the runners facade.

---

### ~~TD-02: Duplicate Agent Detection Systems~~ — RESOLVED

`runners/detection/detector.py` has been deleted. `ToolDetector` now lives solely in `runners/agent_detector.py`. The `detection/` sub-package re-exports from `agent_detector.py` for backward compatibility. The API route (`GET /api/agent-runners`) imports from `agent_detector.py` directly.

---

### ~~TD-03: Process-Local Active-Run Registry~~ — RESOLVED

Graph lifecycle readback derives state from canonical graph events. The
process-local active-run registry and retired lifecycle projector were removed.

---

### ~~TD-04: `StepSkipped` Dual-Field Inconsistency~~ — RESOLVED

Legacy step mutation events are unsupported; graph events own step progress.

---

### ~~TD-05: `scheduled_resume_at` Is a Stub~~ — RESOLVED

The retired signal runtime has been removed. The `scheduled_resume_at` DB column remains for future use.

---

### TD-06: `InMemoryLockManager` Does Not Raise `LockTimeoutError`

`LockTimeoutError` is defined but `InMemoryLockManager` never raises it — locks simply expire passively (no contention detection). This means the pessimistic locking contract is not enforced in practice. Tests document this as a known gap.

---

### ~~TD-07: Unimplemented Task Phase Schema~~ — RESOLVED

The unused `PhaseType` enum, `PhaseConfig` model, `TaskConfig.phases` field, planner-agent routine override fields, and phase validator path have been removed. Fresh databases are created directly from the current ORM schema, so no historical phase columns remain.

---

### TD-08: Dead Codex HTTP-Era Code

RESOLVED: `create_session_payload()` has been removed from `runners/agents/codex/common.py`. It was dead code from a previous HTTP-based Codex integration.

---

### ~~TD-09: `EventBroadcaster` Opens a New DB Session Per Output Line~~ — RESOLVED

The retired `EventBroadcaster` was removed. Graph dispatch persists batched
output through `OutputBatcher`.

---

### ~~TD-10: `git/repos.py` Deprecated Parameter~~ — RESOLVED

The deprecated `include_remote` parameter has been removed from `list_branches()` in `git/repos.py`. All callers have been updated to use `local_only` instead.

---

### ~~TD-11: `RunWorkflow` Constructor Arity~~ — RESOLVED

The retired `RunWorkflow` and `AgentRunnerExecutor` were removed.

---

## API Routes

### Core

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/api/config` | Global configuration |
| GET | `/api/agent-runners` | List the four selectable backends as `AgentRunnerOption[]`: OpenHands local/Docker, CLI subprocess, and Codex Server |
| GET | `/api/agent-runners/local-models` | Discover models from a local OpenAI-compatible LLM server |
| GET | `/api/agent-runners/{type}/model-profile-defaults` | Get Agent Runner Model Defaults for a runner type |
| PUT | `/api/agent-runners/{type}/model-profile-defaults` | Set Agent Runner Model Defaults for a runner type |
| GET | `/api/agents` | List Agent IDs, editable names, system prompts and model profiles |
| POST | `/api/agents` | Create an agent config |
| GET | `/api/agents/{id}` | Get agent config by ID |
| PUT | `/api/agents/{id}` | Update agent config |
| DELETE | `/api/agents/{id}` | Delete agent config |
| POST | `/api/agents/{id}/reset-prompt` | Reset system_prompt to default_prompt |

Routine, step and task `builder_agent` / `verifier_agent` fields bind stable Agent
IDs, which the compiler persists in executable nodes. Display-name changes do not
change bindings. Missing referenced IDs fail explicitly during dispatch. Defaults
are `default-planner`, `default-builder`, and `default-verifier`; app startup and
standalone graph creation seed these identities without resetting renamed Agents.
Ordinary dispatch uses task `profile` before Agent `model_profile`, resolves the
selected runner's saved profile defaults, then falls back to the runner model.
Sealed reliable-plan assignments bypass this mutable settings resolution.

### Routines

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/routines` | List available routines (supports `?include_archived=true`) |
| GET | `/api/routines/{id}` | Get routine details |
| POST | `/api/routines/validate` | Validate a routine YAML |
| POST | `/api/routines/{id}/archive` | Archive a routine (hidden from listings) |
| POST | `/api/routines/{id}/unarchive` | Unarchive a routine |

### Repositories

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/repos` | List all repositories |
| GET | `/api/repos/{name}` | Repository details |
| GET | `/api/repos/{name}/branches` | List branches |
| GET | `/api/repos/{name}/routines` | List routines in a repo |
| GET | `/api/repos/{name}/routines/{id}` | Get routine from a repo |

### Runs

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/runs` | Create a new run |
| POST | `/api/runs/reliable-plan-qualification` | Issue single-use authority after legacy scenario qualification or an exact `coding-v1` launch preflight |
| GET | `/api/runs/reliable-plan-evaluation/manifest` | Read the frozen five-case model card, model-facing inputs, routine identities and protected oracle digest |
| POST | `/api/runs/reliable-plan-evaluation/preflight` | Validate the selected card/model arm and five prepared source repositories, then issue durable case authority and normal create-request bundles; no model execution |
| GET | `/api/runs/reliable-plan-evaluation/results/{run_id}` | Return the bound case’s recorded verdict, including after restart or expiry. An unrecorded case returns HTTP 409. |
| POST | `/api/runs/reliable-plan-evaluation/results/{run_id}/record` | Inspect the settled case’s canonical evidence and exact Git products, apply the protected protocol and save the verdict in one transaction. Concurrent or repeat requests for the same evidence return the saved receipt. A failed verdict stops the batch. |
| GET | `/api/runs/reliable-plan-evaluation/batches/{reference}/results` | Read all five fixed members, complete/incomplete/failed status, canonical aggregate usage and retained stop evidence, including after expiry |
| GET | `/api/runs` | List runs (filterable) |
| GET | `/api/runs/fleet` | Full-history fleet search and composed filters (`search`, `status`, `repo_name`, `recent_hours` by `updated_at`, `needs_input`), deterministic `updated_at`/ID descending pages (`limit` 1–100, `offset`); returns fleet running and matching counts, generation time and explicit status/attention completeness. Search matches ID, repo, routine ID/name and status; project matches a case-insensitive substring. Needs-input returns confirmed actionable requests and reports unknown classifications separately. Each request scans history in bounded batches; results can change between pages. |
| GET | `/api/runs/cost-rollup` | Aggregate canonical graph `node_usage_recorded` facts by day, node kind, model, profile, and/or run |
| GET | `/api/runs/{id}` | Get run details |
| DELETE | `/api/runs/{id}` | Delete run |
| POST | `/api/runs/{id}/start` | Start run execution |
| POST | `/api/runs/{id}/pause` | Pause run |
| POST | `/api/runs/{id}/resume` | Resume run |
| POST | `/api/runs/{id}/cancel` | Cancel run |
| GET | `/api/runs/{id}/evidence-digest?max_nodes=3&include_node_evidence=true` | Bounded run summary with the same actionable approvals and clarifications as Needs Input. `pending_action_count` is the full count. Null means incomplete and zero means confirmed empty. Pages contain up to 100 action identities. Pass `pending_actions_next_offset` as `pending_actions_offset` for the next page. `graph_facts_status` and per-node `evidence_status` describe graph evidence coverage separately. |
| GET | `/api/runs/{id}/trace` | Bounded graph runner execution history (`limit` 1–100, exclusive `before` cursor); explicit availability, latest boundary facts, and owner labels |
| GET | `/api/runs/{id}/activity` | Activity log (paginated, compact `payload_mode=summary` by default; use `payload_mode=full` for transcript payloads) |
| GET | `/api/runs/{id}/activity/stream` | Activity SSE stream (compact `payload_mode=summary` by default; use `payload_mode=full` for transcript payloads) |
| GET | `/api/runs/{id}/guidance` | Aggregate guidance for agents |
| GET | `/api/runs/{id}/artifacts/{sha256_hex}?offset=0&limit=65536` | Authenticated, run-referenced byte range after complete blob verification (`0 <= offset`, `1 <= limit <= 1,048,576`) |
| GET | `/api/runs/{id}/graph/events` | Graph event log for a run |
| GET | `/api/runs/{id}/graph/result` | Typed result, source records, definition and outstanding duties. Returns 409 until available |
| GET | `/api/runs/{id}/graph/executions/{execution_id}/trace` | Packet and transport references, commands, evaluation evidence and next action. Optional `unit_id` and `revision` guards |
| POST | `/api/runs/{id}/graph/units/{unit_id}/resolution` | Resolve an exhausted unit. Supply the observed `expected_revision` to reject stale decisions |
| GET | `/api/runs/{id}/graph/health` | Bounded graph health snapshot: scheduler, lease, blocker, patch, verifier, and pending-gate facts; no raw event payloads |
| GET | `/api/runs/{id}/graph/runtime-health?gate_cursor=0&gate_limit=10` | Bounded durable driver/reconciliation, verified runner-process identity/heartbeat, staged/witness/finalized attempt, lease/disposition, and submission-gate audit facts; diagnostic output tails are omitted |
| GET | `/api/runs/{id}/graph/gate-cleanup` | Current submission-gate and semantic checkout cleanup issues from a bounded event tail, with completeness for each |
| GET | `/api/runs/{id}/graph/crash-barrier` | Bounded exact-run crash-drill plan and slot identities; release capabilities are never returned |
| GET | `/api/runs/{id}/graph/scheduler` | Graph scheduler buckets and leases |
| GET | `/api/runs/{id}/graph/decisions` | Graph human decisions, appeals, and review readiness |
| GET | `/api/runs/{id}/graph/patches` | Graph patch proposal/result readback |
| GET | `/api/runs/{id}/graph/topology` | Byte- and count-bounded archival topology page |
| GET | `/api/runs/{id}/graph/final-blockers` | Byte- and count-bounded final-invariant blocker page |
| GET | `/api/runs/{id}/graph/regions` | Byte- and count-bounded task-region and blocker page |
| GET | `/api/runs/{id}/graph/file-state` | Bounded, cursor-paged graph file-state boundary report (`from_position`, `limit`, `path_limit`) |
| GET | `/api/runs/{id}/graph/nodes/{node_id}` | Graph node detail with inputs, outputs, callbacks, file-state, semantic stage/horizon, declared artifact/batch/check/verifier obligations, readiness, usage, and hydration facts |
| GET | `/api/runs/{id}/branch-status` | Run branch, final commit, accepted tree and merge disposition |
| POST | `/api/runs/{id}/back-merge` | Pull source branch into run |
| POST | `/api/runs/{id}/merge-back` | Merge run branch into source |

A merge-back with the `merge` strategy adds the run's own commits to the source
branch. A secret that an agent committed is still in them, also after its snapshot
was refused or a later commit removed the file. Such a merge returns 409
`secret_in_run_history` with the paths and commits, before the main checkout is
touched. The rules are those of the snapshot check, so only files that look like
secrets by name, or that the routine declares secret, are found. A `squash` leaves
the run's commits behind and is not checked.

The topology, final-blocker, and region routes share one archival publication
position. Graph appends mark that generation dirty; background maintenance
publishes all three owners atomically. While maintenance is catching up, reads
return a structured retryable 503 and never replay history. Clients may pass
`expected_position`; a different current position returns a structured
retryable 409 so the complete three-view read can restart from a new anchor.

### Review & Merge Workbench

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/runs/{id}/review/diff` | Unified diff (scope: aggregate/commit/task; optional ref, context_lines) |
| GET | `/api/runs/{id}/review/diff/files` | Modified files with change stats (scope: aggregate/task) |
| GET | `/api/runs/{id}/review/commits` | Commit history from source-branch merge-base to HEAD |
| POST | `/api/runs/{id}/review/prune/preview` | Preview prune selection (no worktree change) |
| POST | `/api/runs/{id}/review/prune/apply` | Apply prune and create audit commit |
| POST | `/api/runs/{id}/review/revert-file` | Revert single file to base-branch state |
| POST | `/api/runs/{id}/review/test` | Start async test run; returns test_run_id (202) |
| GET | `/api/runs/{id}/review/test/{test_run_id}` | Poll test status and results |
| GET | `/api/runs/{id}/review/conflicts` | List conflict files with structured blocks |
| POST | `/api/runs/{id}/review/conflicts/agent-resolve` | Queue a graph-runtime conflict-resolution job (202) |
| GET | `/api/runs/{id}/review/conflicts/agent-resolve` | Read the latest conflict-resolution job |
| GET | `/api/runs/{id}/review/conflicts/agent-resolve/{job_id}` | Read a conflict-resolution job by ID |
| POST | `/api/runs/{id}/review/conflicts/{file_path}/resolve` | Apply per-block resolutions for a file |
| GET | `/api/runs/{id}/review/merge-readiness` | Evaluate 4 merge gates (clean_merge, no_unresolved_conflicts, tests_pass, no_active_jobs) |
| POST | `/api/runs/{id}/review/revert-back-merge` | Revert last back-merge commit (HEAD must be merge commit) |

**Review Schemas** (`src/orchestrator/api/schemas/review.py`):
- `DiffResponse`, `DiffFileEntry` — diff text and file change stats
- `CommitEntry` — commit metadata (sha, short_sha, message, author, timestamp)
- `FilePrune`, `PruneSelection`, `LineRange` — prune request bodies
- `PrunePreviewResponse`, `PruneApplyResponse` — prune results with stats
- `ConflictBlock`, `ConflictFile` — conflict file/block structure
- `BlockResolution`, `ConflictResolutionRequest`, `ConflictResolutionResponse` — resolution inputs/outputs
- `TestRunRequest`, `TestRunResponse`, `TestRunResult`, `TestSummary` — test execution lifecycle
- `BackMergeResponse`, `Gate`, `MergeReadiness` — merge readiness evaluation

### Clarifications

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/runs/{id}/tasks/{tid}/clarifications/pending` | Get pending request |
| GET | `/api/runs/{id}/tasks/{tid}/clarifications` | Get graph clarification history |
| POST | `/api/runs/{id}/tasks/{tid}/clarifications/{rid}/respond` | Answer questions |
| GET | `/api/runs/{id}/pending-actions` | List actionable graph clarifications and reached human decisions; returns 503 when current action readback is unavailable or incomplete |

### Environment Files

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/runs/{id}/env-files` | List managed env files |
| GET | `/api/runs/{id}/env-files/snapshots` | List snapshot points |
| POST | `/api/runs/{id}/env-files/revert` | Revert to snapshot |
| POST | `/api/runs/{id}/env-files/copy-back` | Copy files to target dir |

### WebSocket / MCP

| Protocol | Path | Description |
|----------|------|-------------|
| WebSocket | `/ws/runs/{id}` | Real-time run updates |
| SSE | `/mcp-graph/{token}/sse` | Per-execution graph MCP server-sent events |
| HTTP | `/mcp-graph/{token}/messages` | Per-execution graph MCP messages |
| Streamable HTTP | `/mcp-graph/{token}/mcp` | Codex CLI graph tools for the active execution |

For a CLI subprocess with command `codex`, the driver launches `codex exec --sandbox workspace-write --json` by default. Saved `--full-auto` arguments are translated at launch. Graph execution requires a fresh local `exec` in the assigned worktree. The evidence digest uses the driver's configuration check. Model selection is validated separately.

The adapter gives each execution’s Streamable HTTP server a distinct name in the Codex command-line configuration. Its approved tool catalog comes from the graph node. On an authenticated Orchestrator, the child receives a bearer valid only for that endpoint. Closing the execution revokes the endpoint and bearer.

---

## CLI Commands

```bash
# Routine management
orchestrator routine list

# Run management
orchestrator run list --status active
orchestrator runs create <routine> --repo <name> --branch <branch> --agent <type> --config-json '<json>'
orchestrator runs create feature-delivery --repo <name> --branch <branch> --agent codex_server --qualify
orchestrator runs start <id>
orchestrator run agents <run-id>
orchestrator runs replay-journal --since 2026-03-09T10:00:00Z

# Development server
orchestrator serve --reload --no-supervisor

# Bounded process-state readback (JSON)
orchestrator --json server-status

# Disabled-by-default operator-authorized graph recovery drill
orchestrator --json crash-barrier-status
orchestrator --json crash-barrier-crash --slot 1
```

---

## Technology Stack

### Backend
- Python 3.12+
- FastAPI (async web framework)
- SQLAlchemy 2.0 (async ORM)
- SQLite + aiosqlite (database)
- Pydantic v2 (validation)
- GitPython (git operations)
- Click (CLI)
- uvicorn (ASGI server)
- httpx (async HTTP client)

### Frontend
- React 19 + TypeScript
- Vite 7 (build tool)
- TailwindCSS 4 (styling)
- TanStack Query (data fetching)
- React Router 7 (routing)

### Development
- uv (package management)
- pytest + pytest-asyncio (testing)
- pyright (type checking)
- ruff (linting/formatting)
- Vitest (frontend testing)

### Documentation Maintenance

When adding new modules, API routes, or CLI commands, update this file and `AGENTS.md` to reflect the changes. The directory map above and the API routes table should stay in sync with the codebase.

---

## Production Release Gate — Codex Server Variants

> **BLOCKED** — neither `codex_server` (local) nor `codex_server_remote` may be enabled in production until all conditions below are resolved.

Both Codex Server agent variants (`codex_server.py` and `codex_server_remote.py`) are present in the codebase and exposed through `GET /api/agent-runners`. They are **not production-ready**. The following runtime risk items from `docs/codex-server/context/open-risks.md` remain open and are blocking:

| Risk ID | Description | Blocking Variant |
|---------|-------------|-----------------|
| R-01 | Payload drift — Codex API response shape may change without notice | Both |
| R-02 | Remote timeout/retry behaviour under network partition not validated | Remote |
| R-03 | REST and MCP callback parity not fully confirmed across both variants | Both |
| R-04 | Tool allow-list enforcement not tested end-to-end (only unit-level) | Both |
| R-05 | Bearer token leakage risk in error paths not audited | Remote |
| R-06 | Codex CLI version compatibility detection may fail silently | Local |

**Promotion criteria:** All six risk items must be resolved, associated integration tests merged to `main`, and a follow-up release-readiness document signed off before either variant is enabled as a production default. Static checks (ruff, pyright, pre-commit) passing is a necessary but not sufficient condition.

---

## Key Files for New Contributors

| Purpose | File(s) |
|---------|---------|
| Understand the domain | `docs/intent/03-PRD.md`, `docs/intent/10-SLICES-OVERVIEW.md` |
| API structure | `src/orchestrator/api/app.py`, `api/routers/*.py`, `api/presenters/*.py` |
| Core workflow logic | `src/orchestrator/workflow/service.py`, `workflow/run_lifecycle.py`, `workflow/worktree_commands.py` |
| Data models | `src/orchestrator/state/models.py`, `config/models.py` |
| Database schema | `src/orchestrator/db/models.py` |
| Agent implementations | `src/orchestrator/runners/agents/*/` |
| Static browser checks | [`scripts/browser/`](../scripts/browser/README.md) |
| Frontend entry | `ui/src/App.tsx`, `ui/src/pages/*.tsx` |
| Test examples | `tests/unit/*.py`, `tests/integration/*.py` |
| Review API routes | `src/orchestrator/api/routers/review.py` |
| Paused graph conflict jobs | `src/orchestrator/graph_runtime/conflict_resolution.py` |
| Graph worktree preparation | `src/orchestrator/graph_runtime/worktree_preparation.py` |
| Review schemas | `src/orchestrator/api/schemas/review.py` |
| Git diff/prune/conflict ops | `src/orchestrator/git/diff/diff_ops.py`, `git/ops/prune_ops.py`, `git/ops/conflict_ops.py` |
| Review diff domain models | `src/orchestrator/git/diff/models.py` |
| Async test runner | `src/orchestrator/git/testing/test_runner.py` |
| Review frontend components | `ui/src/components/review/ReviewMergeTab.tsx` |
| Review API client | `ui/src/api/reviewClient.ts` |
| Review hooks | `ui/src/hooks/useReview.ts`, `ui/src/hooks/useReviewKeyboardShortcuts.ts` |

### Review Workflow Events

The following event types (`src/orchestrator/workflow/events/types.py`) are emitted by review operations and persisted to the activity log:

| Event | Trigger | Key Fields |
|-------|---------|------------|
| `PruneApplied` | Prune apply completes | commit_sha, files_affected, hunks_removed, lines_removed |
| `TestRunStarted` | Test run begins | test_run_id |
| `TestRunCompleted` | Test run finishes | test_run_id, status, duration_ms |
| `ConflictResolved` | Conflict file resolved | file_path, remaining_conflicts |
| `BackMergeReverted` | Back-merge undone | reverted_commit, new_head |

### Administrative run discard

`uv run orchestrator serve --maintenance` starts an execution-disabled server for operator cleanup. Stop the normal server and its owned processes first. Maintenance starts no signal consumer, conflict-resolution jobs, startup recovery, archival worker, model runner, worktree cleanup, or journal bootstrap. Reads remain available; mutations other than run deletion return 503.

`DELETE /api/runs/{run_id}?discard=true` is available only in this mode. It emits the canonical `RunDeleted` tombstone without replaying graph history, applying graph cancellation, or collecting artifacts. Source events and artifacts remain retained for audit. Normal deletion continues to reject active and paused runs. Pending signals and lifecycle obligations exclude tombstoned runs; archival maintenance selects only runs that still exist. Restart without `--maintenance` after cleanup.

### Graph-only persistence

The supported store has no historical run exceptions or retirement list. Every
fleet identity uses the same run repository and graph readback. Missing current
graph facts are explicitly unavailable, including fleet status and attention
completeness. See [Storage and recovery](reviews/graph-only-cutover/storage-and-recovery.md)
and [the cutover requirements ledger](reviews/graph-only-cutover/requirements-ledger.md).

### Frozen model qualification

The evaluation preflight binds exactly five committed source trees, embedded
routines, substantive task protocols, protected commands, model assignments and
oracle identities. It runs deterministic qualification once and returns normal
create requests with distinct single-use qualification and case grants. It
starts no model. The initial deterministic qualification can take several
minutes; clients must allow for that foreground request.

| Scope | Runner-start reservations | Rejected answers | Wall time |
| --- | --- | --- | --- |
| One execution | 1 | 2 | 180 seconds |
| One case | 16 | 32 | 2,880 seconds |
| Fixed five-case batch | 80 | 160 | 14,400 seconds |

Canonical baselines charge starts conservatively, including a reservation whose
process never launches. Admission also guards actual CLI/Codex model starts.
Counts and absolute deadlines survive restart; submission checks, staged close
and adapter completion remain inside the whole-turn allowance. Deadline stop
begins before persistence so a held SQLite writer cannot extend model work.

Frozen source admission inventories physical files, including ignored paths.
Prepared checkouts permit only the exact server-generated metadata recorded
after fresh worktree creation; embedded cases do not discover or copy outside
routine assets. Independent result checks read exact Git objects and canonical
candidate/check/report/decision relationships. Controlled fault findings use a
strict structured byte-mismatch diagnostic verified against the candidate.

Resource proof uses typed post-cleanup settlement facts and independent exact
reported-process observations. HTTP handlers do not inspect the executor's
mutable registry. Missing settlement, unknown identity or a surviving reported
root cannot qualify. Deliberately detached descendants remain outside the
supported runner contract. Old observations retain their readback but do not
gain invented settlement evidence.

Cases settle in canonical card order through the explicit record endpoint;
ordinary start/resume cannot skip a missing predecessor or a retained stop.
GET case and batch results remain inspection-only after deadline expiry. The
no-model public-path command is:

```bash
uv run python examples/evaluation/qualify_frozen_cases.py --workspace /private/tmp/frozen-evaluation-proof
```

Use a fresh workspace. Scripted results prove infrastructure and protected
checks; actual model qualification is a separate requested execution. Current
acceptance evidence is in
[the qualification ledger](reviews/real-model-qualification/requirements-ledger.md).
