> Historical review: this records the Task World examination of the
> candidate before the evaluator snapshot fix described in the
> [hardening plan](../plans/2026-12-04-growing-graph-revision-hardening.md).

# Independent growing-graph hardening review

Revision attempt 2 reviews the same prepared candidate as `candidate-s-01-t-01-1`. All 19 manifest hashes match and all three requested product paths passed. The candidate retains a legacy verifier scheduling defect. An accepted binding names one candidate record while the granted lease selects the rejected snapshot of another.

## R1 · Candidate integrity

I read the manifest and installer, then ran the two commands from the run worktree root.

```bash
UV_NO_SYNC=1 uv run python /private/tmp/task-world-hardening-20261205/final-review-bundle/install.py
UV_NO_SYNC=1 uv run python /private/tmp/task-world-hardening-20261205/final-review-bundle/check.py
```

The installer exited 1 at its preflight. The first path, `docs/plans/2026-11-29-task-revision-loop.md`, already had candidate hash `d34234ddd91c7d6251bbe20f2060d3f2d9c25d85d7f9f3c3775cfd427413ba9d`. Preflight expected the pristine base hash. The installer checks all paths before copying, so this invocation wrote nothing. The checker exited 0 with `Verified 19 exact candidate files`. The checkout base is `213b33007636d73e8579b2c1fd7d5f0e2dd6a616`. The manifest SHA-256 is `3a5418307053bebabd2ca9bba572bbfd485a872d1003ad13c6801c8e0b85dd52`. I used `UV_NO_SYNC=1` to run against the existing environment.

## R2 · Joined product paths

```bash
UV_NO_SYNC=1 uv run pytest --run-slow --run-e2e -q -n 0 --timeout=180 tests/integration/test_graph_decision_unit_product_path.py::test_decision_unit_revision_releases_successor_with_accepted_evidence tests/integration/test_graph_sequential_product_path.py::test_decision_v1_mixed_unit_and_run_wide_recovery tests/integration/test_graph_runner_e2e.py::test_graph_runner_verifier_fail_needs_revision
```

Exit 0. Pytest reported `3 passed in 99.25s (0:01:39)` in this revision. All three cases ran in one foreground invocation, which finished before any additional test or probe.

