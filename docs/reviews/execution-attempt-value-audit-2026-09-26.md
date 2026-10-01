# ExecutionAttemptValue field audit — 2026-09-26

The model contains useful execution evidence, plus identifiable duplication and audit-only projection data. Its flat shape is the main design problem: 81 fields, 55 nullable, combine six lifecycle phases, a recovery workflow, continuation resolution, and rejection history. The code does not justify calling most fields unused. It also does not justify treating the current 81-field representation as minimal or easy to reason about. Authorship cannot be inferred from these findings.

This review inspected declarations, event reducers, command handlers, runtime readers, API readback, and tests. A source-wide AST scan located attribute, keyed, and `.get()` reads; exact text searches checked the fields without readers. Generic serialization/checkpointing is not counted as a direct behavioral reader. No production code was changed.

## Agreed design decisions

These decisions update the original review recommendation. They describe the target design, not changes already implemented in production code.

- **Derive tree SHAs when needed.** Keep snapshot/commit references. The Git boundary resolves the tree SHA from the commit object for content comparisons. Remove independent `baseline_tree_sha`, `staged_tree_sha`, `final_tree_sha`, and `continuation_tree_sha` copies from the attempt. A separately persisted tree-SHA cache is outside the agreed scope.
- **Consolidate and rename tool-cache observations.** Use `observed_tool_cache_roots` within each referenced boundary observation. Remove phase-prefixed root collections and the maintained aggregate from the attempt. Preserve the path/kind and the boundary at which each observation was made. These are tool directories such as `.pytest_cache` and `node_modules`, not separate run/step working roots. Derive needed authorized unions from those observations and the authority policy.
- **Expose public phase types.** Use distinct phase models with required references and narrow operation signatures. A union serves lookups where the phase is unknown. The transition owner selects the next variant from the operation and accepted facts.
- **Remove obsolete compatibility formats.** No database occurrence of inline-payload runs was established. The owner allows discarding incompatible development runs, so the target does not need legacy inline-payload adapters. Retained runs still require correct replay and recovery.

Acceptance must prove that different commits with identical trees compare equal in content, changed trees compare unequal, and missing commit objects yield explicit errors. Tool-cache checks must cover a root appearing between phases and preserve authority semantics without duplicate attempt fields. The inventory below remains a record of the existing source.

## Useful evidence

Baseline, staged, and final filesystem evidence describe different moments. Recovery derives permitted restore paths from the baseline, staged candidate, final observation, and cache authority. Finalization compares the staged candidate with the actual completion boundary. A snapshot ID, Git ref and commit SHA identify the owned snapshot. A tree SHA identifies captured content independently of commit metadata, but it can be resolved from the commit object. The agreed design preserves owned-ref/commit checks and content comparisons while removing separately maintained tree-SHA copies from the attempt.

Useful consumers include [recovery path derivation](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1806), [owned baseline verification before restoration](/Users/peter/code/task-world/src/orchestrator/graph_runtime/runner_recovery.py:133), [staged artifact integrity verification](/Users/peter/code/task-world/src/orchestrator/graph_runtime/completion.py:371), and [durable close deadline enforcement](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1936).

Execution deadlines, staged watchdog deadlines, and close deadlines serve different obligations. Requested recovery and an accepted retry are also different facts. A reader count alone cannot establish that these should be collapsed.

## Four fields without direct production readers

- `execution_started_at`: recorded from the baseline event timestamp when an execution budget exists. Runtime supervision uses the deadline. The start can be recovered from history or, for this representation, the stored deadline and budget.
- `baseline_cache_status_evidence`: validated from the canonical baseline event and copied into the projection, but no production reader of the projected copy was found.
- `recovery_authorized_cache_roots`: persisted as authority evidence. Production command logic instead derives authorized roots from the phase observations through the authority-aware union helper.
- `recovery_cache_status_evidence`: copied from recovery events, with no production reader of the projected copy found.

