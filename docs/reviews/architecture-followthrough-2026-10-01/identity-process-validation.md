# Independent validation: F02, F04, F06, F07

Source: `/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world`.
The validator read the current implementation and builder notes, changed no
production or test files, and used only temporary SQLite/Git state, real
subprocesses, and explicitly injected collaborators. No live database or paid
model transport was used. F01/F03 were concurrently owned by other builders;
their shared compiler/dispatch edits are integration constraints, not changes
implemented by this validator.

F02, F04, F06 and F07 pass the bounded independent checks below. A concrete
historical incomplete-identity recovery gap was found, repaired by the parent,
and independently rechecked against the same real subprocess counterexample.
No unresolved acceptance gap remains within this validator's stated scope.

## Reproducible independent evidence

- [Interface/runtime probe](evidence/identity-process-probe.py)
- [Observed results](evidence/identity-process-evidence.json)
- [Historical recovery counterexample](evidence/legacy-identity-probe.py)
- [Historical recovery closure result](evidence/legacy-identity-closure.json)
- [Source SHA-256 snapshot after closure](evidence/identity-process-source-hashes.txt)

Run from the worktree, preserving its source imports:

```bash
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline python docs/reviews/architecture-followthrough-2026-10-01/evidence/identity-process-probe.py
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline python docs/reviews/architecture-followthrough-2026-10-01/evidence/legacy-identity-probe.py
```

The first probe prints the resolved source path and checks it belongs to the
current worktree. Its real UNKNOWN-observation case uses this macOS host's
access denial for PID 1 with a deliberately impossible identity (`create_time=0`,
zero command hash). It never signals that process: UNKNOWN observations only
wait, and the sentinel could not equal a newly inspectable live process. The
probe intentionally reports failure if this OS-dependent UNKNOWN condition is
unavailable rather than claiming that boundary was exercised.

## F02: stable Agent identities

The actual ASGI app, Agent CRUD routes, settings routes, saved YAML,
`seed_run`, graph scheduling, `assemble_graph_dispatch_context`, and production
prompt construction were used together.

- Eight concurrent sessions seeded a fresh database: exactly the three stable
  factory IDs appeared. Two further eight-session bootstrap rounds preserved
  renamed/customized defaults and handled deletion with three occupied fallback
  labels. The recreated default retained `default-builder` and selected
  `Builder (default-builder-3)`; the independent occupants remained intact.
- Renaming an API-created Agent after graph compilation retained its durable
  node binding and exact prompt. Another Agent taking the old display name did
  not affect dispatch.
- Deleting the bound ID caused `AgentNotFoundError` for both task-profile and
  Agent-profile dispatch contexts. No prompt or profile silently disappeared.
- The real YAML validation API rejected 12 malformed binding cases spanning
  routine/step/task levels: traversal, slash, whitespace, and newline. Its
  established response contract is HTTP 200 with `valid=false`; invalid Agent
  profile values return HTTP 422 from the real CRUD API.
- Source review found compiler inheritance by ID, ID lookup in the production
  typed binding resolver, creation-time seeding, and no new runtime name
  compatibility or schema migration path.

## F04: effective profiles and selected runner models

Six independently assembled/constructed cases passed. These used values saved
through the settings API and actual registered Codex Server/CLI constructors,
with an observing wrapper around the factory DI boundary; no runner transport
was started for this matrix.

| Task profile | Agent profile | Selected runner | Expected/observed model |
| --- | --- | --- | --- |
| designer | architect | Codex Server | `codex-task` |
| absent | architect | Codex Server | `codex-agent` |
| designer | architect | CLI | `cli-task` |
| absent | architect | CLI | `cli-agent` |
| designer; defaults removed | architect | Codex Server | `explicit-fallback` |
| designer; defaults removed; no configured model | architect | Codex Server | no override |

Changing the bound Agent's profile through the API subsequently changed the
profile of the task that omitted one, while its sibling's explicit `designer`
profile remained authoritative. The factory retained the selected runner in all
cases; defaults from the other runner did not leak across the boundary.