- The joined revision case uses the API, driver and dispatcher with scripted runners. It observes revision 2 on the same worker and evaluator nodes, with sealed worker/verifier assignments retained and revision 1's exact snapshot as the new base. It checks live snapshot readback, replay parity, successor dispatch after closure, and final acceptance/audit citations to the accepted revision. No unit-failure corrective work region is created. [Joined revision test](../../tests/integration/test_graph_decision_unit_product_path.py#L33)
- The mixed case separates the failed batch report that reopens the unit from the failed run-wide audit. It confirms that the corrective worker was dispatched with the gap tied to the failed audit and exact passing checks, then reaches completion with a passing audit. Exact corrective lease snapshot selection is asserted in the separate scheduler tests. [Mixed case](../../tests/integration/test_graph_sequential_product_path.py#L2242) · [Recovery tests](../../tests/unit/test_graph_final_recovery_snapshots.py#L250)
- The explicit legacy-mode case sees `needs_revision`, exactly one recovery planner dispatch, and a completed planner. Its endpoint is recovery planner completion. [Legacy case](../../tests/integration/test_graph_runner_e2e.py#L1637)

After the joined run and the legacy lease probe, I ran this focused command.

```bash
UV_NO_SYNC=1 uv run pytest -q -n 0 \
  tests/unit/test_graph_candidate_identity_collisions.py \
  tests/unit/test_graph_final_recovery_snapshots.py \
  tests/unit/test_graph_planner_task_units.py::test_growing_patch_machine \
  tests/unit/test_graph_planner_task_units.py::test_growing_graph_successors_wait_for_the_revised_candidate \
  tests/unit/test_graph_planner_task_units.py::test_growing_planner_unit_exhausts_after_repeated_failed_checks \
  tests/unit/test_graph_planner_task_units.py::test_shipped_routine_shapes_accept_and_replay_growing_unit_patches \
  tests/unit/test_graph_projection_replay_equivalence.py::test_snapshot_authority_binds_the_exact_candidate_record_when_logical_id_is_reused \
  tests/integration/test_graph_progress_retry_ownership.py::test_new_worker_candidate_record_does_not_inherit_reused_logical_id_report
```

Exit 0. Pytest reported `137 passed in 37.36s`. The previous verifier recorded 480 passing tests in a broader focused run.

## R3 · Independent inspection and findings

- **Patch and revision invariants.** The planner tests call the actual patch command and fold validated events. Rejected patches compare node payloads and states, edges, bindings, records, snapshots, units and leases. The growing harness invokes the I1–I7 oracle and checks replay after commands. Deterministic witnesses add successor edges before, during and after revision, withhold successor leases while the unit is open, and bind the accepted report and snapshot on closure. A passing verifier with a pending check cannot close the unit, and a later failed check opens a revision on the previous candidate's snapshot. The exhaustion and stranded-escalation cases cover the escalation boundary. I traced the scheduler's indexed incoming edges and unit gates and the callback's use of the unit-decision path. [Patch assertions](../../tests/unit/test_graph_planner_task_units.py#L138) · [Growing machine and witnesses](../../tests/unit/test_graph_planner_task_units.py#L1481) · [Unit decisions](../../src/orchestrator/graph/commands/task_units.py#L174)
- **Evidence ownership and recovery.** I traced callback validation, task projection and lease selection. The changes isolate final-audit verdicts from task snapshot authority, scope unit verdicts to evaluator membership, prefer exact producer-record identity, and retain a failed evaluator's result. Tests cover stale and distinct IDs, an operator-accepted snapshot with its failed report retained, and exact record ownership across checkpoint replay. Run-wide recovery checks the report, cited candidate, accepted file state and safe snapshot before granting the corrective lease. Final-check recovery also requires its exact failed check and a passing batch-verifier receipt. The correction compiler propagates its bound checks into the durable gap. [Callbacks](../../src/orchestrator/graph/commands/callbacks.py#L1359) · [Projection](../../src/orchestrator/graph/projections.py#L1029) · [Correction compiler](../../src/orchestrator/graph/correction_decision.py#L1025) · [Run-wide snapshot selection](../../src/orchestrator/graph/commands/schedule.py#L504)
- **Inventory.** I reconciled the shipped files with the parameterized inventory and the plan. The 21 admitted shapes include the initially planner-only `dynamic-graph-feature`. The inventory seeds each admitted routine, accepts and rejects a patch, replays and schedules one tick. It explicitly checks the active `per-model-yaml` duplicate expanded step IDs and both archived `idea-to-plan` variants' unsupported transitions. The bounded growing machine uses pass/fail delivery on one starting fixture. Full routine workflows, the original broader crash/incomplete/oversized outcome matrix and arbitrary crossing-unit closure orders remain open. [Inventory test](../../tests/unit/test_graph_planner_task_units.py#L1900) · [Hardening plan](../plans/2026-12-04-growing-graph-revision-hardening.md)

### Blocking defect · Legacy verifier lease loses the exact record identity

I independently reproduced the finding with the installed candidate's command fixtures. The first horizon region, named `new`, produced and failed `record-new` under logical ID `candidate-shared`. The second region, named `old`, submitted `record-old` under the same logical ID. Both patches and the candidate callbacks were accepted. I resolved the expected snapshot from the exact record and its accepted file state, then read the actual lease from `schedule_tick`. The graph replay reproduced the live state. The final assertion failed with exit 1.

| Evidence | Observed value |
| --- | --- |
| Bound candidate record | `record-old` |
| Expected snapshot for that record | `snapshot-89-candidate-shared` |
| Older rejected candidate snapshot | `snapshot-53-candidate-shared` |
| Granted verifier lease base | `snapshot-53-candidate-shared` |

The active scheduler calls `_base_snapshot_id_for_node` before it grants a lease. For verifiers, the `candidate_under_test` branch converts the bound record ID to a logical ID in `_bound_candidate_under_test_id`. `_snapshot_id_for_candidate` returns the first matching candidate's snapshot across regions. The selected base is written to `lease_granted` and is used by the dispatch context. The probe reaches the acknowledged lease. Verifier process file reads remain unobserved. Both lookup functions are present in the base revision. The joined legacy test ends at planner completion and omits this duplicate-ID verifier lease. [Scheduler call and lease](../../src/orchestrator/graph/commands/schedule.py#L338) · [Logical-ID conversion and lookup](../../src/orchestrator/graph/commands/schedule.py#L800) · [Dispatch context](../../src/orchestrator/graph_runtime/dispatch.py#L1177) · [Command fixtures](../../tests/unit/test_graph_candidate_identity_collisions.py#L185)

Reproduce from the run worktree root.

```bash
PYTHONHASHSEED=0 UV_NO_SYNC=1 uv run python - <<'PY'
from orchestrator.graph import (
    build_projection,
    file_state_records_view,
    input_bindings_for_node_view,
    output_record_payloads_view,
    task_region_snapshot_authority_view,
)
from orchestrator.graph_runtime import instantiate_horizon_template
from tests.unit.graph_task_unit_harness import _callback_payload, _worker_records, rejections
from tests.unit.test_graph_candidate_identity_collisions import (
    _apply_patch,
    _legacy_candidate_region,
    _started_legacy_run,
)

run = _started_legacy_run()
_legacy_candidate_region(run, "new", "fail")
rejected, = task_region_snapshot_authority_view(run.projection)["new"].rejected_snapshots
implementation = instantiate_horizon_template(
    "implementation_region", region_id="old", candidate_id="candidate-shared"
)["ops"]
validation = instantiate_horizon_template("validation_region", region_id="old")["ops"]
validation[0]["node"]["base_snapshot_selection"] = "candidate_under_test"
_apply_patch(run, [*implementation, *validation], proposer="planner-test", patch_id="old")

worker = "worker-implementation-old"
verifier = "verifier-validation-old"
assert worker in run.tick(base_snapshot_id="baseline")
lease = run.leases.pop(worker)
records = _worker_records(worker, "old", 1, lease, len(run.events), "candidate-shared", None)
records[0]["record_id"] = "record-old"
accepted = run.command(
    "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, records)
)
assert not rejections(accepted)
binding = input_bindings_for_node_view(run.projection, verifier)["candidate_under_test"]
assert binding.record_ids == ["record-old"]
candidate = output_record_payloads_view(run.projection)["record-old"]
record_id, = candidate.file_state_record_ids
expected = file_state_records_view(run.projection)[record_id].snapshot_id

assert verifier in run.tick(base_snapshot_id="baseline")
granted = run.leases[verifier]["base_snapshot_id"]
assert build_projection(run.events) == run.projection
print(f"bound={binding.record_ids} expected={expected} rejected={rejected.snapshot_id} granted={granted}")
assert granted == expected, "verifier lease must use the bound candidate record's snapshot"
PY
```

### Other limits

Generic unstamped legacy final-audit recovery has accepted-command proof for logical and record-ID references. Generic unstamped final-check recovery lacks corresponding proof. The stamped lineage resolver still uses the first candidate with a matching logical ID. I reran the projection-level probe with constructed events from the stamped audit fixture. The logical reference `candidate-1` selected region `unit` and `snapshot-1`. Substituting `candidate-record-1` in the audit report, failed verdict and corrective selector preserved the binding and citations but produced no region and `missing_rejected_candidate_snapshot:candidate-record-1`. The real patch stamper calls the same resolver. Evidence through accepted reliable-plan commands would require an alias report and corrective patch accepted through that path. The joined mixed case uses noncolliding IDs. [Legacy audit case](../../tests/unit/test_graph_candidate_identity_collisions.py#L289) · [Stamped fixture](../../tests/unit/test_graph_final_recovery_snapshots.py#L36) · [Lineage resolver](../../src/orchestrator/graph/semantic_applicability.py#L55) · [Patch stamper](../../src/orchestrator/graph/commands/patches.py#L872)

The joined and focused runs use scripted runners and command fixtures. Paid model reliability is outside their scope. The full host gate results in the plan are historical. The bundle checker again exited 0 with `Verified 19 exact candidate files` after the tests and probes.

## Independent verification of `candidate-s-01-t-01-2`

This section records the verifier's observations. The sections above are the review preserved in the bound candidate snapshot. Before appending this section, the worktree review and the snapshot at `e90ccac0d2d52fc51c8bf18ee6b72e7b00cf0dc1` had the same Git blob hash, `c046391b21b392dc06a782513c76a6ca54655f17`.

### R1 — Candidate integrity

From the worktree root I read the manifest and installer, then executed:

```bash
uv run python /private/tmp/task-world-hardening-20261205/final-review-bundle/install.py
uv run python /private/tmp/task-world-hardening-20261205/final-review-bundle/check.py
```

The installer exited 1 at its read-only preflight because the first file already had candidate hash `d34234ddd91c7d6251bbe20f2060d3f2d9c25d85d7f9f3c3775cfd427413ba9d`. The checker exited 0 and printed `Verified 19 exact candidate files`. I separately compared the manifest base entries with the Git objects in worktree HEAD `213b33007636d73e8579b2c1fd7d5f0e2dd6a616`. All 19 entries matched, including the three entries marked absent at base. I left the prepared candidate files in place.

### R2 — Foreground product-path run

```bash
uv run pytest --run-slow --run-e2e -q -n 0 --timeout=180 tests/integration/test_graph_decision_unit_product_path.py::test_decision_unit_revision_releases_successor_with_accepted_evidence tests/integration/test_graph_sequential_product_path.py::test_decision_v1_mixed_unit_and_run_wide_recovery tests/integration/test_graph_runner_e2e.py::test_graph_runner_verifier_fail_needs_revision
```

Exit 0, `3 passed in 81.58s (0:01:21)`. The command finished before I started any other test or probe. The joined decision test asserts the revised worker's base, retained assignment on both runner contexts, the accepted snapshot and verifier receipt in live API readback, replay parity, and successor dispatch after closure. Final acceptance excludes the failed candidate and report. The mixed test links the revision to its failed batch report, observes corrective dispatch from a separate failed final audit, and checks the gap's exact report and passing-check citations. The explicit legacy case reaches `needs_revision` and one completed recovery planner. Its assertions end there. [Joined revision](../../tests/integration/test_graph_decision_unit_product_path.py#L33) · [Mixed recovery](../../tests/integration/test_graph_sequential_product_path.py#L2242) · [Legacy recovery](../../tests/integration/test_graph_runner_e2e.py#L1637)

### R3 — Independent assessment

- The growing machine submits real patches, applies validated events, and compares replay after each command. Its rejection wrapper checks graph facts and accepted history, and deterministic witnesses exercise successor edges around revision, wait for the last evaluator, and cover exhaustion. The scheduler uses indexed incoming edges and blocks required consumers of open units. After delivered callbacks, the unit-decision path waits for every member and gives failure evidence precedence. The bounded machine generates pass/fail outcomes. The growing-graph crash, incomplete and oversized delivery matrix and arbitrary crossing-unit closure orders remain broader than this evidence. [Patch checks](../../tests/unit/test_graph_planner_task_units.py#L138) · [Growing machine](../../tests/unit/test_graph_planner_task_units.py#L1481) · [Oracle](../../tests/unit/graph_task_unit_harness.py#L563) · [Scheduler gate](../../src/orchestrator/graph/commands/schedule.py#L1244) · [Unit decision](../../src/orchestrator/graph/commands/task_units.py#L174)
- I compared the routine inventory with the 24 shipped YAML paths. The 21 admitted cases include the planner-only `dynamic-graph-feature`. The test exercises a patch acceptance and rejection, replay and one tick. It also exercises the duplicate expanded step-ID rejection for `per-model-yaml` and unsupported transition rejection for both archived `idea-to-plan` variants. Full routine completion, all crossing-unit interleavings, and paid model behavior remain outside this evidence. The plan's full host qualification results are historical. [Inventory](../../tests/unit/test_graph_planner_task_units.py#L1900) · [Hardening plan](../plans/2026-12-04-growing-graph-revision-hardening.md)
- Verifier callbacks validate the bound candidate reference. Projection associates the result with its exact producer record and excludes final-audit verdicts from task authority. Run-wide corrections use the bound report, candidate and safe file-state evidence. Final-check recovery separately validates a passing verifier receipt and a failed final-check receipt. The current mixed test covers a final-audit correction, while the final-check lease cases use constructed event histories. Generic unstamped final-check recovery still lacks an accepted-command witness. [Callback](../../src/orchestrator/graph/commands/callbacks.py#L1359) · [Snapshot authority](../../src/orchestrator/graph/projections.py#L1029) · [Correction provenance](../../src/orchestrator/graph/correction_decision.py#L1025) · [Recovery selector](../../src/orchestrator/graph/commands/schedule.py#L504) · [Recovery tests](../../tests/unit/test_graph_final_recovery_snapshots.py#L250)

The prior R3 finding is **resolved as an omission in the review** and **still open as an implementation defect**. I reran the command-fixture reproduction from the bound review after the joined tests. Both patches and the candidate callbacks were accepted, the verifier binding was `['record-old']`, and full event replay matched live state. The probe exited 1 at the assertion that the lease uses the bound candidate's snapshot.

```text
bound=['record-old'] expected=snapshot-89-candidate-shared rejected=snapshot-53-candidate-shared granted=snapshot-53-candidate-shared
```

The command reaches `schedule_tick`. The verifier branch of `_base_snapshot_id_for_node` derives a logical ID from the binding and `_snapshot_id_for_candidate` selects the first matching snapshot across regions. The scheduler writes that value into `lease_granted` and the controller propagates it to `agent_dispatch_requested`. The probe ends at the granted lease, before verifier process execution. This counterexample falls outside the three passing test scenarios. [Scheduler selection](../../src/orchestrator/graph/commands/schedule.py#L478) · [Lookup](../../src/orchestrator/graph/commands/schedule.py#L800) · [Dispatch propagation](../../src/orchestrator/graph_runtime/controller.py#L827)

I also independently substituted `candidate-record-1` for `candidate-1` in the audit report, failed verdict and corrective selector in the stamped audit event fixture. The logical reference selected region `unit` and `snapshot-1`. The record reference returned no region and `missing_rejected_candidate_snapshot:candidate-record-1`. The patch stamper calls the same resolver, which looks up candidates by logical ID. This probe establishes projection/selector behavior for the constructed history. Establishing the same failure on a production reliable-plan route requires an alias report and corrective decision accepted through that route. [Stamped fixture](../../tests/unit/test_graph_final_recovery_snapshots.py#L36) · [Resolver](../../src/orchestrator/graph/semantic_applicability.py#L55) · [Patch stamper](../../src/orchestrator/graph/commands/patches.py#L872)

The verifier invoked the legacy probe from the bound review with this exact command:

```bash
git show e90ccac0d2d52fc51c8bf18ee6b72e7b00cf0dc1:docs/growing-graph-final-review/review.md | awk '/^PYTHONHASHSEED=0/{extract=1; next} extract && /^PY$/{exit} extract' | PYTHONHASHSEED=0 uv run python -
```

### Additional foreground regression evidence

```bash
uv run pytest -q -n 0 tests/unit/test_graph_candidate_identity_collisions.py tests/unit/test_graph_final_recovery_snapshots.py tests/unit/test_graph_planner_task_units.py tests/unit/test_graph_projection_queries.py tests/unit/test_graph_projection_replay_equivalence.py::test_snapshot_authority_binds_the_exact_candidate_record_when_logical_id_is_reused tests/unit/test_graph_task_units.py tests/integration/test_graph_task_unit_resolution_api.py tests/integration/test_graph_progress_retry_ownership.py::test_new_worker_candidate_record_does_not_inherit_reused_logical_id_report
```

Exit 0, `381 passed in 71.02s (0:01:11)`. The bundle checker again exited 0 with `Verified 19 exact candidate files` after this run.

R1, R2, and R3 are satisfied. The review work is complete and the legacy lease-selection defect remains open in the prepared implementation.
