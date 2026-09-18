# Architectural decisions

## Share the interaction boundary now; keep persistence models separate

Legacy workflow and graph execution should share command identity, result semantics, actor identity, target identity, capability resolution, and adapter rules. They should not share a rewritten event store or projection layer in the first migration.

The graph kernel already has strict payloads and optimistic concurrency. Legacy workflow has different event schemas and projection assumptions. A shared ingress boundary provides the safety benefit without replacing either execution model.

## Commands require exact identity

Task actions carry run, task, attempt ID, attempt number, and expected task revision. Pending interactions add interaction ID and revision. Graph actions retain node, execution, lease, generation, and expected graph position.

Current clarification response checks request ownership and current pending state, which is a useful baseline, but it should become an explicit command contract rather than service-specific logic. `src/orchestrator/workflow/service.py:4323-4346`.

The receipt is part of the command contract. A command ID identifies a request, while a normalized fingerprint prevents altered content from borrowing a prior successful receipt. Persist receipt and semantic event creation atomically. Process control, artifact rendering, and resume signals are effects derived from the accepted record, not preconditions for accepting the action.

## Status follows semantic events

Public callers should issue semantic commands such as `SubmitTask`, `ResolveRecovery`, or `PauseRun`. Projectors derive status changes from their accepted events. `UpdateRunStatusCommand` and `UpdateTaskStatusCommand` remain temporary internal compatibility mechanisms because they currently accept arbitrary old/new statuses without loading or validating aggregate state. `src/orchestrator/workflow/commands/status_mutations.py:20-67`.

## Decisions and artifacts are task-attempt scoped

Clarification answers and their compressed decisions belong to one task attempt. Store them as immutable task-scoped records or event payloads, then resolve prompt context by task and attempt. Retire mutable `Run.config` mirrors such as `_compressed_decisions_by_task` after compatibility readers migrate. `src/orchestrator/workflow/service.py:4433-4496`.

## A capability catalog owns advertisement

Each action specification owns payload schema, target requirements, actor policy, state policy, idempotency policy, prompt text, and runner-specific delivery bindings. A binding can differ by runner:

- Codex Server uses dynamic-tool schemas and callback binding.
- OpenHands uses native tool definitions and executors.
- CLI uses scoped MCP only when a callback channel exists; otherwise it receives no callback-owned action.
- Graph MCP binds execution and lease identity per dispatch.

The catalog resolves an action only when a handler, an authorized target, a current valid state, a delivery binding, and runner support all exist. This replaces static phase sets, global allowlists, hand-written dynamic schemas, and prompt-only claims.

The catalog does not flatten runner differences. A binding expresses whether a runner has a dynamic callback, a native tool, a scoped MCP method, an operator-only fallback, or a graph execution bridge. CLI fallback can remain available to an operator while `resolve_recovery` is absent from a CLI agent's advertised callbacks.

## A skipped operation is not a successful operation

`AlreadyApplied` is valid success because it returns the original durable receipt. A tool response that says an action was skipped due to a paused run must be a rejection or an explicit pending result, not `{success: true}`. Current MCP submit and grade use success-shaped skipped acknowledgements. `src/orchestrator/api/mcp/tools.py:278-337`.

## Converge at ingress now; converge persistence later

Adopt the shared envelope, result semantics, receipt rules, and catalog at every ingress. Keep legacy workflow and graph event stores/projections distinct for now. Graph already has strict commands, position checks, lease fences, and controller-owned append/outbox handling (`src/orchestrator/graph/commands/__init__.py:177-245` and `src/orchestrator/graph_runtime/controller.py:133-286`). Replacing that kernel would increase the migration surface without closing an immediate interaction-safety gap.

Treat cross-engine comparison as observational. Compare accepted/rejected outcomes and stable read models for deterministic scenarios. Retire legacy compatibility only after replayed-history parity for the relevant action family.
