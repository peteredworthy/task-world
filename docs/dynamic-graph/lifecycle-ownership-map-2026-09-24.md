# Graph lifecycle ownership map

This map records the current owners of the workflow-row mirror and graph
lifecycle bridge. The workflow row and graph event stream are separate durable
protocols; no current operation makes their updates atomic.

| Concern | Owner | Durable evidence / boundary |
| --- | --- | --- |
| Legal graph lifecycle transitions | `GraphController` and graph command reducers | `run_lifecycle_changed` events, validated against the current graph position and lifecycle state. |
| Pause/cancel intent and stop ordering | `SignalConsumer` | Workflow `STOPPING` row plus queued signal; for graph runs it waits for execution quiescence, applies the graph pause/cancel, then applies the terminal workflow-row transition. |
| Ordinary driver outcome mirror | `GraphRunDriver.run` | Reads the current workflow status after the graph reaches quiescence. While the row remains `ACTIVE`, it finalizes an exact completed graph, mirrors graph failure, or applies a blocked/crash pause. |
| Workflow status changes and status events | `WorkflowService` | Applies allowed status transitions and appends workflow status events. Graph completion additionally owns worktree finalization and its receipt. |
| Stale execution callbacks | Graph callback command boundary | Execution identity, lease identity/generation, and observed graph position determine acceptance; stale callbacks are recorded as rejected and cannot change a terminal graph. |
| Process-external worktree mutation | `workflow/worktree_mutations.py` | Owns checkout mutations across processes. Lifecycle refactoring must not substitute an in-process lock for this ownership contract. |

## Why no transition was extracted in this pass

The duplicated-looking decisions have different required evidence and ordering.
The driver mirrors a quiescent graph outcome only if the workflow row is still
active. The signal consumer starts from durable stop intent, proves execution
quiescence, changes graph lifecycle, and then changes workflow status. Driver
crash handling records a resumable pause and re-raises; an operator stop must
not be overwritten by that pause. Successful completion also performs
worktree finalization before the completed workflow status is committed.
Combining these branches into a generic status mapper would move policy without
giving one owner the evidence needed to safely perform the transition.

The remaining B4/F10 gap is a typed owner that can coordinate both durable
protocols while retaining each operation's evidence and ordering. A future
extraction should start with a real-store parity matrix for driver crash,
queued stop, stale callback, exact completion, and process-external worktree
ownership. This pass did not change transition code.

## Validation evidence and limitation

The real-store crash bridge, manual-cancel recovery ordering, exact successful
driver completion, and stale-callback readback tests pass. The Codex test
fixture now implements an in-process owned-turn close receiver and matching
terminal completion receipt, so the stale callback is exercised after actual
completion and read through the appended event page. The sibling supported
callbacks test reaches `outcome.completed is True`; its later final-blockers
API request currently returns HTTP 503, which is a separate readback failure
and does not invalidate the stale-callback transition evidence.
