# F02 / F04 — stable Agent bindings and effective profiles

Implemented in `/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world`.
No live database, server, credentials, paid model transport, or canonical historical
events were changed. No migration framework or runtime name-compatibility path was added.

## Behavior and ownership

- `config.resolve_agent_id` is the one pure inheritance rule: task, step, routine,
  then role-specific default ID. Compiler worker, verifier, planner, and fan-out
  nodes call it and persist IDs. Default IDs are `default-builder`,
  `default-verifier`, and `default-planner`.
- Routine/step/task and graph-node Agent fields validate an opaque ID grammar.
  Names remain editable labels. Dynamic dispatch also validates explicit bindings;
  an empty/malformed explicit value cannot select a default silently.
- `runners.resolve_agent_binding` loads through `AgentService.get_agent` by ID,
  returns a typed Agent plus effective profile, and raises `AgentNotFoundError`
  when the ID is absent. Dispatch uses this resolver for both prompt and profile.
  The old name-only and prompt-only resolution surfaces are gone; their test files
  now cover the used binding resolver rather than an unused compatibility helper.
- Effective profile is task specification `profile` before Agent `model_profile`.
  `StaticGraphAgentFactory` uses the existing pure model resolver against the
  operator-selected runner's saved defaults, then its configured model. It never
  changes the selected runner. Verifier nodes now retain the task profile too.
- Validated sealed reliable-plan assignments remain the first branch in runner
  construction. Mutable profile defaults cannot override them.
- App startup and initial graph creation seed factory IDs. Seeding is idempotent
  by ID and preserves edited names/prompts/profiles. Concurrent bootstrap is tested.
  When a deleted default is recreated and its original display name belongs to a
  different Agent, seeding chooses an available deterministic label such as
  `Builder (default-builder)`. It never adopts that other Agent by name.
  Dispatch itself does not recreate missing records.
- The actual UI has no routine Agent-binding editor/picker: `RoutineLibrary`
  lists, selects, and archives templates; `RoutineValidatorModal` validates YAML.
  The Agents settings card now exposes the ID for authoring, explains task-profile
  precedence, and accurately warns that deleting a referenced ID blocks dispatch.
  Agent CRUD already uses IDs. Runner selectors continue using runner identities,
  a separate concept. Relevant routine-authoring instructions and architecture
  documentation were updated.

## Counterexamples and product evidence

1. Baseline: **147 passed** across Agent resolution/service, model profile,
   compiler, Agent API, model-default API, and prompt-dispatch cases.
2. Before the fix, the new real API/SQLite/saved-YAML/graph test failed because
   an API-created Agent ID loaded no prompt (`None`); default IDs were random.
3. With identity repaired and before profile construction was enabled, the same
   product path failed with actual constructed runner config `{"model":"base"}`
   instead of `{"model":"task-model"}`.
4. The passing product test POSTs an Agent with architect profile, PUTs distinct
   settings for Codex Server and CLI, saves and reloads YAML binding its ID and
   designer task profile, persists/seeds/schedules the graph, and assembles
   production dispatch context before and after the real Agent rename API call.
   Both prompts retain `Retain this exact instruction.`; the durable worker field
   remains the same ID. Production `GraphDispatchExecutor` prompt construction
   retains that prefix. `StaticGraphAgentFactory` constructs the real selected
   Codex Server adapter with exactly `{"model":"task-model"}`. No execution or
   paid transport is started. DELETE then causes explicit `AgentNotFoundError`
   on assembly of that same persisted dispatch.
5. A second real API case renames the default, creates a different Agent using
   its old label, and reseeds without changing the renamed binding. Deleting the
   default and creating another graph restores its ID under an available label,
   preserving the custom Agent. The first implementation produced a real SQLite
   unique-name error in this case; the repaired ID-based bootstrap passes.
6. Unit matrices prove task/Agent profile precedence, selected-runner model
   defaults/fallback/no-override cases, no name-based lookup, malformed-ID
   rejection at all authoring boundaries, compiler inheritance at all levels,
   and propagation of task profile into both worker and verifier.
7. The existing reliable-plan dispatch-packet product test now installs a
   conflicting mutable architect model default. Its sealed assignment still
   determines the adapter and actual JSON-RPC thread-start packet.

## Verification

All Python commands use `UV_CACHE_DIR=/private/tmp/task-world-uv-cache`,
`PYTHONPATH=$PWD/src`, and `uv run --no-sync --offline`; pytest cache is redirected
to `/private/tmp/task-world-architecture-pytest-cache`.

