# Execution state authority: Slice 01 contract

Status: contract frozen for implementation slices; source behavior has been
characterized but not changed. This note is normative for the plan's later
slices. It preserves the current run/node/lease/attempt owners and the managed
submission protocol in `docs/ARCHITECTURE.md`.

## Permission matrix

Agent authority requires a running graph run, the exact active lease, matching
execution ID and lease generation, and a state that permits the operation.
Pre-baseline dispatch remains authorized by its existing lease. A callback's
captured identity is trusted context; model arguments never select it. On a
stale identity, reject without changing outputs or topology. Exact duplicate
receipt lookup is read-only and may return the canonical prior acknowledgement.

| Operation | Baseline captured / open attempt | Submission staged | Completion witnessed | Recovery requested / restoring | Stale lease or non-running run |
|---|---|---|---|---|---|
| Submit / retry | Accept a first valid payload. An exact retry returns its receipt; different content conflicts. Typed invalid answers may consume their durable allowance once per delivery. | Exact retry is read-only; other content conflicts. | Read-only receipt lookup only. | Reject agent submission. | Reject writes; allow only exact historical receipt lookup. |
| Graph patch | Admit only from the current authorized proposer and exact active execution. | Reject all new patches. | Reject all new patches. | Reject all agent patches. | Reject. |
| Grade / clarification | Admit only for the current execution and applicable node contract. Clarification creates existing pending intent; it does not mutate graph authority. | Reject authored state changes; preserve readback. | Reject authored state changes. | Reject stale agent callbacks; human answer follows its pending-action contract. | Reject. |
| Health observation | Record evidence against exact runner/execution identity; does not renew semantic budgets. | Read/observe only; cannot extend close or recovery deadline. | Read/observe only. | May inform physical recovery; cannot authorize finalization. | Ignore or retain as historical diagnostic; cannot change authority. |
| Stop observation | Record exact request/delivery/turn/process evidence. No success from a timeout, generic cancellation or dead PID alone. | Same; bound to staged attempt and stop request. | Idempotent observation only. | May advance recovery only with proof appropriate to the transition. | Ignore for current authority. |
| Recovery | Controller/supervisor only, using exact attempt and existing recovery policy. | Controller/supervisor only; preserve staged evidence. | Controller only; witnessed completion is still not finalization. | Continue existing restore/quiescence/retry path. | No new attempt authority until old writer is quiescent and recovery completes. |
| Finalization | Forbidden. | Forbidden until a trusted completion witness exists. | Controller transaction may finalize once after revalidation. | Forbidden absent the witnessed path. | Forbidden. |
| Human repair | Separate explicit actor path and existing permission rules. | Human repair does not rewrite staged payload. | Existing explicit repair policy only. | Existing repair/reopen permissions; cannot claim writer quiescence. | Existing operator authorization only; never inherits the stale agent lease. |

Run pause/cancel intent continues to belong to signal/pending-action records.
Those records can withdraw dispatch permission immediately; the workflow status
mirror reports an applied terminal state only after graph transition and
quiescence conditions are met. Node scheduling/completion remains in graph
commands and projection. A lease is current ownership/liveness evidence, not
permission to extend a staged deadline.

## Transitions and effects

The existing six execution-attempt states remain: `baseline_captured`,
`submission_staged`, `completion_witnessed`, `finalized`, `recovery_requested`,
and `recovered`. Do not add a session aggregate or shadow state booleans.

| Canonical fact / transition | Required consequence | Failure or replay behavior |
|---|---|---|
| Baseline captured | Bind node, run, execution, lease generation, baseline snapshot and boundary. Start the finite pre-submit execution budget. | A different generation cannot inherit this authority. Historical replay keeps the recorded identity. |
| Valid submission staged | Freeze payload identity and authored effects; revoke agent mutation. In the same controller transaction record one completion/stop effect intent and its deadline anchor. Ack only `durably_staged`. | Duplicate intent delivery uses the same execution-scoped idempotency key. Exact payload retry returns the receipt; changed payload conflicts. |
| Stop requested / delivered | Runtime delivers the committed stop intent to the exact turn/process; persist delivery observation separately from request. Do not wait behind a lock held by that writer. | Delivery failure remains outstanding and is retried through the outbox. Delivery is not completion. |
| Turn completion observed | Persist trusted terminal observation correlated to the exact request and execution. | Unrelated completion, timeout, cancellation or process death cannot synthesize this fact. |
| Process quiescent | Prove the previous writer cannot continue before workspace capture, restore or handoff. | If unproved, retain blocked/stopping ownership; deadlines do not release the worktree. |
| Completion witnessed | Capture/revalidate final worktree boundary and emit the existing witness after trusted completion/quiescence. | Boundary mismatch or missing evidence goes to recovery; never finalizes. |
| Finalized | Atomically publish accepted output/graph effects, complete node, bind downstream inputs and release the lease. | Duplicate finalization is idempotent; changed identity conflicts. |
| Recovery requested / completed | Persist controller intent first; restore only under exclusive workspace ownership; retain staged refs and evidence. | Retry budget and disposition come from existing canonical attempt/recovery events, not process-local flags. |

