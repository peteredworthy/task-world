# Deeper architecture recovery — 1 October 2026

The first pass was too focused on local inconsistencies. Its short findings list
was not evidence that the architecture was strong. This pass finds a more
consequential pattern: **the graph records dependencies explicitly, but important
execution rules still depend on information outside those edges and outside the
nominal typed contracts.** A change can preserve a node's schema and local tests
while changing what another node may do, what instructions survive persistence,
or which recovery process takes over.

Three current behavior problems and one historically demonstrated change hazard
deserve priority over the earlier cleanup and narrow-reference opportunities:

| Priority | Finding | Concrete consequence | Scope |
| --- | --- | --- | --- |
| 1 | D01 — Artifact content can become undeclared graph authority | Adding `batches` to an unrelated accepted artifact blocks an independent worker; representing the same plan by an artifact reference changes admission. | STABILITY BLOCKER |
| 2 | D02 — Accepted schema and persisted execution contract can diverge | A compiler-supported instruction field survives the canonical event but disappears from the stored projection and rendered worker prompt. | STABILITY BLOCKER |
| 3 | D03 — Failure meaning depends on which layer catches it | A missing bound Agent consumes three dispatch attempts and becomes a retryable runtime-death failure even though no runner started. | STABILITY BLOCKER |
| 4 | D04 — Graph position is not the complete concurrency boundary | A queued stop can change authority without changing the graph head; a new command must preserve additional transaction-time guards. | LATENT RISK; known examples repaired |

These are findings about **safe modification**, not an argument to replace the
graph engine. The existing pure command kernel, immutable projections, durable
outbox, exact execution identities, and finalization receipts are useful
foundations. Their contracts need to survive the complete path between owners.

## Scope and evidence

Analysis uses the attached `architecture-recovery-followthrough` worktree at
base `4dc9a8e241c5d3001e23210d4079ffa34fdd65bc`, including the earlier uncommitted
F01–F04/F06/F07 fixes. Those fixes had already passed their recorded gates.
This pass changes analysis artifacts only. It does not change application code,
tests, live databases, or run paid models.

The refreshed [structural index](evidence/structural-index.json.gz) covers 765
production Python modules. [Source hashes](evidence/source-manifest.json)
identify the analyzed contents; the base SHA alone does not. The index is
lexical navigation evidence, not a complete dynamically resolved call graph.
Prior API/CLI/MCP entrypoint and UI inventories were reused. Narrow source
traces and disposable controller/driver probes establish the paths below.

`OBSERVED` means code, history, or a reported execution directly establishes the
claim. `DERIVED` identifies consequences inferred from those facts.
`CONTRADICTED` identifies two supported paths that give incompatible meanings.
Historical incidents and fixed defects are kept separate from current failures.

## The architecture that must be preserved

There are several cooperating protocols, not one state machine with repeated
names for the same state:

```mermaid
flowchart LR
  R[Operator request] --> I[Durable signal and obligation]
  I --> C[Graph command acceptance]
  C --> E[Graph events and immutable projection]
  E --> O[Durable dispatch outbox]
  O --> X[Runner and worktree ownership]
  X --> S[Staged submission]
  S --> W[Completion and workspace witness]
  W --> A[Accepted typed output]
  A --> B[Consumer binding and verification]
  B --> G[Graph completion]
  G --> F[Accepted-tree commit receipt]
  F --> P[Public completed status]
  I -. transaction-time stop guard .-> C
```

The distinctions are necessary. An accepted HTTP request is not an applied
pause. A staged result is not accepted output. A completed graph is not yet a
committed worktree. The earlier F08 suggestion to unify similar terminal-state
predicates would be unsafe if it erased these differences.

The important question is whether meaning survives each handoff. D01 concerns
which accepted facts confer plan authority; D02 concerns which accepted facts
survive persistence; D03 concerns how a failed handoff becomes a durable recovery
decision; D04 concerns facts that can change outside the graph's version counter.

## D01 — Artifact content can become undeclared graph authority

