# Additional disposition analysis v1

Criteria v1 acknowledged: SHA-256 d8829dd198d1eec9d958023dfa7287781c5123e53f3268438317638757ac4d97. Read-only production investigation; all probes used disposable/in-memory state. These are findings and proof gaps, not blanket closure claims. Concurrent builder changes mean final validation must bind and rerun against final source digests.

## Mechanical evidence

Commands ran in the implementation worktree, prefixed with `UV_CACHE_DIR=/private/tmp/architecture-recovery-uv-cache`:

1. `uv run pytest -n 0 tests/unit/test_graph_projection_queries.py tests/unit/test_graph_projection_codec.py tests/unit/test_graph_projection_immutability.py tests/integration/test_graph_lifecycle_product_readback.py -k 'historical or codec or immutable or query' -q`: **28 passed, 176 deselected**.
2. `uv run pytest -n 0 tests/unit/test_graph_projection_queries.py tests/unit/test_graph_projection_immutability.py tests/unit/test_graph_runner_boundary_commands.py tests/integration/test_graph_startup_recovery.py tests/integration/test_graph_run_driver.py -k 'historical_reopen or startup or admission_matrix or immutability or projection_queries' -q`: **160 passed, 102 deselected**.
3. `uv run pytest -n 0 tests/unit/test_graph_runner_boundary_commands.py tests/unit/test_graph_projection_replay_equivalence.py -q`: **140 passed**.
4. Public checkpoint probe below: **invalid finalized attempt accepted and round-tripped**. This reproduces a local cache/model admission gap; it does not prove a canonical event producer currently emits that invalid state.

```sh
UV_CACHE_DIR=/private/tmp/architecture-recovery-uv-cache uv run python - <<'PY'
from orchestrator.graph import GraphProjection, projection_to_checkpoint, projection_from_checkpoint
p = GraphProjection.model_validate({'execution': {'attempts_by_execution_id': {
    'exec-invalid': {'execution_id':'exec-invalid', 'node_id':'missing-node',
                     'lease_id':'missing-lease', 'lease_generation':-1,
                     'state':'finalized'}
}}})
r = projection_from_checkpoint(projection_to_checkpoint(p, position=0))
print(r.execution.attempts_by_execution_id['exec-invalid'].model_dump(mode='json', exclude_none=True))
PY
```

Observed state remains finalized, generation -1, missing baseline/staged/final snapshots, no final tree/boundary proof, no completion disposition. Codec checksum and source fingerprint are valid because public writer produced the envelope. Missing identity relationships are a separate concern from missing local phase evidence.

## A01 / STRUCT-05: projection inputs and indirect reads

A current AST scan over `src/orchestrator/**/*.py` counted **440 functions** with a GraphProjection argument and **270** without direct attribute/subscript reads. Scan procedure: parse source; inspect function arguments whose annotation contains GraphProjection; inspect descendant Attribute/Subscript nodes whose base Name is an argument. This is a broader current count than the original 395/244; it includes annotation-containing generic forms and nested function bodies, so no identity-only percentage follows.

Concrete transitive reads falsify identity-only assumptions:

