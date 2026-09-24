# Post-exit runner ownership gap

## Observed behavior

The Claude CLI adapter waits for its child process, then may submit the result
or spawn a bounded repair turn before `execute()` returns. The graph runtime's
host-process monitor currently treats disappearance of the reported root PID
while `execute()` remains active as `RunnerProcessMissingError`. It cancels the
runner task and records a `missing` runtime observation. This is fail-closed:
the adapter's post-exit work is interrupted and the attempt cannot complete.

A root can also start a detached writer that outlives it. A real-subprocess
test starts such a writer in a new session, verifies that it continues writing
after root exit, and confirms `_ensure_previous_writer_gone` refuses recovery
because durable evidence does not prove descendant ownership or quiescence.
The current fence does not mistake root PID exit for a drained process tree.

## Evidence

`tests/integration/test_graph_post_exit_process_ownership.py` builds an actual
SQLite graph seed and lease, then runs a real Python subprocess through the
production `CLIAgent` and `GraphDispatchExecutor._execute_runner_with_health`
boundary. The post-exit submit holds for 200 ms against a 30 ms liveness poll;
the monitor records `missing`, cancels the submit, and does not mark the
process-owned operation complete. The detached-writer case leaves an exact
writer alive and writing, while recovery raises `ProcessQuiescenceError`.

These traces characterize the monitor and recovery boundary. They do not
qualify successful end-to-end CLI submission under process loss.

## Contract needed for a safe fix

A durable ownership handoff must distinguish the child process lifetime from
the adapter's post-exit operation and must make the runner's complete writer
resource set observable across a restart. PID, create time, and command hash
identify only the root. A process group or session ID alone is insufficient if
children can detach into a new session. A future runner contract needs a
durable, OS-enforced process containment/resource identity (or complete
descendant evidence that cannot be escaped), plus a terminal observation that
the adapter finished submission/repair and every contained writer is gone.
The runtime can then keep adapter-owned work heartbeated while it remains
active, and recovery can transfer ownership only after the same durable
resource boundary is proven empty. Missing or uninspectable evidence must
continue to block recovery.

Until that capability exists, production keeps the current fail-closed root
PID fence. Do not suppress process-loss observations or infer quiescence from
`execute()` return or root PID exit alone.