**Category:** Decision Scatter; Rule Copies; Hidden Contract Load.
**Scope:** STABILITY BLOCKER. **Confidence:** HIGH.
**Status:** OBSERVED / CONTRADICTED. **Reachability:** LIVE; the referenced-content
arm uses the supported controller callback path, not ordinary decision-v1 output
construction. **Concept:** The accepted implementation plan that governs later work.

**Observed symptom.** A developer adds a `batches` array to a benchmark artifact.
An unrelated ordinary worker now fails graph patch admission. There is no edge
from that artifact to the worker. Conversely, supplying the same implementation
plan as a validated artifact reference removes the batch restriction.

**Detection evidence.**

- [accepted_declared_batch_ids](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph/semantic_applicability.py)
  scans every accepted `SemanticArtifactRecord` in the run. It reads inline
  `content["batches"]` without checking semantic role, schema identity, producer,
  a selected plan record, or a consumer binding. `classify_write_worker_semantics`
  uses the resulting set to reject general write workers.
- [semantic_final_gate_blockers](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph/commands/final_gate_policy.py)
  independently reconstructs that set. It also scans all accepted inline
  artifacts, but recognizes `batch_id` without the first reader's `id` alias.
- [validate_semantic_artifact_content](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph/semantic_artifacts.py)
  correctly validates either inline content or controller-validated referenced
  JSON against the exact declared schema. The two policy scans ignore the
  referenced representation. Validation therefore does not ensure equivalent
  policy meaning.
- [Controller reference validation](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph_runtime/controller.py)
  reads real artifact bytes and records `artifact_validation.validated_json`.
  This is supported input, not an invented malformed record.

The [reproducible five-case probe](evidence/semantic_policy_probe.py) used real
SQLite, artifact storage, `GraphController` callback acceptance, a new controller
for readback, actual patch admission, and actual final-gate evaluation.
[Results](evidence/semantic-policy-results.json):

| Accepted artifact | Batch IDs seen by admission | Independent worker patch | Batch mismatch reported by final gate |
| --- | --- | --- | --- |
| Implementation plan, inline `batch_id` | `batch-1` | Rejected | Yes |
| Identical plan JSON, validated reference | None | Accepted | No |
| Benchmark observations, inline `batch_id` | `batch-1` | Rejected | Yes |
| Benchmark observations, no `batches` | None | Accepted | No |
| Implementation plan, inline `id` alias | `batch-1` | Rejected | No |

All five callbacks were accepted. The probe extended a compiled worker with an
optional typed semantic output before seeding, following an existing integration
fixture. It does not prove a paid planner produces this shape. Other final-gate
blockers remained present in every case: **this is not proof that an incomplete
run can successfully finish.** An independent reviewer reran the probe and
confirmed the callback/admission results; see [challenge evidence](evidence/semantic-challenge.md).

**Why this creates regressions.** Artifact field names and storage representation
have become control-plane inputs. Schema-compatible changes to domain content
can alter admission and completion elsewhere in the run. Two readers then
disagree about the same supposed batch contract. Graph edges no longer fully
describe the dependency that a developer must preserve.

**Affected live paths.** Semantic callback/output acceptance → stored projection
→ patch validation and write-worker submission policy; stored projection → final
gate; the same batch-ID query also feeds planner packet construction.

**Competing or ghost paths.** Two live batch-extraction implementations and two
supported content representations. None is a ghost. Normal dispatch-authored
decision output is inline; no automatic size-based conversion to a reference was
demonstrated. Historical superseded plan records remain scan candidates, but the
intended removal of old batch IDs is not established and is not a separate defect
claim.

**Load-bearing detail.** Accidentalness is high: a general artifact field grants
plan authority without a declared authority relationship. Dependency is high:
admission, prompts, submission, and final gates consume it. Sensitivity is high:
role, content carrier, and alias changes cause remote behavior differences.

**Resolution gap:** CONCEPT / OWNERSHIP GAP. Representation equivalence and
excluding unrelated artifact roles are mechanical; selecting the authoritative
plan needs a product rule. **Minimal human question:** “Does one verified plan
govern the whole run, or does each planning stage follow the verified plan bound
to it?” **Automatable:** PARTIAL. Recover that rule, then derive both policy
readers from the same selected plan facts and preserve these counterexamples.

