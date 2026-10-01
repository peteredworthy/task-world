# S3 — causal no-start dispatch failures

## Owning boundary and implementation

`GraphDispatchExecutor.dispatch` previously assembled the context outside its
typed catch. A deleted configured Agent therefore consumed all three outbox
attempts before the driver declared a runtime death. The existing caught
factory `AgentConfigError` path also emitted `agent_died` without starting a
runner. Both failed for causal acceptance before production changes.

The synchronous dispatch boundary now catches only typed deterministic Agent
binding/configuration and execution-contract errors. It sends a new typed
`dispatch_failed` command with the exact node, lease, execution, and generation.
The pure handler rejects inactive runs, incompatible identities, revoked
leases, running nodes, and existing baseline/execution attempts. Accepted
no-start failures emit `lease_revoked`, one canonical `FailureRecord` with
`phase=dispatch`, `failure_class=invalid_plan_failure`, `retryable=false`, and
original `reason`, followed by a failed-node fact. They emit no runtime-death or
recovery events. Redelivered effects cannot create another runner or duplicate
failure facts.

`read_graph_lifecycle_view` supplies a bounded 512-character causal error from
the durable dispatch failure when no higher-priority lifecycle error exists.
It requires the corresponding failed-node fact to remain the latest node
state, so subsequent node progression supersedes the error. Lifecycle status
and operator actions continue to come from their existing owners. The driver
harness returns with a durable pending pause, so this proof observes public
`status=stopping`, rather than claiming the pause has already been consumed.

Transient DB/I/O errors continue to escape into existing outbox backoff and
bounded retries. Runtime contract/death paths after a baseline/start remain
unchanged. `NodeCreatedPayload.profile` already validates `ModelProfile`; no
blanket `ValueError` catch or automatic Agent replacement was added. Agent
deletion policy and public selection semantics are unchanged.

## Baseline and red evidence

All commands below ran in the existing worktree only, with the prefix:

```sh
env UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline
```

Baseline: `pytest --run-slow -n 0 tests/integration/test_graph_agent_prompt_dispatch.py tests/integration/test_agent_identity_profile_dispatch.py tests/unit/test_outbox_retry.py`
— **7 passed**.

Red, before production edits: `pytest -n 0 tests/integration/test_graph_dispatch_failure_disposition.py`
— **2 failed**. Both acceptance cases observed one `agent_died` event despite
zero execute starts. The missing-Agent case also logged three failing outbox
deliveries. The public error readback remained null after the first disposition
repair, providing a second red assertion for the lifecycle readback addition.

An initial parameterized integration harness was rejected by the repository
collection guard; it was corrected into separate boundary tests before the
behavioral red run. No collection guard was bypassed.

## Green and product-path proof

`pytest --run-slow -n 0 tests/integration/test_graph_dispatch_failure_disposition.py tests/unit/test_graph_dispatch_failed_command.py tests/unit/test_graph_dispatch_on_output.py tests/unit/test_outbox_retry.py tests/integration/test_graph_runner_recovery_dispatch.py::test_runner_recovery_outbox_restores_selectively_is_idempotent_and_holds_worktree_lock tests/integration/test_graph_runner_recovery_dispatch.py::test_restart_with_staged_close_intent_and_no_live_runner_recovers_without_witness --tb=short`
— **143 passed**.

`pytest --run-slow -n 0 tests/integration/test_graph_outbox_crash_points.py::test_failed_dispatch_uses_backoff_before_retrying tests/integration/test_graph_outbox_crash_points.py::test_dispatcher_idles_when_only_future_backoff_rows_exist tests/unit/test_graph_commands.py -k 'failed_dispatch_uses_backoff or dispatcher_idles or agent_died' --tb=short`
— **23 passed**, 268 deselected. This retains real outbox backoff/idling and
existing runtime-death recovery/attempt limits.

The new three integration tests use the production `GraphRunDriver`, disposable
real Git/SQLite, actual Agent deletion, a typed configuration-failing factory,
and the actual `GET /api/runs/{id}` REST route through `ASGITransport`. New
acceptance tests carry `graph_qualification`. The transient control injects one
`OperationalError` from the context-delivery collaborator; normal retries then
reach the same causal configuration disposition. No mock, model, live database,
or schema migration is used.

| Real-driver case | Dispatch attempts | Factory calls | Execute starts | Death/retry events | Durable/public result |
| --- | --- | --- | --- | --- | --- |
| Deleted configured Agent | 1 | 0 | 0 | 0 / 0 | Nonretryable dispatch failure; REST `last_error=Agent not found: <deleted id>` |
| Factory `AgentConfigError` | 1 | 1 | 0 | 0 / 0 | Nonretryable dispatch failure; REST retains `durable runner configuration invalid` |
| Transient context DB/I/O, then factory defect | 2 | 1 | 0 | 0 / 0 | First delivery retries; second concludes the deterministic failure |

Each case redelivers the same original outbox item through a fresh executor and
asserts an unchanged durable graph head, compares canonical replay against fresh
projection for lease/node state and complete FailureRecord value, and checks the
actual REST status/error against the public lifecycle reader. The deleted Agent
remains deleted.

Focused `ruff check --no-cache` and `pyright` passed for the eight implementation
and test files. `ruff format --no-cache` was applied. The narrow existing
`RecordingExecutor` test collaborator gained a dispatch-failure recorder while
retaining its runtime-failure recorder. A cache-write permission warning appeared
on pytest runs; all checks completed successfully. Full default/qualification
and repository gate runs are owned by root after S1–S3 integration.

## Files and remaining work

- `src/orchestrator/graph/command_models.py`
- `src/orchestrator/graph/commands/__init__.py`
- `src/orchestrator/graph/commands/records.py`
- `src/orchestrator/graph_runtime/dispatch.py`
- `src/orchestrator/graph_runtime/lifecycle_view.py`
- `tests/integration/test_graph_dispatch_failure_disposition.py`
- `tests/unit/test_graph_dispatch_failed_command.py`
- Narrow collaborator addition in `tests/unit/test_graph_dispatch_on_output.py`

No new event schema, public graph export, API route, module, or database table
was introduced. Root should include `dispatch_failed` in its command authority
matrix. No S3 implementation gap remains; independent validation and full gates
remain pending.

## Full-gate contract follow-through

The root default gate exposed three stale S3 expectations: the explicit command
examples/identity matrix omitted `dispatch_failed`, the strict registry count
still expected 35 commands, and the missing-close-capability integration case
expected the old fabricated `agent_died` event. All were repaired without
production changes. The command example supplies every required field and the
identity matrix verifies nonblank node, lease and execution IDs. The strict
registry now explicitly contains all 36 commands with `extra=forbid`.

The missing-close-capability acceptance case now checks the complete canonical
FailureRecord value (dispatch phase, nonretryable invalid-plan classification,
exact original closure cause, node/lease/execution/generation), a completed
one-attempt outbox effect, no runner execute start, no death/baseline/recovery
facts, revoked lease, failed node, absent execution attempts, and matching
public lifecycle error. It carries `graph_qualification`.

With the same uv environment prefix:

`pytest --run-slow -n 0 tests/unit/test_final_review_contracts.py tests/unit/test_lifecycle_command_payloads.py tests/integration/test_graph_liveness_reconciliation.py --tb=short`
— **49 passed** in 86.05 seconds. Focused Ruff, Pyright and `git diff --check`
passed. These repairs add only the three test files listed in this command to
S3's changed-file scope; root owns the integrated gate rerun.
