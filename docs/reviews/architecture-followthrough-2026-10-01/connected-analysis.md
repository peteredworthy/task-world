# Connected graph semantics, narrow references, and review confidence

This is the read-only F08/F09/R10 follow-through. The inventory is bound to the
capture time and SHA-256 manifest in [object-flow.json](evidence/connected/object-flow.json).
Eighteen relevant source files are preserved in
[source-snapshot.json.gz](evidence/connected/source-snapshot.json.gz), because
implementation is proceeding concurrently in this worktree. Inventory counts
match the recovery baseline; subsequent fixes can change them. No production
code, live database, or paid model was changed or invoked by this analysis.

## F08: the connected behavior that the predicates protect

The graph has several kinds of progress. A worker producing a candidate is not
the same event as a verifier accepting that candidate; neither guarantees that
the final accepted tree has been committed. Conversely, a completed producer
is exactly the normal place a downstream consumer gets its input. Treating
all terminal states as unusable input sources would prevent ordinary progress.

| Boundary | Actual question | Concrete consequence |
| --- | --- | --- |
| Run lifecycle | May the graph accept more execution work? | The scheduler requires `active`. `completed`, `failed`, and `cancelled` prevent ordinary scheduling; an explicit operator recovery of a failed run is a separately admitted lifecycle transition. |
| Node state | Is this particular piece of graph work eligible to run? | Readiness evaluates `planned`/`blocked`; grants consume `ready`; an already completed worker is not scheduled again merely because its consumer is blocked. A successor/retry has its own execution identity. |
| Execution attempt | Has one process's submitted work safely become an accepted result? | `submission_staged` only records a durable proposal. `completion_witnessed` additionally establishes runner completion and the final workspace boundary. `finalized` publishes the accepted effects. A staged result is not yet an output a verifier may consume. |
| Lease | Does this callback still have authority? | Exact execution, snapshot, generation, lease state, and replacement work matter. A late expired callback can be accepted if uncontested; a revoked or replaced lease cannot publish a competing result. |
| Output record | Is there an accepted fact with the right producer, port, type, and provenance? | A node named completed does not conjure a candidate. Candidate/file-state citations, verifier candidate ownership, declared output contracts, and required completion ports are checked before acceptance. |
| Input binding / edge | Does this consumer receive that particular accepted fact? | Only the matching edge routes it. Producer selection, output port, accepted-record selector, cardinality, and rebinding policy all matter. A passed report for a different candidate or wrong selector does not satisfy this input. |
| Task / final gate | Has required work actually been accepted? | A terminal failed node is not equivalent to an accepted task. Final invariants still check task acceptance, fulfillment outputs, current evidence, and pending effects. |
| Public run status | Is the accepted graph result finalized for the user? | Kernel `completed` appears as `finalizing` until a valid accepted-tree commit receipt exists, or `finalization_failed` if that operation failed. Public `completed` means the receipt is present. |

```mermaid
flowchart LR
  W[Worker execution] --> S[Durable staged submission]
  S --> C[Completion and workspace witnessed]
  C --> O[Accepted candidate and file-state records]
  O --> B[Matching edge binds candidate_under_test]
  B --> V[Verifier readiness and lease]
  V --> R[Accepted verification report for exact candidate]
  R --> T[Task acceptance and final invariants]
  T --> G[Graph completed]
  G --> F[Accepted-tree commit receipt]
  F --> P[Public completed]
```

This is an important sequence, but not the universal topology: decision gates
and controller nodes have their own paths. External callbacks without a managed
runner baseline use callback admission directly. The managed runner path refuses
to use that direct callback route to bypass its finalization boundary.

Source owners at capture: `graph/scheduler.py:143`, `graph/callbacks.py:66`,
`graph/commands/callbacks.py:166`, `graph/commands/callbacks.py:1904`,
`graph/commands/schedule.py:832`, `graph_runtime/completion.py:126`,
`graph_runtime/lifecycle_view.py:109`, and `graph/projections.py:3980`.

### Concrete combinations, including retries and late evidence

1. **Completed producer plus bound candidate:** the verifier may become ready.
   **Completed producer without a matching bound candidate:** it waits for the
   missing required input. Completion alone does not satisfy an input-binding
   edge. A `state_dependency` edge has a different meaning: it waits for the
   producer to reach completed and does not require an output-record binding.