## D02 — Accepted schema and persisted execution contract can diverge

**Category:** Hydration Boundary Confusion; Hidden Contract Load; Test Architecture
Mismatch. **Scope:** STABILITY BLOCKER. **Confidence:** HIGH.
**Status:** OBSERVED / CONTRADICTED. **Reachability:** LIVE store and prompt paths;
compiler producer traced separately, without a joined controller-acceptance proof.
**Concept:** Instructions carried from accepted graph creation to worker execution.

**Observed symptom.** The decision compiler produces `implementation_notes` on an
effectful-batch worker. The node model accepts the field and the prompt builder knows how
to use it, but the projection retention contract omits it. Tests that directly
reduce the full creation event can see instructions that the persisted execution
path loses.

**Detection evidence.** The [event-contract investigation](evidence/event-contracts.md)
traces the macro producer, `NodeCreatedPayload`, node-spec projection, payload
retention registry, store normalization, and `_worker_contract_packet` consumer.
Its machine-readable inventory and concrete probe are linked there. The
[payload registry](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph/payload_registry.py) has an
independent allowlist for each of projection, light, summary, and node-detail
reads. Store normalization selects fields from those lists before reduction.

The [persisted-field probe](evidence/implementation_notes_probe.py) separately
checks the reliable-plan compiler, then appends a canonical creation event through
the real store and opens a fresh session. Its [result](evidence/implementation-notes-probe-result.json)
shows the exact text, `Use the existing parser.`, in the full stored event and
the in-memory control prompt, but absent from the fresh projection and prompt.
The node itself remains present. The minimal controller proposal was rejected
for lacking its accepted plan artifact; this proves the store-to-prompt loss,
not a complete accepted planner-to-runner lifecycle. Both root and independent
review reran the probe against the analyzed worktree.

The mechanical scan found **24 event types with 114 event-type/field occurrences
absent from projection retention, and zero omitted required non-root top-level
fields**. Root-model variants are expanded for the omission inventory; repeated
fields on different event types count separately. Most exclusions can be
intentional. The finding is the traced
`implementation_notes` producer-to-consumer break, not a claim of 114 bugs.
The registry rejects an allowlist name that the schema does not recognize; it
does not require every added schema field to receive an explicit retention or
intentional-discard decision.

There is useful recovery support already: the full event retains the field, and
the checkpoint codec fingerprints the payload registry along with projection
code. A stale checkpoint is disposable. A repair should exercise that existing
rebuild path as well as fresh writes; no new migration framework is indicated.

**Why this creates regressions.** Adding a valid field requires coordinating more
than its Pydantic model and producer/consumer. Persistence silently interprets a
second field contract. This can remove task meaning while every local type check
passes. A full-event reducer test and a persisted-read test exercise different
inputs, despite appearing to cover the same graph behavior.

**Affected live paths.** Accepted macro/patch node creation → event persistence
and projection rebuild → dispatch context → worker prompt. Event payload changes
also require decisions for the three other read modes; their deliberate compact
omissions must remain deliberate.

**Competing or ghost paths.** Full-event reduction versus retention-normalized
stored reduction; both are live code paths. Mode-specific read models are useful
and should not all be replaced with full payloads.

**Resolution gap:** NONE / MECHANICAL for the demonstrated instruction loss.
For other omissions, CONTRACT GAP: record which consumers require each field
before changing retention. **Minimal human question:** None for preserving an
already produced and consumed instruction field. **Automatable:** YES for this
case and an explicit field-disposition completeness check; PARTIAL for auditing
the other fields' meaning.

## D03 — Failure meaning depends on which layer catches it

**Category:** Hidden State Machines; Contradictory Needs Hidden Behind Shared Code.
**Scope:** STABILITY BLOCKER. **Confidence:** HIGH for the observed disposition;
MEDIUM for the preferred replacement policy. **Status:** OBSERVED / DERIVED.
**Reachability:** LIVE. **Concept:** Failure to start an execution versus failure
of an execution that actually started.

