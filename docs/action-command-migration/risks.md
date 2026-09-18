# Risks and compatibility constraints

## High-risk current behaviors

### Late task signals are under-specified

`ACTIVITY_COMPLETED` and `ACTIVITY_VERIFIED` carry only `task_id`. A handler processes them against current task state rather than the builder or verifier attempt that originated them. Add command ID, expected revision, attempt ID, and attempt number before treating delayed delivery as safe.

Relevant code: `src/orchestrator/api/routers/tasks.py:341-349` and `src/orchestrator/workflow/signals/runtime.py:320-340`.

### Recovery completion can target a later recovery

Legacy completion requires a task currently in `RECOVERING`, but does not identify the recovery interaction being resolved. A delayed recovery callback can act on a new recovery period for the same task. Add a durable recovery interaction ID and revision.

Relevant code: `src/orchestrator/workflow/service.py:4957-4977`.

### Advertised clarification pause differs from actual pause behavior

The MCP clarification handler returns `run_paused: true` and tells the runner to stop, but it calls `request_clarification` without `pause_run=True`. The graph clarification bridge explicitly passes `pause_run=True`, demonstrating the inconsistency.

Relevant code: `src/orchestrator/api/mcp/tools.py:407-438` and `src/orchestrator/graph_runtime/dispatch.py:3374-3386`.

### Runner support differs by transport

CLI subprocess explicitly rejects callback-owned recovery execution, while its prompt construction can describe an API fallback. The catalog must represent that as an operator action, or omit it, rather than presenting it as a runner callback capability.

Relevant code: `src/orchestrator/runners/agents/claude_cli/agent.py:360-382,900-918`.

### Process control can precede durable acceptance

REST pause/cancel cancels the executor before the lifecycle command settles. Make accepted lifecycle intent durable first, then deliver process-control effects through a fenced outbox operation where possible.

Relevant code: `src/orchestrator/api/routers/runs.py:944-987`.

## Migration safeguards

- Preserve route names, request schemas, and legacy event payloads during adapter migration.
- Add a durable command-receipt store before enabling retry semantics.
- Convert one action family at a time; start with clarification.
- Keep graph's graph-position and lease fences intact.
- Use real SQLite, real event stores, injected clocks and IDs, and deterministic replay tests.
- Do not remove direct paths until the relevant transport parity suite proves equivalent accepted, rejected, duplicate, stale, and unsupported results.

## Receipt/event atomicity is a correctness boundary

A receipt committed before its semantic event can turn a retry into a false `AlreadyApplied`; an event committed without its receipt can duplicate an action after transport retry. Commit them together in the handler's transaction and use an outbox for downstream delivery. Test database rollback after receipt insertion and after event preparation.

## Catalog conversion can remove legitimate runner behavior

Codex, OpenHands, CLI, and graph have different delivery mechanisms. Replacing their current lists with a single static set would hide those differences and recreate advertisement bugs. Convert one renderer at a time, retain aliases, and use catalog parity tests before removing a source list. The catalog must fail closed when it cannot produce a binding.

## Do not collapse engines during action migration

Graph runs and legacy runs still have separate recovery startup paths (`src/orchestrator/api/app.py:158-191`) and different event/projection contracts. Share ingress semantics first. A shared persistence rewrite would make compatibility failures harder to isolate and would not improve stale-callback fencing beyond the graph guarantees already present.
