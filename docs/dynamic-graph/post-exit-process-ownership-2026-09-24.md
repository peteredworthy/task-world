# Runner liveness (superseded 2026-09-25)

This note previously required OS-enforced containment of every descendant a
runner could start before graph dispatch would accept a host-process runner.
That requirement grew out of a missed dead-runner bug and ended up excluding
Codex Server and the Claude CLI from graph runs. It was removed.

Current policy:

- A runner is alive exactly while its `execute()` call runs in this server
  process. The lease is heartbeated for that time.
- Adapters wait for the processes they start, so work after a process exits
  (submitting, a CLI repair turn) is ordinary runner work. Each spawned CLI
  process reports its PID.
- After a restart, runners from the previous server process are dead. If a
  PID the runner reported is still alive, it is stopped before recovery.
- Process trees are not tracked beyond that. Descendants that deliberately
  detach from the runner are outside the runner contract.

Tests: `tests/integration/test_graph_post_exit_process_ownership.py` and
`tests/integration/test_graph_execution_process_authority_regressions.py`.