A separate real graph/outbox/dispatcher probe combined a changed Planner
profile, contradictory saved defaults, and an incorrect explicit fallback.
The sealed reliable-plan assignment still selected `gpt-5.6-sol`, both in the
factory arguments and in the actual Codex adapter's `thread/start.model` JSON-RPC
packet sent to an injected in-memory transport. This extends the builder packet
test, which checks construction arguments but does not assert the packet's model.

## F06: exact reported root recovery

Independent real subprocess evidence confirms that immediately after production
`GraphDispatchExecutor._ensure_previous_writer_gone` returns, the reported root
is GONE. The caller performs no intervening `wait()`. Its real child remains
ALIVE and continues writing after recovery; cleanup terminates it separately.

A real uninspectable exact-identity observation times out with
`ProcessQuiescenceError: runner process exit is unconfirmed (pid=1, state=unknown)`.
The same observation in a durable interrupted conflict job yields
`status=recovery_needed`, retains `active_run_id`, leaves `finished_at` unset,
and reports that the worktree remains reserved. `has_active` remains true.

The counterexample found during validation concerns an accepted older fact, not a modern
producer. A disposable event fixture stores `state=started`, a real live root
PID, and no creation time/command hash. The supported legacy normalizer marks
it `invalid_metadata`, clears the identity, and supplies an explicit error.
The recovery query selected that row because its raw PID was present, but
`dispatch.py` then returned on the normalized absent identity. Observed output:

```json
{
  "stored_state": "started",
  "stored_pid_present": true,
  "normalized_state": "invalid_metadata",
  "recovery_returned": true,
  "reported_root_immediate_state": "alive"
}
```

Modern `GraphRunnerRuntimeObserved` validation forbids new partial identities.
Nevertheless, recovery still consumes normalized historical observations, and
`reconcile_execution_attempts` invokes this guard before requesting recovery.
The parent corrected the selected-reported-PID branch to raise
`ProcessQuiescenceError` when normalization removes its identity, and added a
permanent integration regression. The independent historical probe was updated
to assert intended refusal and rerun against that source. It passes: recovery
raises `execution exec-25 reported an incomplete runner process identity`
and the real root remains ALIVE for explicit cleanup. This is the safe outcome
because no reusable-PID-safe identity exists to authorize signalling.
The source does not guess an identity, signal a bare PID, rewrite history, or
change the missing/non-process-owned cases. The evidence JSON retains the exact
observed execution ID; that generated ID is not part of the contract.

## F07: remove the unused hierarchy, retain domain responses

`orchestrator.errors` no longer imports, and source/test searches found no
`OrchestratorError`, `ErrorCode`, or `orchestrator.errors` references. The removed
root module and its two experiment-only test files account for 525 deleted lines.
The real registered domain API handlers still return:

| Request | Status | Observed body |
| --- | --- | --- |
| missing run | 404 | `{"error":"run_not_found","run_id":"validator-missing"}` |
| missing routine | 404 | `{"error":"routine_not_found","path":"validator-missing"}` |
| missing Agent | 404 | `{"detail":"Agent not found: validator-missing"}` |

## Focused regression evidence and limits

The four focused files below passed independently: **12 passed in 7.77 seconds**.

```bash
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline pytest --run-slow -n 0 -o cache_dir=/private/tmp/task-world-architecture-pytest-cache tests/integration/test_agent_identity_profile_dispatch.py tests/integration/test_reliable_plan_dispatch_packet.py tests/unit/test_graph_process_ownership.py tests/integration/test_graph_post_exit_process_ownership.py
```

The standalone evidence adds interacting conditions and real API/driver/process
paths beyond these builder tests. It does not prove paid model behavior, all
possible OS access states, descendant containment, or a historical-data migration.
No full suite was run by this validator; the parent owns the integrated gate and
the shared F01/F03 interaction checks. Existing operational data cutover remains
the explicit, separately inspected responsibility described in the builder report.