Tests explicitly preserve these values, especially cache authority evidence across SQL replay/checkpoints. They are therefore candidates for removal from the execution projection or relocation into an audit view, not proof that the corresponding durable event evidence is disposable. The three cache fields may have audit value even though the current runtime/API does not read them directly. See [authority derivation](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:319), [baseline projection writes](/Users/peter/code/task-world/src/orchestrator/graph/projections.py:2769), [recovery projection writes](/Users/peter/code/task-world/src/orchestrator/graph/projections.py:3085), and [durability assertions](/Users/peter/code/task-world/tests/integration/test_cache_authority_recovery_durability.py:472).

## Duplication and compatibility

- For modern referenced payloads, `payload_hash` duplicates `payload_ref.content_hash` and `payload_size_bytes` duplicates `payload_ref.size_bytes`. Admission explicitly requires equality. These values are used today, but one typed payload identity can supply them without storing independent copies. Legacy inline payloads are an obsolete format to remove after any affected development runs are discarded. See [reference schema](/Users/peter/code/task-world/src/orchestrator/graph/models.py:706), [equality checks](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:574), and [legacy resolution](/Users/peter/code/task-world/src/orchestrator/graph_runtime/completion.py:372).
- `cache_roots` is a materialized aggregate of phase roots and is read by legacy replay fallback. Current reducers continue populating it for modern attempts. The agreed target consolidates phase observations into referenced boundary evidence under observed_tool_cache_roots and derives any needed authorized union. Historical fallback code can be removed with incompatible development histories. See [union helper](/Users/peter/code/task-world/src/orchestrator/graph/projections.py:2504), [legacy fallback](/Users/peter/code/task-world/src/orchestrator/graph/projections.py:2993), and [finalized update](/Users/peter/code/task-world/src/orchestrator/graph/projections.py:3233).
- `payload` is explicitly retained for old inline submissions. It has a real legacy reader; it is not dead data. The fallback exists in code, but no database occurrence was established. Under the owner’s retention policy, remove that alternative instead of preserving a compatibility adapter.
- `completion_disposition` repeats the lifecycle for staged, witnessed, and finalized states. Recovered attempts need a meaningful outcome distinction. Represent that outcome in the recovered/finalized variant or derive the public label; do not permit arbitrary combinations of the two fields. See [phase assignments](/Users/peter/code/task-world/src/orchestrator/graph/projections.py:2871) and [runner-facing acknowledgement](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:4261).

## Representation proof

Using the public `GraphProjection.model_validate` and `execution_attempts_view` APIs, all three of these attempts were accepted with identity fields only:

1. `state=finalized`, with no payload reference, final snapshot, or final tree.
2. `state=submission_staged`, with no staged payload or candidate.
3. `state=baseline_captured` combined with `completion_disposition=finalized_accepted`.

This is a type-level invariant gap, not evidence that normal production commands can create these states. Command acceptance and replay checks impose additional rules. The model itself only validates individual fields, freezing, and decoding. Many reducer updates use `model_copy(update=...)`, which also requires explicit invariant care.

## Recommended shape

Expose distinct public phase types with required references to immutable evidence. Reuse a small identity model. Domain operations accept only eligible phase types, and the single transition owner checks current state and evidence before accepting a transition. Generic lookups return the union and narrow it at the owning boundary.

The attempt references boundary observations that contain `observed_tool_cache_roots`; it does not carry baseline/staged/final/recovery root collections or an independently maintained aggregate. Snapshot references provide commit identity. Resolve tree SHAs from those commit objects at the Git boundary when needed, then pass the resolved values to pure content-comparison logic. Do not require agents or later phases to reproduce earlier facts.

Derive repeated payload identity through the artifact reference and remove obsolete inline-payload compatibility after affected development runs are discarded. Separate immutable evidence from the operational view. A cosmetic grouping of the same optional fields does not establish the required contracts.

Before accepting a refactor, prove replay for retained runs, checkpoint rebuild, idempotency, restart recovery, selective restore/cache authority, payload integrity, and projection immutability, plus the agreed derivation/observation criteria above. No removal experiment or full refactor acceptance suite was performed for this analysis.

## Inventory