Snapshot publication remains an independent required consequence. The stop
intent is an additional typed effect in that transaction or a safely extended
existing effect mapping; it is not an untracked background task.

## Deadline and timeout policy

> **12 December 2026 update.** The [current execution policy](../ARCHITECTURE.md#graph-execution-deadlines-and-liveness)
> supersedes the two-hour default below. New pre-submit deadlines require an
> explicit limit. [Verification evidence](execution-state-authority-gap-ledger.md#explicit-execution-deadlines)

- The durable orderly-close deadline is **180 seconds from the canonical
  `submission_staged` event timestamp**, for every supported graph adapter.
  The controller commits that timestamp and exact close request identity with
  staging. Codex and Claude CLI keep their current bounded stop handling; the
  adapter-local 180-second timer becomes an enforcement detail of the same
  canonical deadline, not a fresh budget after restart or redelivery.
- Preserve the existing **300-second staged-submission watchdog**, measured
  from the same staged-event timestamp. It is a later supervisor recovery
  backstop, not an extension of orderly close. If no trusted witness exists at
  that deadline, reconcile through existing quiescence/recovery behavior.
- For historical `submission_staged` events recorded before close-request
  fields existed, replay derives this 300-second watchdog anchor from the
  recorded event timestamp. It does not invent a prior 180-second close request
  or deadline: the old stream contains no such intent, and replay must not imply
  stop delivery, turn completion, quiescence, or a completion witness.
- Add a validated, configurable **7,200-second pre-submit execution budget**,
  anchored to the durable baseline/dispatch start for one execution. This
  matches the existing 120-minute Codex session limit as a conservative shared
  graph default. Output, heartbeats and lease renewal do not reset it. A retry
  is a new execution and uses the existing retry policy; a human waiting state
  is not runner execution time.
- Keep existing per-operation limits: runner metadata-start deadline is 30
  seconds; submission checks use their declared timeout (default 300 seconds,
  existing upper validation bound 3,600); explicitly configured command
  timeouts remain authoritative. The direct `config.models.NudgerConfig`
  output-timeout default is 60 seconds, while the effective global
  `config.global_config.NudgerConfig` defaults to a 660-second nudge threshold
  and a 1,320-second kill window. Output silence is a liveness hint, never the
  canonical execution budget. Do not cap a legitimate long tool call using
  output silence.
- The managed lease TTL (3,600 seconds) is renewable ownership/liveness, not an
  execution or staged-completion budget. Runner stop escalation and child
  cleanup limits are physical safety bounds; expiry never proves successful
  completion or permits recovery to race an owned writer.

## Field inventory and session-flag classification

Canonical durable facts belong to existing `ExecutionAttemptValue`, graph
events/projection, pending-action/signal records, and the outbox. Add only facts
missing from those owners: staged close request identity and immutable deadline;
trusted stop/turn/quiescence observations; and a finite pre-submit budget anchor
and outcome. Keep the attempt's six-state vocabulary. A projection/schema change
must follow checkpoint schema/version policy, while event replay stays
authoritative.

| `_AgentExecutionSession` field | Classification | Contract |
|---|---|---|
| `context`, `runner`, `execution_task`, `managed` | Ephemeral mechanism / derive | Per-dispatch references. `managed` is derived from canonical attempt presence and runtime mode, not persisted as authority. |
| Callback handlers (`submit_handler`, patch handler, rejection check, output/clarification callbacks) | Ephemeral mechanism | Injected capabilities scoped to this exact execution. They do not authorize after current canonical admission rejects. |
| `grades` | Ephemeral draft | Keep session-local until validated and frozen in staged payload; persisted only if an existing resume contract requires it. |
| `graph_patch_submitted`, `graph_patch_accepted`, `graph_successor_accepted`, `graph_finalization_accepted` | Derive from projection | Attempted/accepted patch events and current topology are canonical. Remove local decisions once consumers use public graph queries. |
| `submitted_callback`, `terminal_typed_submission_accepted`, `submission_acknowledgement` | Derive from projection/contract | Derive staged/finalized state and acknowledgement from the attempt plus frozen interaction contract. Stage itself must create the close obligation. |
| First/latest rejection category/detail, rejection-category set, `decision_answer_budget_exhausted`, `planner_rejection_limit_exhausted` | Currently session-local observations or decision-budget cache; derive only where matching canonical rejection/proposal events exist | Slice 04 must persist non-decision planner prerequisite rejections as a canonical fact with trusted delivery identity and allowance accounting. Do not describe these session flags as durable evidence or add a second counter. |
| `clarification_requested` | Ephemeral mechanism | Local event interrupts/coordinates the adapter. Pending clarification and its binding stay in existing workflow records. |
| `graph_mcp_token`, registry reference | Ephemeral mechanism | Mount ownership and callback routing only; unregister on close. |
| `submission_request_index` | Ephemeral mechanism, with canonical delivery identity required | Transport sequence is local. Durable decision rejection records bind trusted delivery identity so redelivery cannot consume twice; reconnect cannot invent an old ID. |
| `_closed` | Ephemeral mechanism | Closes adapter callbacks/unmounts MCP. It cannot revoke or grant canonical authority by itself. |

## Slice 01 reproduction ledger

| Claim | Current evidence | Slice 01 disposition |
|---|---|---|
| Plain submit closes a general managed runner | `ExecutionSubmissionCoordinator` requests terminal completion only for typed decision/advisory submissions; `GeneralSubmissionOrchestrator.submit` only stages. Regression: `tests/unit/test_general_submission_coordinator.py::test_plain_general_submit_requests_terminal_close_after_staging` uses a submission stub that returns a staged acknowledgement. | Reproduced; regression reaches the coordinator's post-submit branch and observes zero close calls. Expected red pending Slice 05. |
| Different non-decision resubmit conflicts | Coordinator returns cached/session acknowledgement before decoding/comparing the second payload. Regression: `tests/unit/test_general_submission_coordinator.py::test_conflicting_general_resubmit_is_rejected_instead_of_cached_ack`. | Reproduced; regression reaches early cached acknowledgement for a different payload. Expected red pending Slice 04. |
| Premature planner submit has structured durable accounting | Planner-patch prerequisites execute before the coordinator's rejection-accounting `try` block. Regression: `tests/unit/test_general_submission_coordinator.py::test_premature_planner_submit_uses_structured_rejection_path` uses an injected stub for general submission and reaches that coordinator prerequisite branch; it does not perform graph submission/staging. | Reproduced at the coordinator: raw `ValueError` escapes and the test observes no structured session rejection. No durable rejection event was demonstrated. Slice 04 must add the missing canonical rejection fact and trusted delivery accounting; the session fields alone are not durable evidence. Expected red pending Slice 04. |
| Staged/stale graph patch is fenced | Regressions: session callback after staged acknowledgement in `test_general_submission_coordinator.py`; controller command after staged attempt in `test_graph_runner_boundary_commands.py::test_staged_planner_execution_cannot_submit_a_graph_patch`. Existing Codex dynamic-tool refusal is adapter-only. | Both regressions reach the mutation ingress; session invokes the handler and controller accepts the patch while the attempt is staged. Expected red pending Slices 02/03. Old-generation callback fencing remains a Slice 03 integration case. |
| Nested runner cancellation leaves no writer after restoration | `tests/unit/test_graph_process_ownership.py::test_quiesce_joins_nested_runner_waiter_and_owned_child` runs a real child process that writes repeatedly, cancels through the production process owner, then checks its output stays unchanged after quiescence. | Verified: exact owner joins the nested waiter and owned child; no later writes observed. This proves the exercised owner path, not every production cancellation race; Slice 06 must also cover submission/rejection and recovery interleavings. |

Focused characterization run (five intentional failures, one protection pass):

```sh
UV_CACHE_DIR=/private/tmp/execution-state-authority-uv-cache uv run pytest -n 0 \
  tests/unit/test_general_submission_coordinator.py::test_plain_general_submit_requests_terminal_close_after_staging \
  tests/unit/test_general_submission_coordinator.py::test_conflicting_general_resubmit_is_rejected_instead_of_cached_ack \
  tests/unit/test_general_submission_coordinator.py::test_premature_planner_submit_uses_structured_rejection_path \
  tests/unit/test_general_submission_coordinator.py::test_post_stage_session_cannot_invoke_graph_patch_callback \
  tests/unit/test_graph_runner_boundary_commands.py::test_staged_planner_execution_cannot_submit_a_graph_patch \
  tests/unit/test_graph_process_ownership.py::test_quiesce_joins_nested_runner_waiter_and_owned_child -q
```

Existing component-protection run (plus closed stale callback):

```sh
UV_CACHE_DIR=/private/tmp/execution-state-authority-uv-cache uv run pytest -n 0 \
  tests/unit/test_graph_runner_boundary_commands.py::test_completion_witness_is_required_idempotent_and_replayable \
  tests/unit/test_graph_runner_boundary_commands.py::test_post_submit_mutation_is_witnessed_then_restored_not_finalized \
  tests/unit/test_codex_server_transport.py::test_decision_refuses_dynamic_tool_after_staging_and_still_completes \
  tests/unit/test_general_submission_coordinator.py::test_closed_stale_session_cannot_invoke_graph_patch_callback \
  tests/unit/test_graph_process_ownership.py::test_quiesce_joins_nested_runner_waiter_and_owned_child -q
```

## Sources reviewed

`AGENTS.md`; managed graph submission in `docs/ARCHITECTURE.md`;
`docs/intent/31-decision-runtime/architecture.md` and `contracts.md`;
`graph_runtime/general_submission.py`, `decision_submission.py`,
`dispatch.py`, `process_ownership.py`, `runner_recovery.py`,
`workflow/signals/consumer.py`, `workflow/graph_driver.py`, Codex and Claude CLI
stop adapters; the plan's named boundary, submission, transport, liveness and
recovery tests. Existing boundary tests verify witness-before-finalize,
post-submit boundary mismatch recovery, decision transport tool refusal after
staging, and run-owner cancellation before rearming. These establish component
protections, not the joined production contract.
