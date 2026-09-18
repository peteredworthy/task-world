# Stateful action command migration plan

## Objective

Make one typed interaction command the application-level representation of a stateful orchestration action, regardless of whether it arrives through REST, MCP, a Codex dynamic tool, an OpenHands tool, a CLI fallback, a signal, or internal recovery.

The boundary must reject stale, cross-task, duplicate, unauthorized, and unsupported actions centrally. It must also prevent a runner from advertising an action it cannot complete in the current execution.

## Current-state map

### Clarification request and response

REST creates a clarification through `api/routers/clarifications.py`, then calls `WorkflowService.request_clarification`. The service creates a request using the task's current attempt, transitions the task in memory, and invokes `RecordClarificationRequestCommand`. That handler conditionally claims a `building` task in SQL and appends `ClarificationRequested`. The task projector sets the task's pending markers and inserts the clarification request row.

The response path validates request ownership, the task's pending request ID, pending task status, and answer shape before using a second conditional SQL claim and appending `ClarificationResponded`. The router then separately queues a resume signal. Relevant code:

- `src/orchestrator/api/routers/clarifications.py:84-150,281-345`
- `src/orchestrator/workflow/service.py:4240-4298,4300-4618`
- `src/orchestrator/workflow/commands/clarifications.py:29-149`
- `src/orchestrator/db/projections/task_state.py:314-393`

### Submission and verification

The REST submit endpoint runs `check_submission`, then queues `ACTIVITY_COMPLETED` with only `task_id`; the signal handler later calls `apply_submission`. The REST verification endpoint follows the same check/queue/apply pattern with `ACTIVITY_VERIFIED`.

MCP and runner callbacks use different paths. MCP calls `submit_for_verification` directly. Builder and verifier post-exit callbacks directly call `submit_for_verification` and `complete_verification`; the verifier callback can also assign an A grade to any ungraded requirement before completing. These paths do not carry an attempt fence or a command receipt.

- `src/orchestrator/api/routers/tasks.py:309-405`
- `src/orchestrator/workflow/service.py:3191-3464`
- `src/orchestrator/workflow/signals/runtime.py:308-375`
- `src/orchestrator/api/mcp/tools.py:278-308`
- `src/orchestrator/runners/execution/phase_handler.py:188-234,344-394`

### Legacy recovery completion

REST, MCP, and runner callbacks each branch independently on `retry`, `skip`, or `abandon`, then call one of three workflow-service methods. Those methods require the task to be in `RECOVERING`, but do not require an exact recovery interaction ID or expected attempt identity.

- `src/orchestrator/api/routers/tasks.py:408-442`
- `src/orchestrator/api/mcp/tools.py:356-379`
- `src/orchestrator/runners/execution/phase_handler.py:479-499`
- `src/orchestrator/workflow/service.py:4957-5201`

### Lifecycle

REST pause and cancel terminate the runner before a lifecycle command is durably accepted. `WorkflowService` writes `STOPPING` immediately for active pause/cancel, queues a generic lifecycle signal, and the signal consumer performs the eventual row transition. The CLI delegates pause, resume, and cancel to REST, but its `start` command directly invokes `apply_start_run`.

- `src/orchestrator/api/routers/runs.py:944-1027`
- `src/orchestrator/workflow/service.py:574-596,899-923,1126-1162`
- `src/orchestrator/workflow/signals/consumer.py:1114-1169`
- `src/orchestrator/cli/runs.py:252-277,365-532`

### Graph equivalents

The graph runtime already has more of the necessary structure. `SubmitCallbackCommand` carries node, execution, lease generation, observed graph position, and idempotency key. `GraphController` validates expected graph position, applies a typed command, and commits events plus outbox rows. Graph recovery uses identity-rich request and completion commands.

Graph clarification remains a bridge: it maps a graph node to a legacy runtime task, invokes legacy clarification, and then requests graph runner recovery through a separate path.

- `src/orchestrator/graph/command_models.py:166-184,544-685`
- `src/orchestrator/graph_runtime/controller.py:133-286`
- `src/orchestrator/graph_runtime/dispatch.py:3346-3407,5890-5964`

## Target boundary

