# Dynamic progress builder v10

Acknowledged immutable criteria-v10.md SHA256 13a9c0710cd68f3da51378b6b062edb18ce85ee3f29e221229517f44a4410736 after implementing the initial criteria-v9 counterexample; final acceptance uses v10.

G22: bounded maintained node detail summaries already retain raw max_attempts. The lifecycle service resolves that value through canonical effective_node_max_attempts and carries it in typed GraphTaskProgressValue. Latest attempt policy wins, with builder worker precedence when worker/verifier share an attempt. Shared task summary logic gives declared and dynamic tasks the same exhaustion status, attempts/outcomes/blockers, exact pending clarification count and action. Dynamic absent progress exposes null max_attempts. No persisted-format revision, API replay or repair was added.

G23: generated tasks retain logical step/task/region ownership when displayed under a planner. Their containing display step counts those exact task actions once. RunCard badge navigation uses the selected task's step identity; RunBoard uses compound region keys so same-name generated tasks retain their DOM elements on reorder. Nullable retry budgets flow through summary/task detail frontend types and hooks, rendering unavailable explicitly.

Behavioral red: actual combined leased production clarification writes and ASGI GET reported canonical limit5 as1 (g22-red.log). Actual API-captured payload passed through real React/MemoryRouter showed pending click step_id=plan rather than generated-a, and same-name task reorder reused the wrong element (g23-ui-red.log).

Focused green: real API combined active/exhausted/declared/generated ownership, maintained rebuild equivalence, unavailable checkpoint and restored readback; 3 focused API tests initially passed, final enhanced case passed. Frontend 23 tests passed including real badge click, serialized compound links, stable reorder keys and unknown limit. Python pyright reports0 errors; focused ruff lint/format and frontend full lint/typecheck pass. Exact commands/output and digests are in builder-dynamic-v10-evidence.

Actual API probes are disposable historical accepted carriers plus current leased clarification writer requests. They prove supported readback and current clarification admission, not modern planner generation. Independent validator is separately exercising the production scripted generated-planning path, revision and inspector/activity isolation before acceptance. Full gate and fresh Astra review remain root-owned.

Automatic approval initially rejected the work as retirement-only scope. One retry explaining the original human full implementation-prompt request and the retirement answer's narrower policy scope was approved; no bypass or live-data mutation occurred.

## Corrective attempt 2 under unchanged v10 criteria

Independent actual browser review found that ActivityFeed still used the containing planner step for event ownership, task detail step/node lookup and bare React keys. The actual captured API run/activity/topology regression (g23-activity-red.log) reproduced two explicit node-owned outputs misclassified as unavailable historical ownership, plus duplicate T-01 key warnings. The builder now uses each summary's task_region_id/actual step_id in all of those slots, retaining display grouping separately. Unscoped historical event candidates remain based on the actual event task ID; ambiguous historical output stays at run level. Unscoped status-only task state is used only where the task ID is unique.

The trace also found Dashboard inspector toggle comparing bare task IDs; it now compares run plus compound owner. GraphPanel task-state lookup and row keys use canonical regions. RunDetail automatic pending-action deduplication includes run, step, task, action and clarification request identity and resets when no pending action remains. TaskRangeSelectorBar uses actual task.step_id as its fallback when no region is retained. Legacy-only RecoveryPanel and unconsumed legacy flat activity grouping retain their established contracts.

Actual independent dashboard inspector-switch red is retained by the validator. New real-object ActivityFeed regression checks canonical node-specific inspector actions and stable same-name card DOM identity on reorder. Focused frontend checks (including historical G19 activity behavior) and full frontend lint/typecheck are green. No freeze claim from attempt1 is reused: the expanded corrective source digests are recorded in source-proof.json. Independent browser inspection/replay remains required before acceptance.