- Final focused test command covers `test_agent_resolution`,
  `test_agent_system_prompt`, `test_agent_service`, `test_model_profiles`,
  `test_graph_dispatch_profiles`, `test_graph_compiler`, `test_graph_models`,
  `test_graph_agent_prompt_dispatch`, `test_agent_identity_profile_dispatch`,
  `test_api_agent_configs`, `test_api_model_profiles`, and
  `test_reliable_plan_dispatch_packet`: **300 passed in 10.78 seconds**.
- Targeted Pyright: **0 errors, 0 warnings**.
- Targeted Ruff check: **passed**; owned Python changes formatted.
- `scripts/check_graph_projection_boundaries.py`: **passed**.
- Existing Agents UI suite: **19 passed**.
- The parent owns the full repository gate and independent validation.

## Existing operational state at cutover

This worktree intentionally does not upgrade existing data. Old installations can
contain factory Agents under generated UUIDs and embedded routine/compiled-node
bindings containing names. A stopped-writer, backed-up, inspected one-off cutover
must preserve the chosen default records' current prompts/profiles while assigning
the stable factory IDs, and update editable routine bindings to those/custom IDs.
Do not infer Agent identity from a display name alone. Existing compiled history
must not be rewritten speculatively; old name-bound executable state needs an
explicit operational disposition or a newly compiled run. Read-only history is
not a runtime name-resolution path. Nothing in this implementation touches the
live database or automatically remaps legacy rows.

## Approval-review incident

Automatic approval review rejected a proposed deletion of the old resolution
module and duplicate tests as broader than the stable-ID change. That deletion
was not performed. The safer completed alternative retains the module/test
files, makes the typed binding resolver a production dependency, and tests its
ID/profile behavior. No approval remains pending for this alternative.

## Full-gate follow-through: explicit fixture bootstrap

The parent's full default gate exposed raw-event fixtures that initialized SQLite
but bypassed both app startup and `seed_run`. Their dispatch now correctly raised
`AgentNotFoundError` before reaching the intended test boundary. An AST-scoped
edit added explicit `seed_default_agents` calls to 36 fresh-session setup sites
in the six assigned files: cache authority, decision recovery crash matrix,
decision runtime, submission quality gates, patch acknowledgement recovery, and
crash barriers. Embedded subprocess source and isolated rejection-replay
databases were excluded. No assertions, expected failures, dispatch behavior,
or runner selection were weakened.

The production-owned disposable `SqliteGraphProbe.initialize` had the same real
initialization gap: qualification scenarios seed raw graph facts directly and
scenario 4 calls production dispatch assembly. The public all-ten product-path
qualification test reproduced `AgentNotFoundError: default-builder` before the
repair. Its initializer now explicitly seeds the Agent records. Five analogous
initial setups in the qualification integration file were updated too. The
normal joined driver and recovery examples already create graphs through
`seed_run`; the crash-barrier component itself does not create graph/Agent state.
The two-process crash test now bootstraps the parent-created database before
spawning its consumers, without introducing recovery-time repair.

Verification after these changes:

- Assigned six-file focused run: **103 passed**, with two local socket-bind
  permission failures; permission-enabled rerun of those exact MCP cases:
  **2 passed**. Thus **105 distinct assigned cases pass**.
- Six opt-in qualification product cases, including the canonical all-ten gate,
  real appeal dispatch, mixed-output Codex seam, repair exhaustion, first
  effectful lease, and reconstructed retry budget: **6 passed in 18.65 seconds**.
- Ruff passes for all eight changed fixture/source files; targeted Pyright:
  **0 errors, 0 warnings**. Live databases and paid models remain untouched.

The full-gate rerun then passed **6,437 default cases** (four skipped) and eight
serial projection timing cases, with one timeout among 148 remaining graph
qualification cases. The remaining case,
`test_oversized_semantic_persistence_exhaustion_is_publicly_observable`, used
`app.state.session_factory` after `create_app`/`init_db` without lifespan startup,
so it was outside the earlier direct-factory setup match. Its raw seeded graph
again lacked `default-builder`; an independent reproduction of that exact setup
raised `AgentNotFoundError`, and the unmodified full case timed out at its existing
60-second marker while awaiting driver completion. Explicit Agent bootstrap in
that fresh fixture was the only change. The exact case now **passes in 8.93
seconds** with all assertions and the 60-second marker unchanged. Ruff and diff
whitespace checks pass; the parent owns the final qualification rerun.