Introduce a discriminated `InteractionCommand` envelope:

```python
InteractionCommand(
    command_id: str,
    kind: ActionKind,
    target: TaskTarget | PendingInteractionTarget | RunnerExecutionTarget | RunTarget,
    actor: ActorIdentity,
    correlation: CorrelationIdentity,
    expected: ExpectedIdentity,
    payload: StrictActionPayload,
)
```

Mutating task commands require a task ID, attempt ID and number, plus a durable task revision. Commands that resolve an outstanding interaction also require the pending interaction ID and revision. Graph commands retain graph position, node, execution, and lease fields through `RunnerExecutionTarget`.

The handler returns one of these explicit results:

- `Accepted`: semantic event IDs, receipt ID, resulting revisions, and queued effects.
- `AlreadyApplied`: the original receipt and result for an identical command ID.
- `Rejected`: machine-readable reason, retryability, and current identity when safe to reveal.
- `Unsupported`: action cannot run for this runner and execution context.
- `AcceptedPending`: durable work is queued, but the requested semantic result has not completed.

The command handler owns authorization, freshness, idempotency, payload validation, event creation, and receipt persistence. Adapters authenticate, decode, bind identity from their local execution context, invoke the handler, and render the result.

### Receipt and acceptance contract

Persist a receipt in the same transaction as the semantic events. The receipt is keyed by `command_id` and stores a normalized request fingerprint, command kind, target identity, actor identity, correlation identity, accepted event IDs, result payload, and resulting aggregate revision. The unique key makes one exact retry return `AlreadyApplied`; the same command ID with a different fingerprint returns a deterministic conflict. Do not use a transport request ID as the fingerprint.

Before persisting any effect, the handler validates the action specification, actor policy, target ownership, aggregate state, target fences, and runner delivery capability. A rejected command records a semantic rejection or receipt outcome without task, run, or interaction mutation. Accepted commands publish process control, resume, artifact rendering, and signal delivery through an outbox keyed to the accepted event or receipt.

Task commands fence `(run_id, task_id, attempt_id, attempt_number, task_revision)`. Interaction-resolution commands add `(pending_interaction_id, interaction_revision)`. Graph callbacks retain `(node_id, execution_id, lease_generation, observed_graph_position, idempotency_key)`. These identities must originate at ingress. A callback adapter may bind them from its signed execution context; it must not infer them from the task that happens to be current.

## Representative commands

1. `RequestClarification(TaskTarget, expected_attempt, questions, pause_policy)`
2. `AnswerClarification(PendingInteractionTarget, answers, artifact_policy)`
3. `SubmitTask(TaskTarget, expected_attempt, evidence)`
4. `CompleteVerification(TaskTarget, expected_attempt, grade_set_revision)`
5. `ResolveRecovery(PendingInteractionTarget, disposition, notes)`

`PauseRun`, `ResumeRun`, and `CancelRun` use `RunTarget` with a run revision. Their accepted semantic events drive status projections. Generic status changes are not exposed as application actions.

## Migration slices

### Slice 1: boundary and receipts

Add the envelope, result union, receipt persistence, action registry, and a handler facade. Preserve REST schemas, existing events, and route names. Reuse graph strict-payload conventions in `src/orchestrator/graph/command_models.py:52-78`; do not expose graph command registries or projection mutators beyond `orchestrator.graph`.

Exit criteria: identical retry returns the stored outcome; conflicting reuse of a command ID rejects; receipt and semantic event append are atomic; a rejected command has no partial projection mutation.

### Slice 2: clarification

Route request and response through the facade. Require attempt and interaction fences. Emit existing clarification events for replay compatibility. Move artifact rendering behind an outbox effect keyed by the accepted response event.

Adapt `api/routers/clarifications.py`, `workflow/service.py`, and `workflow/commands/clarifications.py` without changing public request bodies. Replace the mutable run-config decision mirror only after a task-attempt event/read-model query exists. Preserve the conditional claims in `workflow/commands/clarifications.py:29-149` as the database enforcement layer beneath the handler contract.

Exit criteria: an answer for a prior attempt, a different task, or a superseded interaction rejects; response retry returns its original receipt; render/resume delivery can redeliver without duplicating the answer.

