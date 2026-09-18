# Work log

## 2026-09-17 — initial design review completed

Conducted a read-only trace of clarification, submission, verification, recovery, lifecycle, MCP, runner callbacks, dynamic tools, CLI fallbacks, and graph equivalents. No source code, tests, database state, or Git state changed during the investigation.

### Evidence collected

- Clarification request and response use event-backed conditional claims, with response ownership and stale-pending checks in the service layer.
- Clarification response writes compressed decisions into run-global config despite a task-keyed structure.
- REST submission and verification use check/queue/apply; MCP and runner callbacks call direct service mutation paths.
- Recovery has REST, MCP, and runner callback branches for the same outcome choices.
- Lifecycle has REST, service, signal-consumer, graph-driver, and CLI paths; CLI start directly applies state.
- The graph runtime has strict command models, optimistic position checks, lease/execution identity, and duplicate/stale callback outcomes.
- Runner tool exposure is duplicated across MCP schemas and registration, MCP phase scopes, Codex dynamic tools and allowlists, OpenHands classes, CLI prompts, and graph routing.

### Existing test evidence worth preserving

- Cross-task clarification response rejection: `tests/integration/test_clarification_workflow.py:320-359`.
- Duplicate clarification response rejection: `tests/integration/test_clarification_workflow.py:384-407`.
- REST submit idempotency: `tests/integration/test_idempotency.py:112-135`.
- Graph clarification removed when no runtime task mapping exists: `tests/unit/test_graph_dispatch_on_output.py:2326-2354`.
- Unsupported graph runner fails before graph seeding: `tests/integration/test_graph_run_driver.py:1123-1157`.
- Graph stale and duplicate callback event behavior: `tests/unit/test_graph_commands.py:4902-4958`.

## 2026-09-18 — independent plan verification completed

Three fresh, read-only review contexts examined separate migration slices. They inspected code only; no source, tests, database state, or Git state changed. Each reviewer was asked to delegate a narrow check to a child. The collaboration interface was not exposed inside those child contexts, so no sub-sub-agent was created. The findings below came from the slice leads and are recorded with their evidence rather than presented as delegated verification.

### Command and receipt slice

- Graph supplies the closest current command precedent: strict payloads, typed context, callback identity, and deterministic rejection events in `src/orchestrator/graph/command_models.py:52-78,166-179` and `src/orchestrator/graph/commands/__init__.py:177-245`.
- Lifecycle graph commands are thinner than callback commands and rely on current state, so run revision fencing remains a migration requirement.
- REST task signals carry only `task_id` at `src/orchestrator/api/routers/tasks.py:341-349` and `src/orchestrator/workflow/signals/runtime.py:308-340`.
- Receipt plus semantic events must commit atomically. The handler validates ownership, authorization, state, fences, and capability before queuing effects.

### Capability catalog slice

- Tool names, schemas, scopes, prompts, and dispatch are independently maintained in planner tools, MCP tools/server, MCP scope, Codex, CLI, and OpenHands. The evidence table and binding contract are in [action-catalog.md](action-catalog.md).
- Existing fail-closed constraints are valuable and must survive conversion: graph node narrowing, reliable-plan preflight, unknown callback rejection, MCP name rejection, and OpenHands Docker graph-MCP rejection.
- Preserve v1/v2 callback parsing, legacy graph constructor names, CLI callback modes, and non-orchestrator MCP handling as aliases/shims during rollout.

### Migration and replay slice

- `COMMAND_SPECS` plus pure `apply_command` already centralize graph command validation and event generation; graph runtime dry-runs command consequences before acceptance. See `src/orchestrator/graph/commands/__init__.py:88-245` and `src/orchestrator/graph_runtime/dispatch.py:3991-4011`.
- Legacy and graph startup recovery deliberately split in `src/orchestrator/api/app.py:158-191`; they should share ingress semantics now and converge persistence only after action-family replay parity.
- Generic legacy status writers remain in `src/orchestrator/workflow/engine/engine.py:116-235` and `src/orchestrator/workflow/engine/transitions.py:1284-1320`. Restrict them to legacy compatibility as semantic lifecycle commands take ownership.
- The deterministic, real-object test matrix and removal gate are in [verification-plan.md](verification-plan.md).

## Next work

1. Confirm the receipt-table/event-store transaction shape against the legacy persistence conventions without changing public events.
2. Select clarification as the first migrated action family and define its Pydantic payload/target/result models.
3. Add real-object direct-handler tests for attempt-, task-, and interaction-fenced clarification before changing adapters.
4. Build the catalog resolver with one renderer at a time; begin with the runner surface used by clarification.
5. Record each implementation slice, changed files, focused tests, replay result, and retained compatibility shim here.
