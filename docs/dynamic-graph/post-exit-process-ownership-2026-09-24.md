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

Until that capability exists, graph dispatch does not admit host-process
runners. The CLI subprocess remains available for legacy runs. The graph
driver pauses a CLI graph run before seeding with `graph_runner_unsupported`;
direct graph dispatch rejects a host-process adapter before spawning it. The
runtime still keeps the root-PID monitor for exact historical observations and
fail-closed recovery. Do not suppress process-loss observations or infer
quiescence from `execute()` return or root PID exit alone.

## Follow-up safety proof

A fast post-exit submit can finish before the liveness poll. Before the
follow-up fix, the runtime recorded `exited`, and recovery accepted that event
while a detached writer kept writing. A separate real subprocess used a double
fork to reparent a writer while its root stayed alive; freezing and killing the
observed root tree produced `process_tree_quiesced`, which recovery also
accepted while the writer remained active. Both states now refuse recovery
transfer because neither proves containment. Even an ordinary host-process
graph runner then cannot finalize: its adapter returns only after the root
exits, and completion calls the same quiescence gate. Graph capability and
dispatch admission therefore reject host-process runners until a durable,
OS-enforced resource boundary and terminal adapter completion proof exist.

The real subprocess probes in
`tests/integration/test_graph_post_exit_process_ownership.py` and the full
Git/SQLite dispatch test in
`tests/integration/test_graph_execution_process_authority_regressions.py`
cover those fences. The API/driver preflight and evidence-digest readback are
covered in `tests/integration/test_graph_fr16_acceptance.py`. Automatic
recovery after a crash with both root and children dead remains blocked when
the prior execution lacked complete containment evidence; observing that no
process is live now cannot prove there was no escaped writer during the
unobserved interval.