### Slice 3: submission and verification

Replace REST check/queue/apply and direct callback mutations with `SubmitTask` and `CompleteVerification`. Existing signals become delivery compatibility adapters rather than independent state transitions.

Start with `api/routers/tasks.py:309-405`, `workflow/signals/runtime.py:308-375`, `api/mcp/tools.py:278-337`, and `runners/execution/phase_handler.py:188-394`. Extend signal payloads beyond `task_id` before they can cause mutation. Preserve `check_submission` as a read-only precondition/evidence check invoked by the handler.

Exit criteria: REST, MCP, and callback ingress produce the same accepted/rejected result for the same command; stale builder/verifier callbacks cannot apply to a new attempt; a paused task cannot receive a success-shaped “skipped” result.

### Slice 4: recovery

Replace the three ingress-level outcome branches with `ResolveRecovery`. Generate and persist a recovery interaction identity when recovery begins.

Adapt the outcome branches in `api/routers/tasks.py:408-442`, `api/mcp/tools.py:356-379`, and `runners/execution/phase_handler.py:479-499`. Do not infer “the current recovery” from `TaskStatus.RECOVERING`; resolution requires the recovery interaction ID and revision.

Exit criteria: late completion after a new recovery, cancellation, or attempt increment rejects without changing state; `retry`, `skip`, and `abandon` share one validation and event-creation path.

### Slice 5: action catalog

Generate REST decoding metadata, scoped MCP exposure, Codex dynamic tools, OpenHands native tools, CLI guidance, and graph MCP bindings from the same action catalog.

Implement the contract in [action-catalog.md](action-catalog.md) as a narrow registry and renderer layer. Replace duplicated phase/name lists in `runners/planner_tools.py`, `api/mcp/tools.py`, `api/mcp/server.py`, `runners/mcp_scope.py`, `runners/agents/codex/common.py`, `runners/agents/claude_cli/agent.py`, and `runners/agents/openhands/agent.py` incrementally. Preserve aliases and protocol fallbacks until all active runner versions have crossed the boundary.

Exit criteria: one resolved catalog instance yields the advertised names, strict schemas, and dispatch bindings for the selected runner/context; an unresolved action is neither advertised nor executable; direct invocation still returns `Unsupported` deterministically.

### Slice 6: lifecycle

Route pause, resume, cancel, and start through run commands. Retain the signal queue and outbox for delivery, process control, and retries.

Make durable acceptance precede executor cancellation in `api/routers/runs.py:944-987`. Keep the signal consumer as the only legacy lifecycle writer while migrating. Restrict `WorkflowEngine.start_run`, `pause_run`, `resume_run`, `cancel_run`, `stop_run`, and `check_run_completion` in `workflow/engine/engine.py:116-235` to legacy compatibility, then remove callers per action family.

Exit criteria: API and CLI start/pause/resume/cancel use the same semantic command; cancellation delivery is fenced and replayable; status projection follows accepted lifecycle events.

### Slice 7: graph adapter

Adopt the shared interaction envelope and catalog at graph ingress while retaining graph-specific commands, graph events, and graph projections.

Keep `graph.commands.apply_command` as the graph mutation gateway. Graph already rejects unknown commands and strict-payload failures through deterministic events (`graph/commands/__init__.py:177-245`) and validates callback identities (`graph/command_models.py:166-179`). Adapt the shared envelope at graph ingress rather than replacing graph events, positions, leases, or controller/outbox ownership.

Exit criteria: catalog resolution governs graph tool exposure; graph callback fences survive unchanged; replay of existing graph histories produces identical projections.

## Completion criteria

- A late or cross-task callback cannot mutate a current task.
- Identical retries return the original receipt; changed retries conflict.
- Unsupported actions are absent from runner-facing tools and centrally reject direct attempts.
- Prompts, scoped MCP, dynamic tools, and callbacks resolve from one catalog.
- Replay reconstructs task attempts, pending interactions, decisions, artifacts, and graph state from semantic events.
- Direct status mutation is unavailable to transport adapters and runner callbacks.
- A fresh database replay produces the same projection, receipt outcomes, and terminal disposition for the same accepted history.
