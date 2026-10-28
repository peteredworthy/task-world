# Shared contract cleanup builder evidence

Scope: G1, G3, G4, G5 and G6 in `requirements-ledger.md`. All edits and commands used the graph-only worktree and the required `uv run` environment. Baseline was supplied by the orchestrator (6,495 Python, 195 graph, 525 UI); the first collection after persistence removal found 17 expected import errors for retired events/tables. Collection logs: `/private/tmp/graph-contract-collection.log`, `/private/tmp/graph-contract-collection-2.log`.

## Removal boundary

- Removed `WorkflowService.request_worktree_reset` and `complete_worktree_reset`; reset request/complete/fail commands and handlers from `workflow/worktree_commands.py`, and their public exports. An exact source search found no production caller outside these definitions/exports and the obsolete event/projector registrations. The surface owner had already removed reset strategies; the persistence owner removed reset event schemas/registry/projection. Shared creation, creation-failure, worktree-path, commit receipts and process ownership remain because current graph preparation/finalization use them.
- Removed `scripts/cleanup_legacy_run_data.py`, which selectively transformed old execution databases. Replaced its obsolete cleanup tests with `test_graph_schema_contract.py`, retaining fresh-schema absence assertions for old step/task/attempt/cost/interaction and clarification tables. Startup refusal/current recovery replacement is owned by persistence (`test_graph_storage_contract.py`, JSONL/rebuild/backup suites); no migration substitute was introduced.
- Removed unused legacy hydration helpers `_make_failed_run_with_downstream`, `_rebuild_run_from_events`, `_seed_historical_run_status` from `test_workflow_service.py`. Every shared service/artifact garbage collection test remains.
- Removed legacy ORM usage alias tests in `test_run_aggregation.py`, whose `merge_token_usage_by_model` helper had no live source caller. Current graph receipt accumulation, repeated model entries, failed execution usage, replay and provenance remain covered in `test_graph_usage_persistence.py`; retained untagged graph usage baseline behavior is current graph metadata semantics, not run lifecycle reconstruction.
- Removed the unsupported legacy live execution arm and legacy usage fallback from `test_reliable_plan_live_evaluation.py`. Its paid/credential gated path now evaluates two supported graph arms and writes their typed results; it was not paid-executed. Offline comparison artifact models were not changed because they are analysis schemas rather than an operational ingress.
- Removed redundant graph mode assignments, constructor arguments, request fields and response assertions in owned graph fixtures, runtime/graph API tests and recovery examples. Existing runtime assertions remain. Liveness bounded-keyset coverage now tests three graph rows without inventing a stale mode field. Conflict job coverage uses a valid paused graph run.

## Current event and signal coverage

Generic SQLite store/emitter/wiring tests now use current `RunWorktreeUpdated`, `AgentOutputEvent`, `AgentErrorEvent` and worktree creation-failure facts. Ordering, batch atomic behavior, listeners, payload lists/errors and JSONL/outbox semantics remain exercised. Pydantic event tests retain live run/worktree/agent/signal metadata and generic timestamp/list/default/event-type invariants. Conditional models/StepState remain; only removed `StepSkipped` event serialization/consistency assertions were retired. Graph clarification API/runtime request/answer/resume assertions remain in `test_graph_activity_stream.py`; the assertion querying a removed legacy clarification table was deleted.

Exact retired serialization test functions (`test_pydantic_events.py`; removed schema classes have no operational counterpart):