2. **Bound candidate plus failed producer:** ordinary consumers are blocked by
   `upstream_failed`, even though the first input-presence check passed. Failure
   recovery/oversight consumers and designated failure inputs have explicit
   exceptions. This prevents ordinary progress using failure evidence as though
   it were successful work while still enabling recovery work.
3. **Bound decision output plus gate approval missing:** the consumer remains
   blocked. Having a port binding does not confer approval/authority. The
   scheduler separately checks the gate/authority decision.
4. **Uncontested lease expiry plus late valid candidate:** the expiry marks the
   node failed, but a matching late callback can still be admitted, complete the
   producer, bind the candidate, and release the consumer. **The same expiry plus
   a replacement active lease:** the old callback is stale and cannot bind a
   candidate or start the verifier.
5. **Already accepted callback retried after lease release:** identical payload
   returns its previous result. A different payload conflicts. That ordering is
   deliberate: idempotent replay must remain possible after the execution has
   ceased to be eligible for fresh mutation. A prior rejection does not reserve
   the idempotency key and poison a corrected retry.
6. **New worker incarnation plus later receipt from old work:** current task and
   verification ownership use producing work position and exact record/lease
   provenance, not receipt order or the largest attempt number. Historical
   records remain inspectable; they must not replace the current owner. This is
   checked by the selected API retry-ownership tests.
7. **Accepted replacement record plus an existing input:** replacement is
   policy-specific, not a global invalidation rule. `bind_first` and
   `never_rebind` retain the first record, `bind_latest` selects the incoming
   latest record, `bind_all` accumulates IDs, and `rebind_on_superseding` requires
   an explicit supersedes relationship. A newer accepted fact does not rewrite
   every consumer's historical inputs. Patch admission also rejects a new edge
   into a target that has already started.
8. **All graph output accepted plus pending snapshot cleanup:** run completion
   remains blocked. This is why a final-gate or node-terminal test is weaker
   than the cross-protocol completion check.

The useful invariant is that the *selected candidate, its verification evidence,
consumer binding, and final accepted tree agree*. It is not that every related
object has the same status string. Retiring a node also does not delete historical
accepted records. The sampled code does not imply a universal “invalidate all
outputs on retry” operation; freshness and supersession have specific owners.

The three new combination probes in [probe-connections.json](evidence/connected/probe-connections.json)
use public `apply_command`, actual temporary SQLite `GraphEventStore` append,
and a fresh-session projection load:

| Probe | Callback | Persisted producer / consumer | Bound candidate / consumer granted |
| --- | --- | --- | --- |
| Ordinary completion | accepted | completed / leased | candidate-1 / yes |
| Uncontested expired lease | accepted_late_expired_lease | completed / leased | candidate-1 / yes |
| Expired lease with replacement active execution | rejected_stale: lease expired and redispatched | running / planned | none / no |

These probes connect callback admission to downstream scheduling and durable
readback in one scenario. Their topology and prior lease facts are seeded test
history. They do not prove that arbitrary initial histories are reachable from a
compiled routine, or prove HTTP/managed-runner/model behavior. The existing
cross-protocol tests add actual scripted-runner and disposable Git/SQLite proof
for pending cleanup and refusal to finalize an unwitnessed staged result.

[Selected tests](evidence/connected/selected-tests.log): **183 passed, 219
deselected**, including callback admission, scheduling, command guards,
API retry ownership, and cross-protocol completion. This is fresh bounded
regression evidence, not exhaustive state-space coverage. No new functional
inconsistency was demonstrated by these probes. Identical full node-terminal
sets remain repetition that could drift; operation-specific subsets should not
be merged just because they share words.

A useful improvement would be an explicit behavioral matrix named by question
(`eligible for work`, `usable accepted input`, `admissible late evidence`,
`complete for the user`), with cross-boundary cases when a new state is added.
The evidence does not justify a universal `is_terminal` refactor.

## F09: how much could narrow references actually improve?

The initial count describes parameter sites, not distinct refactoring
opportunities. The current capture gives:

| Exact annotation | Parameters | Functions | Source files with those parameters | Direct import sites / files |
| --- | ---: | ---: | ---: | ---: |
| `Run` | 22 | 22 | 10 | 14 / 14 |
| `RunModel` | 2 | 2 | 1 | 18 / 17 |
| `GraphProjection` | 400 | 398 | 37 | 47 / 47 |
| `ExecutionAttemptValue` | 2 | 2 | 1 | 2 / 2 |

