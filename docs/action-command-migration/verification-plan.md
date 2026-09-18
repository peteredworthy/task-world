# Verification plan

Use real SQLite sessions, event stores, filesystem fixtures, injected clocks, and deterministic IDs. Do not mock command handlers, callbacks, or runner capability decisions. Each migrated action family needs both transport-adapter tests and transport-free handler/replay tests.

## Required command-boundary cases

| Case | Setup and expected result |
| --- | --- |
| Exact duplicate | Submit the same `command_id` and normalized payload twice. The second call returns the persisted `AlreadyApplied` result; one semantic event set exists. |
| Conflicting duplicate | Reuse the command ID with a changed target, payload, or fence. Return a deterministic conflict and append no domain event. |
| Stale attempt | Start a later attempt, then deliver a command bound to the old attempt. Reject with no task, decision, or artifact change. |
| Cross-task interaction | Deliver a clarification or recovery resolution whose interaction belongs to another task. Reject and assert both task projections are unchanged. |
| Superseded interaction | Resolve an older clarification/recovery after a newer interaction supersedes it. Reject by interaction ID/revision. |
| Unsupported runner | Resolve a catalog for a runner/context without a binding. It does not advertise the action; direct invocation returns `Unsupported`. |
| Callback delivery race | Deliver callback-first and pause/cancel-first schedules. Both produce one valid, replayable terminal outcome, never a silent acknowledgement. |
| Outbox redelivery | Redeliver resume, artifact, or process-control effect after accepted command. Domain event/receipt remains singular and delivery is idempotent. |
| Replay | Rebuild a fresh projection from the exact persisted event history twice. Compare projections, receipt outcomes, and terminal disposition. |

## Existing anchors

- Clarification cross-task and duplicate handling: `tests/integration/test_clarification_workflow.py:320-407`.
- REST submit retry behavior: `tests/integration/test_idempotency.py:112-135`.
- Graph clarification removal when task mapping is absent: `tests/unit/test_graph_dispatch_on_output.py:2326-2354`.
- Graph stale/duplicate callback behavior: `tests/unit/test_graph_commands.py:4902-4958`.
- Actual FastMCP registration and filtering: `tests/unit/test_graph_mcp_tools.py:1-231`.
- Codex dynamic tools, callback routing, and reliable-plan exposure: `tests/unit/test_codex_server_transport.py:395-426,1159-1258`.
- CLI prompt/MCP name parity: `tests/unit/test_cli_agent.py:590-609`.
- Graph replay and decision-boundary coverage: `tests/unit/test_graph_compiler.py:787`, `tests/unit/test_graph_decisions.py:3086-3263`.
- Graph runner-capability admission: `tests/unit/test_graph_driver_capability.py`.

## Per-slice gates

### Boundary and receipts

Add focused unit tests around the handler with a real in-memory SQLite transaction: exact retry, conflicting retry, transaction rollback, receipt/event atomicity, and safe rejection payloads. The handler must accept a transport-free command built directly in the test.

### Clarification and recovery

Test task, attempt, interaction, and revision fences individually and together. Re-run existing REST/MCP behavior through their adapters and assert the same result union as direct handler invocation. Use a fresh database replay to prove answer/decision artifacts remain scoped to the original attempt.

### Submission, verification, and lifecycle

Deliver existing signal payload compatibility adapters and runner callbacks twice, including after attempt advance and pause/cancel. Assert the new command result, legacy response shape, and event stream. For lifecycle, assert accepted intent is durable before the cancellation effect is dispatched.

### Catalog

For a single context, compare resolved action names, schemas, and dispatch identifiers across Codex dynamic tools, FastMCP registration, CLI config/prompt, and OpenHands setup. Cover alias normalization, duplicate suppression, phase narrowing, runner incompatibility, and graph-tool preflight. Existing OpenHands scope coverage starts at `tests/unit/test_openhands_tool_filtering.py:78-135`.

### Graph adapter

Keep graph's existing stale node/execution/lease/position tests. Add envelope-to-graph adapter tests and replay existing graph histories without projection changes. Compare legacy and graph only at stable read-model boundaries; do not require matching internal events or storage.

## Removal gate

Remove a direct service mutation, hard-coded advertised tool list, or generic status writer only when the action family passes the table above for persisted histories and each still-supported transport. Keep a compatibility adapter instrumented until at least one release has replayed existing histories successfully.
