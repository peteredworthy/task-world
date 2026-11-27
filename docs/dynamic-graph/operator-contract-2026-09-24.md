# Dynamic graph operator read contract

This note describes the local operator API for a graph-backed run. Values in
these endpoints are observations from distinct durable sources; a single read
does not make lifecycle updates atomic across the workflow row, control-signal
queue, and graph event stream.

## Run status and graph status

`GET /api/runs/{run_id}` returns the workflow row, including `status`,
`pause_reason`, `last_error`, and selected `agent_runner_type`.

`GET /api/runs/{run_id}/evidence-digest` is the bounded operator summary. It
includes:

- `status`: the workflow row status.
- `graph_position` and `graph_state`: the current graph event position and the
  graph lifecycle state from the bounded graph health read model.
- Up to 20 `pending_control_signals` and `pending_control_signals_truncated`:
  unprocessed `signal_enqueued` events
  matched to `signal_processed` events in the durable event store. Signal
  payloads are omitted.
- `agent_runner_type` and `runner_capability_status` use the graph driver's
  compatibility check for the selected runner and its concrete configuration.
- `pending_actions` lists the approvals and clarifications shown in Needs Input
  and the run’s History digest. It includes task and step identifiers and each
  clarification’s request ID. `pending_action_count` gives the total across
  pages. Both fields are null when the action read is incomplete. A confirmed
  empty list has a count of zero. Supply the returned `pending_actions_next_offset`
  as `pending_actions_offset` to read another page of up to 100 items.
- `blockers`, scheduler counts, and bounded representative node summaries.
- `effort_accounting`: typed durable run-wide counts for runner executions,
  recoveries, decision rejections, clarification requests, usage coverage,
  priced/unpriced usage, and repeated check failures. It reports observed facts;
  optional `config.graph_execution_budget.max_runner_starts` is a strict
  integer from 1 through 16. When present, dispatch stops before another runner
  can start after the durable baseline-event count reaches the limit, leaves
  the run paused with `graph_execution_budget_exhausted`, and reports the
  remaining start allowance. Runs without this setting keep existing behavior.
  This option does not bound whole-turn duration; no per-execution deadline is
  currently enforced.

For example, pausing an active run returns HTTP 202 after the workflow row has
entered `stopping` and pause intent has been queued. Until the signal consumer
applies that intent, the same digest can truthfully show workflow `stopping`,
graph `active`, and a pending `pause` signal. A queued signal is intent, not
proof that the graph transition has already occurred.

## Position-aware writes

The digest's `graph_position` is a point-in-time token. Graph writes use an
expected position and return HTTP 409 when the graph has advanced. For example,
`POST /api/runs/{run_id}/graph/decisions` requires `expected_graph_position`;
graph patch submission uses `base_graph_position`. Clients should refresh the
digest or the more detailed `GET /api/runs/{run_id}/graph/decisions` view after
a stale-position response.

Other bounded views are `GET /api/runs/{run_id}/graph/health`,
`GET /api/runs/{run_id}/graph/scheduler`, and
`GET /api/runs/{run_id}/graph/runtime-health`. The digest summarizes blockers;
health and scheduler provide more detailed diagnostics. These views do not
recommend an operator action.

## Execution envelope

Graph execution runs in a single server process. A run executes in its own
worktree. Where executions share a worktree for file attribution, those
executions are serialized so observed file changes remain attributable to one
writer. Runner capability shown in the digest is graph-tool registration, not a
claim that the runner's credentials, process, model, or external service are
currently healthy. CLI subprocess is selectable for legacy execution but is
`unsupported` for graph execution: PID and process-group observation cannot
contain a detached writer. A graph run selecting it pauses before graph seeding
with `graph_runner_unsupported`.

## Execution and interaction compatibility

`execution_mode` and `agent_interaction_contract` select separate behaviors.
Run creation resolves execution mode in this order: explicit API/CLI choice,
routine `execution_mode`, then the configured default (`graph`). The API and
CLI now use the same typed precedence helper. Resume preserves the stored
execution mode; selecting a replacement runner does not switch engines.

| Execution mode | Routine interaction contract | Effective behavior |
| --- | --- | --- |
| `legacy` | omitted | Legacy workflow engine; graph interaction contract is unused. |
| `legacy` | `decision-v1` | Legacy workflow engine; the graph-only contract is not activated. |
| `graph` | omitted | Compiled graph with legacy interaction behavior. Omission is the compatibility default. |
| `graph` | `decision-v1` | Compiled graph with explicit decision-v1 interaction behavior. |

The routine schema currently allows the contract field independently of
execution mode, but the legacy engine does not consume it. Use
`decision-v1` only with graph execution. The public
`POST /api/runs/reliable-plan-qualification` endpoint defaults to the legacy
qualification contract. Its optional body selects either
`{"interaction_contract":"legacy"}` or
`{"interaction_contract":"decision-v1"}`. The grant binds the selected
identity in both `facts.qualification.manifest.contract_identity` and
`facts.receipt.contract_identity`; run creation consumes the same single-use
server grant through its existing qualification reference.

Historical `claude_sdk` runner values normalize to `retired` for readback.
Retired runners are not selectable or startable. Resuming a retired run
requires an explicit selectable replacement runner; the existing execution
mode remains in force.

## Graph agent prompt boundary

Configured Agent system prompts are currently not hydrated by the graph
runtime; graph-owned role prompts are authoritative for graph execution.
Graph planner prompts ask the model for semantic decisions and a proposed
patch. The prompt directs reliable-plan planners to use the supplied
`current_graph_position` as `base_graph_position`, submit through
`submit_graph_patch` or a supported macro, and use only the listed patch
operations. For reliable-plan construction, the controller creates the
authorized horizon; the model supplies the plan's semantic content. The
controller validates and applies the patch. Prompt text does not grant the
planner authority to write events or bypass patch validation.

Decision-answer submission has a per-attempt rejection cap of two, from
`MAX_SUBMISSION_REJECTIONS_PER_ATTEMPT`. There is no configured run-wide
rejection allowance; the local cap should not be read as one. The optional
runner-start allowance above does not cap rejection count or elapsed time.

## Routine semantics not compiled into graph execution

The graph compiler rejects unsupported routine fields with a field path. As of
this contract, unsupported semantics include step `condition.when`,
`condition.repeat_for`, `transitions`, `file`, non-standard `type`, `dry_run`,
`step_auto_verify`, planner-step tasks, child routines on non-planner steps,
task `script`, and task `model_overrides`. Use supported task/step contracts or
change the compiler before depending on these fields in a graph run.

The evidence digest returns at most 20 pending-signal details and marks when
more exist. The underlying SQLite query is read-only and limits returned rows.
separate workflow and graph event streams can still advance between the
queries, so clients should treat the digest as a sampled status view and use
position checks for writes.