**Observed symptom.** Deleting the Agent bound to a run prevents context assembly.
The system retries delivery, then reports runtime-death recovery for a worker
whose runner never started. A deterministic configuration failure raised later
in dispatch produces a non-retryable invalid-contract failure immediately.

**Detection evidence.** [GraphDispatchExecutor.dispatch](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph_runtime/dispatch.py)
constructs context before its typed contract-error catches. Missing bound Agent
resolution therefore escapes to the [outbox dispatcher](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph_runtime/outbox.py),
whose generic exception path consumes delivery retries. The
[graph driver](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/workflow/graph_driver.py) subsequently
finds a leased node with no execution owner and invokes its runtime-death recovery
path. Typed errors caught later use `_invalid_execution_contract` instead.

The [paired disposable driver probe](evidence/probe_dispatch_disposition.py)
used the production driver, controller, dispatch executor and outbox with real
temporary SQLite/Git, injected time, and a concrete factory that fails without
starting a model. [Results](evidence/lifecycle-dispatch-probe-results.json):

| Observation | Missing bound Agent during context assembly | Typed contract/config error inside dispatch catch |
| --- | --- | --- |
| Dispatch delivery attempts | 3, outbox failed | 1, outbox completed |
| Runner starts | 0 | 0 |
| Worker state | `blocked` | `failed` |
| Failure phase | `runtime` | `dispatch` |
| Failure class | `infrastructure_failure` | `invalid_plan_failure` |
| Error class | `runtime_death_recovery_required` | `invalid_execution_contract` |
| Retryable in failure record | true | false |

No `runtime_retry_scheduled` event occurred in either probe; do not multiply the
two independent retry limits into an invented nine-attempt result. Both driver
calls returned without timeout and with no active leases. The comparison factory
raises the exported `AgentConfigError`, which enters the typed invalid-contract
handler. The same service used by the DELETE Agent route
performed deletion; the probe did not send an HTTP request. Source inspection
shows the route/service do not reject deletion based on graph references.
The missing-Agent message remains in the failed outbox row, while the graph
failure reason becomes `runtime_execution_missing_no_callback` and the inspected
public lifecycle `last_error` is null. Recovery obscures the original cause.

**Why this creates regressions.** Delivery transport retries and execution
recovery are different responsibilities, but absence of an execution owner is
used to bridge between them. Moving validation into context assembly, adding a
new required dependency, or changing an exception type can alter durable
recovery behavior without changing the nominal operation. Here the bridge
records a runtime-death cause with zero starts. The generic retry path also has
legitimate transient DB/I/O failures, so making all assembly errors terminal
would introduce another regression.

**Affected live paths.** Agent CRUD → stored routine binding → graph start/resume
→ dispatch outbox → context assembly → driver orphan recovery and public status.
The missing-binding example is on the current post-F02 worktree; it is not claimed
as a reproduction on the pre-F02 revision.

**Competing or ghost paths.** Live delivery retries, node execution recovery,
and typed invalid-contract handling. They protect different failure domains;
the missing contract is their handoff disposition, not a universal retry helper.

**Resolution gap:** LIFECYCLE / BEHAVIOR GAP. Distinguish a rejected start,
transient dispatch failure, and observed runner death before choosing recovery.
**Minimal human question:** “When a run's selected Agent is deleted, should the
run pause for a replacement, or should deletion be refused while the run still
needs it?” Conventional default for remediation: preserve the configuration
error and require operator correction; do not label it runner death.
**Automatable:** PARTIAL.

## D04 — Graph position is not the complete concurrency boundary

**Category:** Load-Bearing Accidents; Hidden Contract Load; Architectural Lineage.
**Scope:** LATENT RISK. **Confidence:** HIGH.
**Status:** OBSERVED for present guards and historical changes; DERIVED for the
future extension risk. **Reachability:** LIVE. **Concept:** Authority to continue
work when operator intent and graph execution advance in separate histories.