| Consumer | Public query → actual read groups | Contract consequence |
| --- | --- | --- |
| `graph/commands/schedule.py::_downstream_retirable_node_ids` | node_states_view → nodes.runtime.state; edges_view → topology.edges; _is_gap_planner/_is_final_invariant_check → node kind/role/contract facts | Traversal and retirement need state and topology, not just a graph ID. A narrow retirement facts value could be useful only with complete traversal/contract facts. |
| `graph/commands/lifecycle.py::_cancel_active_lease_events` | leases_view → execution.leases; node_states_view → nodes.runtime.state | Cancellation owns both revocation identity/generation and avoiding terminal-node rewrites. Narrowing to lifecycle state alone would lose obligations. |
| `graph_runtime/prompts.py::_gap_analysis_obligations` | edges_view → topology.edges; node_states_view → runtime states; input_bindings_view → topology.input_bindings | Prompt obligations intentionally join dependency edges, target activity, and binding presence. A refactor must preserve all three. |
| `graph/commands/boundary.py::execution_admission` | execution_attempts_view, leases_view, query_run_state and related canonical queries | Acceptance joins actor/node/execution/lease generation, phase, lifecycle and deadline. The tested admission matrix rejects mismatches; a reference-only port cannot preserve behavior. |
| `projection_queries.py::requirements_for_node_view` | topology.input_bindings + input_binding_port_order → records.by_id RequirementRecord | Requirement order and record type are part of actual prompt contract, not identity lookup alone. |
| `projection_queries.py::node_payload_view` | nodes.spec.dispatch_payload, stable spec, runtime facts → thawed owned copy | Caller can mutate returned JSON without mutating immutable graph state; ownership stays in query owner. |
| `projection_queries.py::execution_attempts_view` | execution.attempts_by_execution_id → new dict of immutable values | Broad projection argument presents one narrow query; changing all callers to group storage would violate public storage boundary without a demonstrated benefit. |

Graph continuation is already an example of correct narrowing: `GraphContinuationFacts` → `decide_graph_continuation_request` receives canonical lifecycle/physical facts rather than GraphProjection. It is meaningful because the owner explicitly assembles those facts, and the decision API exposes its exact inputs.

Disposition recommendation: preserve public query-based projection inputs where the full joined state matters. Do not undertake the speculative reference-only redesign. The real improvement is explicit decision facts at identified owner seams (R07/R05), with existing query/replay/immutability tests retained. **Open proof:** this is a representative transitive map, not exhaustive closure of every broad input. If final disposition claims all candidate narrowing assessed, record the selected candidates and why these are the concrete affected contracts; counts alone cannot close A01.

## A02 / STRUCT-06: terminal-node consumers

Mechanical AST exact-set inventory found eleven occurrences of completed/failed/cancelled/retired (order ignored). Their consumer meanings differ:

| File / symbol | Meaning |
| --- | --- |
| `graph/callbacks.py::_TERMINAL_NODE_STATES` | Mutating callback target is closed; read-only callback rules remain separate. |
| `graph/commands/callbacks.py::_apply_record_decision` | Closed node cannot admit a new authority decision. |
| `graph/commands/lifecycle.py::_cancel_active_lease_events` | Revoke lease but preserve an already closed node's outcome. |
| `graph/commands/schedule.py::_downstream_retirable_node_ids` | Stop traversal/retirement across finished or already retired nodes. |
| `graph/commands/schedule.py::_retire_node_events` | Avoid rewriting any existing closed outcome as retired. |
| `graph/projections.py::TERMINAL_GRAPH_NODE_STATES` / task-region summary | Interpret closed nodes when deriving region state; completion success is still separately distinguished. |
| `graph/projections.py::_impossible_input_blockers` | Closed target has no future missing-producer obligation. |
| `graph/projections.py::_dead_required_input_blockers` | Closed target has no future required-input blockage; source death uses a DIFFERENT set failed/cancelled/retired that excludes completed. |
| `graph/projections.py::_suspect_node_blockers` | Closed node's suspect reason no longer blocks future work. |
| `graph_runtime/prompts.py::_gap_analysis_obligations` | Closed successor is excluded from pending classified-gap prompt obligations. |
| `graph/reliable_plan_policy.py::validate_reliable_plan_topology` | Initial patch skeleton dispatchability excludes closed nodes. |

The common mathematical membership is current closure of a node; caller decisions (mutation, blocker, traversal, dispatchability) are not interchangeable. Consolidating identical membership into a node-only closed-state predicate is reasonable if tests independently pin these meanings; do not merge dead-source membership, terminal-run states, or completed-success semantics. Existing tests above cover admission/replay and query immutability, but are not a full eleven-consumer state matrix. **Open proof:** parameterized completed/failed/cancelled/retired plus active/planned cases for mutation admission, cancellation preserving outcomes, blocked-target filtering and gap prompt filtering; regression command should exercise actual owners, not only the proposed predicate.

## A03 / CONTRACT-02: six attempt states