The following table accounts for all 81 declared fields. Readers are representative uses of the projected attempt, not a claim that each current storage location is optimal. A read used for idempotency or public diagnostics still counts as a real use. The four no-reader fields remain serialized generically in checkpoints.

| Concern | Fields |
| --- | ---: |
| Identity and lifecycle | 5 |
| Execution/close timing and return evidence | 10 |
| Baseline and cache authority | 12 |
| Staged callback and candidate evidence | 19 |
| Completion disposition | 1 |
| Recovery and retry evidence | 18 |
| Final boundary evidence | 8 |
| Continuation resolution | 7 |
| Decision answer rejection history | 1 |

| Field | Concern | Representative production reader / qualification |
| --- | --- | --- |
| `execution_id` | Identity and lifecycle | [src/orchestrator/graph/commands/boundary.py:1129](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1129) |
| `state` | Identity and lifecycle | [src/orchestrator/graph/commands/boundary.py:132](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:132) |
| `node_id` | Identity and lifecycle | [src/orchestrator/graph/commands/boundary.py:122](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:122) |
| `lease_id` | Identity and lifecycle | [src/orchestrator/graph/commands/boundary.py:123](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:123) |
| `lease_generation` | Identity and lifecycle | [src/orchestrator/graph/commands/boundary.py:124](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:124) |
| `execution_started_at` | Execution/close timing and return evidence | No direct production reader found; audit/derivation candidate. |
| `execution_deadline_at` | Execution/close timing and return evidence | [src/orchestrator/graph/commands/boundary.py:197](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:197) |
| `execution_budget_seconds` | Execution/close timing and return evidence | [src/orchestrator/graph/commands/boundary.py:371](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:371) |
| `execution_budget_exhausted_at` | Execution/close timing and return evidence | [src/orchestrator/graph/commands/boundary.py:196](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:196) |
| `lease_base_snapshot_id` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:365](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:365) |
| `baseline_snapshot_id` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:366](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:366) |
| `baseline_snapshot_ref` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:367](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:367) |
| `baseline_commit_sha` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:368](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:368) |
| `baseline_tree_sha` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:369](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:369) |
| `baseline_boundary_hash` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:370](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:370) |
| `baseline_entries` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:372](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:372) |
| `cache_authority_hash` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:608](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:608) |
| `cache_roots` | Baseline and cache authority | [src/orchestrator/graph/projections.py:2993](/Users/peter/code/task-world/src/orchestrator/graph/projections.py:2993) — historical replay fallback. |
| `legacy_cache_root_paths` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:1814](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1814) |
| `baseline_cache_roots` | Baseline and cache authority | [src/orchestrator/graph/commands/boundary.py:326](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:326) |
| `baseline_cache_status_evidence` | Baseline and cache authority | No direct production reader found; audit/derivation candidate. |
| `idempotency_key` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:593](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:593) |
| `payload` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:1074](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1074) — legacy inline-payload fallback. |
| `payload_ref` | Staged callback and candidate evidence | [src/orchestrator/graph_runtime/completion.py:372](/Users/peter/code/task-world/src/orchestrator/graph_runtime/completion.py:372) |
| `payload_hash` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:594](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:594) — used, but duplicates referenced payload identity for modern attempts. |
| `payload_size_bytes` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:605](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:605) — used, but duplicates referenced payload identity for modern attempts. |
| `staged_snapshot_id` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:597](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:597) |
| `staged_snapshot_ref` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:598](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:598) |
| `staged_commit_sha` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:599](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:599) |
| `staged_tree_sha` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:600](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:600) |
| `staged_boundary_hash` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:595](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:595) |
| `staged_boundary_entries` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:596](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:596) |
| `staged_cache_roots` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:327](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:327) |
| `staged_cache_status_evidence` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:607](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:607) |
| `validation_witness` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:609](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:609) |
| `observed_graph_position` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:601](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:601) |
| `callback_base_snapshot_id` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:1177](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1177) |
| `is_mutating` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:602](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:602) |
| `complete_node` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:603](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:603) |
| `new_state` | Staged callback and candidate evidence | [src/orchestrator/graph/commands/boundary.py:604](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:604) |
| `completion_disposition` | Completion disposition | [src/orchestrator/graph_runtime/dispatch.py:998](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:998) — partly overlaps state; recovery outcome is meaningful. |
| `staged_at` | Execution/close timing and return evidence | [src/orchestrator/graph/projection_queries.py:667](/Users/peter/code/task-world/src/orchestrator/graph/projection_queries.py:667) |
| `staged_watchdog_deadline_at` | Execution/close timing and return evidence | [src/orchestrator/graph/projection_queries.py:665](/Users/peter/code/task-world/src/orchestrator/graph/projection_queries.py:665) |
| `close_request_id` | Execution/close timing and return evidence | [src/orchestrator/graph/commands/boundary.py:1670](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1670) |
| `close_deadline_at` | Execution/close timing and return evidence | [src/orchestrator/graph_runtime/dispatch.py:1948](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1948) |
| `close_timeout_seconds` | Execution/close timing and return evidence | [src/orchestrator/graph_runtime/dispatch.py:1959](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1959) |
| `runner_return_kind` | Execution/close timing and return evidence | [src/orchestrator/graph/commands/boundary.py:1112](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1112) |
| `recovery_id` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1858](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1858) |
| `recovery_reason` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1859](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1859) |
| `recovery_error_detail` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1860](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1860) |
| `recovery_first_error_detail` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1861](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1861) |
| `recovery_max_attempts` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1862](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1862) |
| `retry_after_recovery` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1863](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1863) |
| `retry_scheduled` | Recovery and retry evidence | [src/orchestrator/graph_runtime/dispatch.py:999](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:999) |
| `recovery_snapshot_id` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1867](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1867) |
| `recovery_snapshot_ref` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1868](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1868) |
| `recovery_commit_sha` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1869](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1869) |
| `recovery_scope` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1874](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1874) |
| `recovery_paths` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1873](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1873) |
| `recovery_proof_hash` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1958](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1958) |
| `restored_paths` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1956](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1956) |
| `removed_paths` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:1957](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1957) |
| `final_snapshot_id` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:1042](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1042) |
| `final_snapshot_ref` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:1043](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1043) |
| `final_commit_sha` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:1044](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1044) |
| `final_tree_sha` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:1045](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1045) |
| `final_boundary_hash` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:1046](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1046) |
| `final_boundary_entries` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:1047](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1047) |
| `final_cache_roots` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:328](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:328) |
| `final_cache_status_evidence` | Final boundary evidence | [src/orchestrator/graph/commands/boundary.py:1049](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:1049) |
| `recovery_observed_cache_roots` | Recovery and retry evidence | [src/orchestrator/graph/commands/boundary.py:329](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:329) |
| `recovery_authorized_cache_roots` | Recovery and retry evidence | No direct production reader found; audit/derivation candidate. |
| `recovery_cache_status_evidence` | Recovery and retry evidence | No direct production reader found; audit/derivation candidate. |
| `continuation_resolution_id` | Continuation resolution | [src/orchestrator/graph/commands/boundary.py:2450](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:2450) |
| `continuation_resolution_status` | Continuation resolution | [src/orchestrator/graph/commands/boundary.py:2536](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:2536) |
| `continuation_snapshot_selection` | Continuation resolution | [src/orchestrator/graph/commands/boundary.py:2453](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:2453) |
| `continuation_snapshot_id` | Continuation resolution | [src/orchestrator/graph/commands/boundary.py:2526](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:2526) |
| `continuation_snapshot_ref` | Continuation resolution | [src/orchestrator/graph/commands/boundary.py:2527](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:2527) |
| `continuation_commit_sha` | Continuation resolution | [src/orchestrator/graph/commands/boundary.py:2528](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:2528) |
| `continuation_tree_sha` | Continuation resolution | [src/orchestrator/graph/commands/boundary.py:2529](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:2529) |
| `decision_answer_rejections` | Decision answer rejection history | [src/orchestrator/graph/commands/boundary.py:488](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py:488) |