**Observed symptom in history.** Centralizing lifecycle legality did not finish
the change. A clarification continuation could have inspected valid evidence,
then encounter a newly accepted stop while the graph head remained unchanged.
The graph-position optimistic check alone could not detect the stop.

**Detection evidence.** Commit `4df6842b0` added automatic resume to both the
controller's initial pending-stop read and its recheck under `BEGIN IMMEDIATE`,
plus a graph command rejection when that stop is pending. The
[current controller](/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world/src/orchestrator/graph_runtime/controller.py)
retains those guards. `complete` similarly rechecks required outbox effects
inside the write transaction. These are additional authority facts, not merely
cached graph state.

The existing integration counterexamples
`test_accepted_pause_between_continuation_evidence_and_append_wins_atomically`
and `test_accepted_cancel_between_continuation_evidence_and_append_wins_atomically`
were rerun in this pass: **2 passed in 1.17 seconds**. This is evidence that the
known race is protected now, not a newly discovered current race.

**Why this creates regressions.** A developer can use the public graph command
mechanism, preserve its expected position, and still omit a necessary check of
an independently changing signal/effect stream. The safety contract includes
the timing and transaction of the check. Extracting another pure predicate or
moving code between files does not recover that contract.

**Affected live paths.** Signal enqueue/acceptance → automatic continuation,
schedule grants, runner baseline capture; pending required effects → graph
completion; graph completion → worktree finalization receipt → public completion.

**Competing or ghost paths.** Graph events, workflow signal obligations, outbox
effects and Git receipts are live, intentionally different sources of evidence.
Their owners should remain explicit. A generic `is_complete` or one shared
version counter is not justified by this analysis.

**Load-bearing detail.** The extra transactional rechecks are easy to mistake for
redundant policy evaluation. Their dependency and sensitivity are high because
they fence stop-versus-start races. Their accidentalness is limited: current
comments and tests explain the purpose. The remaining risk is extension outside
the documented guarded command set.

**Resolution gap:** INVARIANT / OWNERSHIP GAP for future commands. Before adding
an operation, record which graph, intent and physical-effect facts can invalidate
its authority and where those facts are rechecked atomically. **Minimal human
question:** None for the demonstrated stop precedence; it already has explicit
behavioral tests. **Automatable:** PARTIAL through a command-to-authority matrix
and focused interleaving cases, not a broad redesign.

## Why the regression pattern is credible

The [history investigation](evidence/change-lineage.md) follows actual diffs,
not just commit titles. Three chains matter:

1. **Plan meaning across boundaries, September 3–12.** The recorded incident
   had discovery and implementation serialized by a write-resource conflict
   without a typed plan dependency. Corrective work became ready without
   receiving the verifier/gap evidence that made it meaningful. Follow-up
   changes touched worker/verifier packets, check delivery, validation blockage,
   snapshot continuation, and typed decision compilation. These are historical
   failures; D01/D02 demonstrate current ways that meaning can still be lost or
   inferred at a different handoff.
2. **Lifecycle continuation, September 25–27.** Pure transition ownership was
   followed by exact continuation identity, pending-stop fencing, and event-position
   progression identity. The lesson is that legal state transitions, request
   identity, and transaction-time authority are three parts of one user behavior.
3. **Execution ownership, September 22–25.** A later simplification removed
   stronger process-observation requirements and tests together. The diff proves
   a contract change; it does not prove the change was unauthorized or that a
   detached process escaped. The user's present requirement is root-process
   observation, and this report does not reopen descendant containment. The
   lesson is to state a changed guarantee explicitly rather than treating test
   deletion plus green remaining tests as preservation of the old guarantee.

There is positive counterevidence. A September 15 qualification review caught
an apparent success whose durable graph remained active with leases and no
attempts, then repaired the joined proof within that change. Current lifecycle
race tests also protect real interleavings. The right conclusion is not that
the tests are worthless; it is that **a local test can prove the wrong boundary
for a cross-boundary claim**.

The missing combinations demonstrated here are specific:

