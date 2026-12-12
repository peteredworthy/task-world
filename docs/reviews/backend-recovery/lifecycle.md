# Operator recovery and lifecycle

The [R4 and R5 cases](../../plans/backend-recovery/acceptance.md#recovery-and-diagnosis)
used disposable Git and file-backed SQLite, the production FastAPI routes via
ASGI, the signal consumer and scripted runners. No live run or paid transport
was used. The fixtures create the initial run record directly, so these cases
do not establish shipped routine discovery, network transport or grant handling.

## R4 · Ownership and operator decisions

The [gate interruption](../../../tests/integration/test_graph_gate_restart_ownership.py)
killed the driver while its baseline gate was running. A replacement executor
refused reconciliation. The child and supervisor identities and process group
had to exit before the test isolated a second uncertainty by temporarily moving
the original private owner marker. A fresh driver and API opened the same
database with no previous runner.

* `GET /api/runs/interrupted-baseline-gate` showed `stopping`. Previously the
  only explanation was `durable gate workspace identity is invalid`. The new
  diagnostic identifies the missing owner marker and its ownership ID.
* Two reads left the event stream unchanged. Pending actions were empty.
  `POST /api/runs/interrupted-baseline-gate/resume` returned 409. The reserved
  checkout retained its README and no replacement runner started.
* Restoring the original marker allowed the signal consumer to retry the same
  blocked stop. The gate workspace settled, the API showed `paused`, and
  `POST .../resume` returned 202. The driver dispatched one worker and one
  verifier, then the API showed `completed` with no live leases or attempts.
  Restoring the original marker was a controlled fixture action. Missing
  proof cannot be manufactured or bypassed through resume.

The [operator race](../../../tests/integration/test_graph_task_unit_resolution_api.py)
used a separate unit that exhausted twice. Before the fix, replaying the first
extension against the second candidate returned 200 and opened revision 3.
After the fix, concurrent extensions at either exhaustion returned one 200
and one 409. Stale or unscoped `accept` and `extend` requests at the second
exhaustion returned 409 and preserved the pending action. The two successful
extensions left exactly two operator directives and a budget of three.

Read `details.revision` from `GET /api/runs/{run_id}/pending-actions`. Include
that integer as `expected_revision` in `POST /api/runs/{run_id}/graph/units/{unit_id}/resolution`
or supply `--expected-revision` to `orchestrator runs resolve-unit`. Legacy
requests may omit it until the first operator extension. On a later exhaustion
an older client, including the unchanged UI, must use this API or CLI to resolve
the unit. The race concerns the unit resolution endpoint. Ordinary lifecycle
resume retains its existing idempotent behavior.

## R5 · Pause, cancel and clarification

The [process restart cases](../../../tests/integration/test_backend_recovery_lifecycle.py)
used `task_units: true` for builder checkpoint retention. The legacy mode
restored the baseline in the preliminary probe and does not provide this draft
retention guarantee. Each child process used `POST .../start` (202) and ran
the graph through an applied stop. A second process opened the database with
new runners. It compared the stopped API responses, exact attempt and lease
states, and event counts. A replay of retained fields matched the checkpoint.
A separate full event replay agreed on leases, attempts and outstanding
questions. Passive reads left both event streams unchanged.

| Run | Observed result |
|---|---|
| `lifecycle-pause` | Revert-file returned 409 during worker ownership and left the draft intact. Pause returned 202 with one active owner. Readback moved through `stopping` to `paused` with zero owners. Resume returned 202 after restart. One worker and one verifier completed with the draft retained. |
| `lifecycle-cancel` | Revert-file returned 409. Cancel returned 202 while the worker was still owned. Applied state moved from `stopping` to `cancelled`. No owner or pending action remained. Resume after restart returned 409 and no work started. |
| `lifecycle-clarification` | The runner callback requested an audience decision. The API showed `stopping`, then `paused` with one question. Answering the exact request and question from pending actions returned 200. Repeating it returned 409. One answer event was recorded, both new runners received “Only workspace members”, and the run completed with its draft intact. |

## Reproduction

The first command passed 18 cases, including foreign workspace refusals. The
second passed 46 cases, including the operator race and pure task-unit checks.
Focused Ruff lint, formatting and Pyright checks passed.

```sh
uv run pytest -q --run-slow --timeout=180 -n 4 --dist load --tb=short -m 'not e2e' \
  tests/integration/test_backend_recovery_lifecycle.py \
  tests/integration/test_graph_gate_restart_ownership.py::test_gate_owner_must_be_proven_before_operator_can_resume_to_completion \
  tests/integration/test_graph_task_unit_resolution_api.py \
  tests/integration/test_workspace_owner_proof.py tests/integration/test_workspace_tmpdir_restart.py \
  tests/integration/test_manual_review_ownership.py::test_manual_review_refuses_live_runner \
  tests/unit/test_cli_resolve_unit.py
uv run pytest -q -n 0 --run-slow --tb=short -m 'not e2e' \
  tests/integration/test_graph_task_unit_resolution_api.py tests/unit/test_cli_resolve_unit.py \
  tests/unit/test_graph_task_units.py
```