`projection_models.py::ExecutionAttemptValue` is a frozen flat model with six state literals and predominantly optional phase evidence. `commands/boundary.py` owns command authority/identity and actual finalization/witness/recovery checks. `projections.py::_reduce_runner_execution` owns replay transition and duplicate-equivalence checks. `projection_codec.py::projection_from_checkpoint` validates envelope, source fingerprint/checksum, typed grouped state and critical indexes, but not attempt phase-local evidence.

| State | Canonical transition / minimum evidence to inventory |
| --- | --- |
| baseline_captured | RunnerBaselineRecordedPayload validates baseline snapshot/ref/commit/tree and boundary hash; budget facts derive started/deadline from event timestamp. Prior cache-root legacy formats are supported. |
| submission_staged | Requires existing baseline identity, generation, permitted baseline state; stage records idempotency key, canonical payload hash/ref or supported legacy payload, staged snapshot/ref/commit/tree/boundary, callback base/position and close obligations. Exact duplicates compare retained identity and phase evidence. |
| completion_witnessed | Requires submission_staged identity, matching staged snapshot/tree/boundary and physical completion witness; retained final snapshot/ref/commit/tree/boundary and runner-return evidence. |
| recovery_requested | Requires compatible prior baseline/staged/witness state, matching baseline identity and recovery request ID/reason/scope/paths, selected restore snapshot and authorized cache roots. |
| recovered | Requires recovery_requested and matching recovery ID, node/lease/generation, baseline, requested paths/scope, restoration accounting and recomputed recovery proof hash. Completion disposition includes supported legacy fallback. |
| finalized | Requires staged or witnessed predecessor (legacy staged finalization intentionally supported by reducer), compatible node/lease/generation, staged boundary equality and final snapshot/tree/boundary. New command flow demands witness according to current supported contract. |

Mechanical admission matrix, witness-idempotency, stage/replay and recovery tests passed. Nonetheless public checkpoint probe above demonstrates invalid shape admitted. Fix **local** phase evidence and numeric generation constraints with explicitly preserved legacy carriers; do not redesign persisted event model into incompatible union merely to express types. Preserve documented pre-cache-authority and legacy payload/finalization replay, and avoid adding foreign-key relationship scans to the intentionally bounded codec without necessity.

Builder was notified of the counterexample. **Open acceptance:** red case at public checkpoint boundary, correct rejection/fallback-to-event-replay, valid six-phase checkpoint round-trips including legacy cases, canonical command rejection cases, every-split replay, and final validation source binding. Relationships such as missing node/lease must be separately assessed against bounded critical-invariant policy; absence of phase proof is already a concrete local defect.

## A04 / LIFE-04: historical reopen compatibility

`graph_runtime/lifecycle_view.py` loads RunModel status/pause_reason only when history absent or canonical state failed. For failed state and historical graph_operator_reopen it substitutes: "Historical reopen marker was not accepted; send a new operator resume request". It does not change canonical failed state or grant execution authority. Current resume authority comes from identified operator signals. When historical activity exists but canonical graph history is missing, public state is blocked with no actions and repair message regardless of marker.

Existing disposable integration proofs actually executed in commands 1–2:

- `test_historical_active_row_without_graph_history_requires_operator_repair`: real ASGI GET returns blocked; lifecycle has no actions; start raises InvalidTransitionError.
- `test_historical_reopen_marker_does_not_authorize_failed_graph`: driver does not use stale row marker as resume authorization.
- Startup recovery cases retain canonical active state among stale rows and isolate invalid history.

Disposition recommendation: retain this historical display compatibility until a supported-history cutoff is explicitly chosen. D1 removal does not erase graph historical marker semantics; D10 controls git retention, not this display. Retention is behavior preserving and can be supported mechanically without owner-approved deferral. **Open proof:** paired failed canonical histories with/without row marker through real GET list/detail must pin identical status/actions and expected differing last_error, then operator resume/restart proves only accepted signal grants continuation. Existing tests cover nonauthorization/missing-history but not the exact marker-specific failed readback text pair. No production compatibility removal is justified yet.