Import counts include direct syntax imports, including re-exports/type-only
imports; they are not a runtime module-load benchmark or resolved call graph.
For projections, 244 parameter sites have no direct attribute read and 296
forward the object; the sets overlap. Public projection queries deliberately
hide physical storage, so such callers can still depend on substantial graph
state. **Zero of the 400 sites has been demonstrated to need only an identity.**
Replacing them with IDs would require recovering graph state downstream or
threading another context; it would not remove the graph's required information.
`ExecutionAttemptValue`'s two consumers need supervision state and timestamps,
not merely an execution ID. `RunModel`'s main conversion needs the actual row.

### One small, real opportunity: artifact routing

Manual transitive tracing, beyond attribute counts, establishes a closed slice:

- `ArtifactStoreResolver.for_run → ArtifactRootResolver.root_for → _repo_path_for`
  needs only **run ID, repository name, and optional worktree path**.
- `ProjectArtifactGarbageCollector.collect_after_delete` routes through the
  same root resolver and then `ArtifactGarbageCollector.collect_after_delete`.
  Its nested retention probe needs only **repository name and excluded run ID**.
- The routing contract includes fallback to the repository when the worktree is
  absent and a special CAS location when the run executes in the main checkout.
  A lone run ID or worktree path would lose this behavior.

A dedicated three-field routing value could replace **four of 22 exact `Run`
parameter sites (18.2%)**, all in `artifacts/resolution.py`. Completing the typed
GC boundary would also change **two existing `Any` parameter declarations**:
one concrete implementation and its coordinator protocol. Those are six
signature declarations, five actual functions, not six separate live consumers.
There are **eight call sites across four files** in the traced slice: four inside
the resolution module and four external entries (artifact GET, driver run,
driver quiescence, workflow deletion). Changing the concrete GC signature adds a
fifth implementation file to the edit scope. Only **one `state.Run` import** can
be removed by this slice; driver/API/workflow still use broader Run state.
A new routing value/export and construction at callers are added costs.

`_get_merge_disposition` is a separate fifth narrow `Run` site: it needs ID and
worktree path. It has two call sites, both in the runs router. Those surrounding
operations still require broader Run data, so narrowing it is signature clarity,
not a demonstrated reduction in hydration. `_graph_run_to_response`, the lone
direct `id`-only site in the original inventory, forwards to a presenter using
many other fields and is **not** an ID-only opportunity.

### Runtime and hydration: separate the proposals

| Proposal | Demonstrated / bounded consequence |
| --- | --- |
| Change resolver signatures and construct a routing value from an already loaded Run | Removes four broad parameter dependencies and one import. **Zero SQL calls and zero Run hydrations removed.** Adds construction of the smaller value unless a structural protocol is used. No measured speedup. |
| Also provide a narrow repository read for artifact GET | One current `repo.get` result is used only for routing. Could select 3 of the RunModel's 40 columns and avoid constructing the 44-field Run model. Still requires the existence/operational-visibility check, authorized artifact-reference read, CAS integrity verification, and filesystem work. Query count is not automatically reduced. |
| Also provide a narrow repository read for workflow deletion | The pre-delete read is used afterward only for GC routing. Could similarly narrow that read, preserving pre-delete identity and all tombstone/authorization/retention behavior. This does not eliminate independent validation inside deletion. |
| Narrow driver run/quiescence inputs | Not justified: those callers also need runner/config/worktree/routine information. Full Run hydration remains necessary for their current contract. |
| Replace GraphProjection with a graph ID throughout | No demonstrated benefit. It risks adding hidden loads or reconstructing facts that public queries currently receive explicitly. |

Selecting 3 rather than 40 columns is a **potential 92.5% reduction in column
count for those two reads**, not a 92.5% memory/latency improvement. JSON field
sizes, filesystem checks, artifact blob verification, and actual production
request frequency remain unmeasured. The returned Run is already a Pydantic
value; there is no demonstrated lazy ORM navigation or N+1 relationship load to
eliminate. Repository hydration deliberately leaves historical steps empty.