- schema-valid domain artifact × unrelated worker × final gate;
- identical content × inline/reference carrier;
- typed node instruction × store normalization × eventual worker packet;
- missing dispatch dependency × delivery exhaustion × execution recovery;
- unchanged graph head × newly accepted stop × delayed continuation.

These cases would make a difference because they distinguish the same local
success from two different product outcomes. More assertions about helper calls
or a larger count of happy-path tests would not address that distinction.

## Bounded stabilization priorities

1. Establish which accepted plan record governs which work, then make policy
   consume that authority explicitly. Preserve representation equivalence and
   prove that unrelated artifacts cannot change work eligibility. This removes
   the demonstrated hidden dependency; it does not require replacing the DAG.
2. Make every new event field receive an explicit projection/read-mode
   disposition. Repair the instruction loss and prove producer → stored event
   → fresh projection → worker prompt parity for execution-bearing fields.
3. Give pre-execution rejection an explicit durable disposition. Keep transient
   outbox retry separate from recovery of a runner that actually started. Use
   the missing-Agent case to preserve the original cause across all layers.
4. Preserve the existing transaction guards with a compact authority-handoff
   matrix. For changes to stop/resume, grants, submission or completion, require
   one combined counterexample across the affected owners.

These are bounded stabilization targets, not a request for a new framework or
a large dispatcher rewrite. The first three address reproduced behavior; the
fourth protects already recovered behavior during future work. Renaming files,
shrinking broad objects, or unifying terminal predicates should not lead this work.

## Measurements and remaining uncertainty

| Indicator | Evidence-backed measurement | Interpretation |
| --- | --- | --- |
| Decision scatter | Two independent accepted-batch scans; one recognizes an alias the other ignores | A concrete rule disagreement, not just repeated code |
| Hidden dependency | Five real controller cases; unrelated `batches` changes patch admission and final-gate blockers | Graph topology alone is insufficient to predict these policies |
| Persistence contract | Four payload read modes; 24 event types / 114 field occurrences absent from projection retention; one reproduced execution-field loss | Inventory bounds the audit; omissions are not automatically defects |
| Recovery handoff | Three failed delivery attempts versus one completed delivery; zero runner starts in both cases | Configuration failure can acquire runtime-death semantics |
| Change spread | September 15–30: 141 non-merge commits, 110 changing eligible source; 52/110 (47.3%) touched at least two first-level source areas | Describes edit spread; it does not establish causality |
| Frequent owner pair | `graph_runtime` + `workflow` changed together in 28 of those source commits | Consistent with the lifecycle/dispatch handoffs; pair counts overlap |
| Current race protection | Two exact stop-between-read-and-append tests passed | Positive evidence for a repaired boundary |
| Ghost-path resurrection | No new orphaned implementation promoted as a primary finding | Existing generic graph and decision-v1 interaction paths are live; a legacy-looking name alone proves nothing |
| Object drag | Earlier narrow-reference slice saved zero queries; no new performance claim | Lower priority than semantic correctness |

The [reproducible co-change inventory](evidence/cochange.json) records every
selected SHA and the exact time bounds. A source area is the first component
under `src/orchestrator/`, including standalone root files; all `ui/src/` paths
form one area. Other roots are excluded. Generated files inside those roots
were not separately filtered. These are path groups, not a claim that each is
an independent domain owner.

No defensible percentage reduction in future regressions or end-to-end latency
can be assigned. The measurable targets are contract outcomes: identical plan
content gives identical policy, unrelated content changes no authority, accepted
instructions survive reload, and no-start failure remains a no-start failure.
Production frequency and model reliability were not measured.

The architectural diagnosis is therefore **incomplete alignment between explicit
graph structure and the contracts used to execute it**. The code has substantial
safeguards, but some important dependencies remain encoded in payload shape,
retention lists, exception location, and cross-stream transaction details. Those
are the places where a seemingly local change can still cause a distant regression.

The [machine-readable findings](findings.json), [validation summary](evidence/validation-summary.json),
and [independent review](evidence/report-validation.md) preserve the evidence and
its limits for follow-up work.