- `test_task_status_changed_round_trip`
- `test_task_status_changed_enum_serialization`
- `test_run_status_changed_round_trip`
- `test_run_status_changed_enum_serialization`
- `test_checklist_gate_evaluated_round_trip`
- `test_checklist_gate_evaluated_empty_list`
- `test_checklist_item_updated_round_trip`
- `test_checklist_item_graded_round_trip`
- `test_grade_detail_round_trip`
- `test_grades_evaluated_round_trip`
- `test_grades_evaluated_failing_items`
- `test_auto_verify_completed_round_trip`
- `test_step_completed_round_trip`
- `test_step_skipped_round_trip`
- `test_step_skipped_default_event_type`
- `test_step_human_approval_recorded_round_trip`
- `test_run_step_backward_round_trip`
- `test_run_step_backward_default_delta_none`
- `test_progression_accounting_snapshot_round_trip`
- `test_deserialize_event_preserves_non_historical_runner_values`
- `test_deserialize_event_accepts_historical_event_type_aliases`
- `test_agent_died_event_round_trip`
- `test_run_worktree_reset_events_round_trip`
- `test_task_reverted_round_trip`
- `test_health_check_event_round_trip`
- `test_health_check_event_default_event_type`
- `test_approval_requested_round_trip`
- `test_approval_decision_round_trip`
- `test_approval_decision_accepts_legacy_payload`
- `test_back_merge_completed_round_trip`
- `test_agent_fix_started_round_trip`
- `test_agent_fix_completed_round_trip`
- `test_fan_out_spawned_round_trip`
- `test_child_spawned_round_trip`
- `test_child_completed_round_trip`
- `test_child_failed_round_trip`
- `test_fan_out_completed_round_trip`
- `test_timestamp_default_factory`
- `test_mutable_list_defaults_are_independent`
- `test_event_type_string_value`
- `test_run_worktree_reset_requested_round_trip`
- `test_run_worktree_reset_completed_round_trip`
- `test_run_worktree_reset_failed_round_trip`
- `test_step_created_round_trip`
- `test_task_created_round_trip`
- `test_task_created_defaults`
- `test_task_attempt_created_round_trip`
- `test_task_attempt_created_optional_fields`
- `test_attempt_updated_round_trip`
- `test_attempt_updated_all_none`
- `test_attempt_updated_enum_serialization`
- `test_parent_oversight_facts_updated_round_trip`
- `test_parent_oversight_facts_updated_empty_patch`
- `test_fan_out_children_created_round_trip`
- `test_fan_out_children_created_defaults`
- `test_fan_out_children_created_enum_serialization`
- `test_fan_out_children_reset_round_trip`
- `test_fan_out_children_reset_default`
- `test_fan_out_child_retried_round_trip`
- `test_fan_out_child_retried_default`
- `test_step_index_rewound_round_trip`
- `test_step_index_rewound_zero`
- `test_clarification_requested_round_trip`
- `test_clarification_requested_default_event_type`
- `test_clarification_responded_round_trip`
- `test_clarification_responded_accepts_legacy_payload`


The removed reset command test was `test_run_worktree_reset_events_are_persisted`; its request/complete/fail command schemas are unsupported. The current shared create, delete, update, creation-failure and commit command tests remain. The removed `StepSkipped` group contained four event-only tests plus `test_event_and_state_consistency`.

Signals were a separate ingress gap: `SignalEnqueued` previously accepted arbitrary strings and the consumer silently acknowledged obsolete activities. New counterexamples for `activity_completed`, `activity_verified`, and `step_ready` first failed (3 expected failures; `/private/tmp/graph-only-signals-red.log`). Removed `WorkflowSignal.ACTIVITY_COMPLETED`/`ACTIVITY_VERIFIED` (`STEP_READY` was already absent). Signal event ingress now requires one of `run_start`, `resume`, `pause`, `cancel`; persistence validation therefore rejects removed signals even inside the current journal envelope. The consumer only acknowledges orphaned current signals, and transport drain converts before acknowledging rather than silently skipping unsupported values. The old retired-signal JSONL export test now proves orphaned current-signal export. Added real SQLite append refusal tests ensure even a constructed invalid signal writes no operational event.

## Verification

- Shared metadata/service/model/graph scheduler/file-state/history regression selection: **122 passed**, `/private/tmp/graph-contract-focused-2.log`.
- Signal enum/model/deserialization/real event transport/consumer/integration selection after the red counterexamples: **25 passed**, `/private/tmp/graph-only-signals-green.log`; real-store bypass refusal added and rerun: **28 passed**, `/private/tmp/graph-only-signals-green-2.log`.
- Owned 62 Python source/test files: Ruff check fixed only unused imports, then formatting applied. No suppression or mocking was introduced.
- Graph activity/usage/liveness/conflict/review plus original prune selection: **68 passed, 1 skipped, 9 prune failures** in `/private/tmp/graph-contract-product-regressions.log`. All nine failures identified fixture setup still calling retired signal drain. Prune now uses `create_active_empty_graph_run`, the existing real graph controller and real Git worktree helper, with every original prune assertion retained. Final prune selection: **15 passed**, `/private/tmp/graph-contract-prune-current.log`.
- Maintenance discard fixture no longer introduces an unknown historical graph event or incomplete obligations/signals. It uses a supported canonical graph lifecycle envelope with a stale archival checkpoint plus valid pending lifecycle/signal metadata. The real maintenance startup/API still refuses normal discard, disables execution, retains canonical source and tombstones the run. **1 passed**, `/private/tmp/graph-contract-maintenance-current.log`.
- Focused Pyright for signal production/types/tests and the live evaluation harness: **0 errors**, `/private/tmp/graph-contract-pyright.log`.

These are regression/builder evidence. Product-real independent API/UI/workflow validation and the complete repository gate remain the orchestrator/validator's responsibility; this artifact does not mark requirement rows validated by passing tests alone.