A subsequent [local read microbenchmark](evidence/connected/benchmark-routing-read.json)
compares the current repository read with the proposed three-column query using
the same operational-visibility predicate, real temporary SQLite, fresh sessions,
and a three-field Pydantic routing value on both paths. Both queries are built
inside the timed operation. After 20 warmups, 200 interleaved samples per path
gave these medians:

| Embedded routine fixture | Current full read | Proposed narrow read | Difference |
| --- | ---: | ---: | ---: |
| Simple, 261 bytes of JSON | 2.19 ms | 2.00 ms | 0.19 ms / 8.6% |
| Complete, 1,722 bytes of JSON | 1.77 ms | 1.64 ms | 0.12 ms / 7.1% |

These are small local read-stage differences, not endpoint improvements. Other
builders/tests were active; the simple fixture's narrow-read p95 was worse
(5.41 vs 4.58 ms), so there is no demonstrated tail-latency win. This measurement
does not include HTTP, authorization, filesystem/Git lookup, or artifact hash
verification. The query change is **not implemented**. Signature-only changes
still save zero queries and zero hydrations. The reproducible probe is
[benchmark_routing_read.py](evidence/connected/benchmark_routing_read.py).

Practical judgment: a small artifact-routing contract is defensible if that
boundary is already being changed. On the current evidence it is a modest
maintainability improvement, with an optional bounded-read follow-up at two
entry points. It is not an architectural performance rescue and does not justify
hundreds of projection-signature edits. F01's graph read-model correction solves
a different problem: a misleading hydration contract, not object size.

## R10: what does a short findings list say about the architecture?

**Nine findings do not measure architectural strength.** The count depends on
how findings were grouped and where the review looked. A one-line symptom can
expose a large contract failure: the original F01 readers disagreed about actual
graph work, F02 rename broke prompt binding, F03 accepted colliding task-region
identities, and F06 assumed a process-exit postcondition. These are consequential
boundary errors even if their repair is localized.

There is positive evidence for the architecture: explicit graph command owners,
event-backed lifecycle, immutable replayable projections, exact lease/candidate
provenance, staged completion, and guarded accepted-tree finalization. The fresh
combination probes exercise those boundaries successfully. The older recovery
also found some supposed duplicate/ghost paths to be intentional compatibility
or operation-specific behavior; leaving them intact is a justified result.

There is equally strong evidence against treating the review as exhaustive.
Static AST reachability misses instance dispatch, aliases, reflection, dynamic
registration, and runtime configuration; parameter attributes do not expose
transitive needs. Selected tests cover selected combinations. This follow-through
has not exhaustively explored arbitrary dynamic graph patches, all recovery
interleavings, accepted-record selectors against every rebinding policy,
checkpoint/late-callback interleavings, all runner transports, UI rendering,
large-history performance, paid-model reliability, or operational histories.
The new probes explicitly seed prior state; they do not prove universal
reachability or all legal state transitions.

The appropriate conclusion is that the central graph design has several strong,
testable ownership boundaries, with real residual integration weaknesses.
Confidence should increase when an independently observed discrepancy is repaired
and validated through the user's actual read/dispatch path, not because the
report is short or the repository has many tests. The F01–F07 product proofs and
final gate in the parent ledger are therefore more informative than the number
of findings. This analysis recommends no broad refactor on the basis of F08/F09.

## Reproduction

From this worktree, with the environment specified by the task:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline python docs/reviews/architecture-followthrough-2026-10-01/evidence/connected/probe_connections.py
```

`build_metrics.py` regenerates the inventory and overwrites the capture; preserve
an earlier capture before rerunning it. `source-snapshot.json.gz` is a gzip JSON
map of relative source filename to captured text. The selected-test log records
the result; the test selection was the six files listed below with
`-k 'callback or readiness or gate or retry or lease or required_input or cleanup or staged_output or superseded or current_'`:

- `tests/unit/test_callbacks.py`
- `tests/unit/test_scheduler.py`
- `tests/unit/test_graph_task_work_ownership.py`
- `tests/unit/test_graph_commands.py`
- `tests/integration/test_graph_cross_protocol_invariants.py`
- `tests/integration/test_graph_progress_retry_ownership.py`

Tests ran in the foreground with `-n 0 --run-slow --timeout=120`. No mocking was
introduced. These selected tests are not the parent task's final merge gate.
