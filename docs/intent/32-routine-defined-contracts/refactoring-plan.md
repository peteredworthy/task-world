# Routine defined contracts and graphs refactoring plan

Prepared 13 November 2026, America/New_York. Status: audited proposal; implementation has not started. **Real-model execution remains on explicit hold.** Passing any slice or gate does not release that hold.

## The decision

Make the receiving input contract, authored in the routine, the authority for what a producing LLM must emit. Resolve that contract once for the exchange and use it for the producer’s context, submit schema, acceptance validation, and the consumer’s bound input. Let routines define graph structure and authorized graph construction. Keep execution safety and durability in the existing engine.

Implement this through small complete paths. The first change must already load a routine, run a producer through its actual transport/callback, reject an invalid answer, deliver a valid answer to a consumer, and expose the accepted result durably. Later changes widen that working path. There is no “build schemas, then build dispatch, then integrate” phase.

The target is not a universal workflow service. Contract definition, pure resolution, topology compilation, packet hydration, transport, acceptance, and lifecycle ownership remain separate responsibilities. A shared immutable contract value connects them; it does not perform all their jobs.

**First work order:** [V0](#v0-make-the-smallest-complete-exchange-real), one receiving `{topic: string}` contract through real create/start/submit/consume/readback, with one invalid answer. The broader audit below guides the widening and retirement work; it is not permission to refactor every listed file before this proof exists.

## What the audit established

General graph operations, immutable projections, semantic schema declarations, and a shared submission contract already exist. Reuse them. The gap is the placement and derivation of application policy: important answer families, role/port rules, evidence scopes, reliable-plan expansion, and completion obligations are selected in Python.

The earlier decision-v1 design explicitly reserves its executable plan to a built-in schema. This refactor changes the target for **new routine-defined execution**. Preserve the old protocol’s meaning for historical and existing runs; do not quietly reinterpret it.

The audit below records 18 assumptions and the boundary each must reach. Its 37 source anchors and file hashes are retained in [the audit inventory](audit-inventory.json). These are inspected assumptions, not a claim that every hardcoded primitive is a defect.

| ID | Observed assumption | Target owner | Slice | Evidence |
|---|---|---|---|---|
| A01 | **Authoring is steps and tasks, not a declared graph.** RoutineConfig exposes steps and semantic artifact schemas, but no routine-authored graph/consumer-contract definition. | Routine definition and config compiler | V0 | [source](../../../src/orchestrator/config/models.py#L748) |
| A02 | **Ports and roles are application aware.** The node registry lists workflow roles and fixed ports; dynamic ports are recognized by purpose-specific prefixes. | Routine application ports; graph platform capability registry | V0,V2 | [source](../../../src/orchestrator/graph/contracts.py#L48) |
| A03 | **Submission schema starts from the producer.** _submission_contract chooses a decision family or the producer node semantic_schema_id; it does not generally resolve the receiving input contract. | Graph contract resolver; runtime supplies its resolved result | V0,V1 | [source](../../../src/orchestrator/graph_runtime/dispatch.py#L541) |
| A04 | **Executable answer families are built in.** Decision-v1 uses a fixed Python catalogue of discovery, implementation, batch, correction, verification and work-result answers. | Routine contract data and explicit legacy compatibility | V5,V6 | [source](../../../src/orchestrator/graph/decision_contracts.py#L665) |
| A05 | **Stage names select answer behavior.** Kind/role/semantic_stage selects the answer family; unrecognized combinations fail rather than resolve routine-defined contracts. | Routine node contract bindings; generic resolver | V0,V5,V6 | [source](../../../src/orchestrator/graph/decision_support.py#L960) |
| A06 | **Prompt assembly contains workflow policy.** The worker packet has implementation-plan branches and selected protected-context fields; other decision stages have specialized hydration. | Routine contract/policy definitions; runtime generic hydration | V0,V1,V3 | [source](../../../src/orchestrator/graph_runtime/prompts.py#L1384) |
| A07 | **Compilation adds a particular execution pattern.** The routine compiler orders steps, constructs task regions and has dynamic-feature and reliable-plan assignment branches. | Routine graph/presets; generic graph compilation | V0,V2,V5 | [source](../../../src/orchestrator/graph/compiler.py#L211) |
| A08 | **Macro names are a fixed construction catalogue.** Macro expansion switches over named constructors, including a privileged reliable-plan constructor. Raw graph operations also exist. | Routine-owned templates over existing graph operations | V4,V5 | [source](../../../src/orchestrator/graph/macros.py#L599) |
| A09 | **Reliable-plan code builds its own topology.** The horizon and finalization constructors choose batch/check/verifier/successor structure and append final acceptance, audit and gate nodes. | Optional reliable-plan routine/preset data | V5a,V5b,V5c | [source](../../../src/orchestrator/graph/reliable_plan_horizon.py#L65) |
| A10 | **Evidence meaning is inferred from stages.** Verification context derives plan/batch/final-audit and historical predecessor applicability in specialized Python paths. | Routine declares evidence relationships; graph checks generic relationships | V3,V5b,V5c | [source](../../../src/orchestrator/graph/verification_decision.py#L1378) |
| A11 | **Plan applicability is a special semantic policy.** Plan authority and correction applicability recognize implementation_plan, plan_verification, effectful_batch and corrective_work. | Reliable-plan preset policy using generic bound evidence primitives | V3,V5 | [source](../../../src/orchestrator/graph/semantic_applicability.py#L155) |
| A12 | **Patch safety and workflow rules are mixed.** Patch admission invokes semantic-stage invariants and has specialized corrective/finalization dependencies as well as generic topology and resource checks. | Graph kernel for invariants; routine for semantic branches | V2,V4,V5 | [source](../../../src/orchestrator/graph/patch_validator.py#L364) |
| A13 | **Completion has reliable-plan-specific obligations.** Final-gate policy checks all declared batches, dynamic_feature_acceptance and a final independent audit. | Routine terminal obligations; generic completion evaluator | V0,V2,V3,V5b | [source](../../../src/orchestrator/graph/commands/final_gate_policy.py#L29) |
| A14 | **Completion transport knows decision-v1.** Runtime completion chooses the interaction contract from decision applicability, while dispatch assembles family-specific authored versus controller-owned outputs. | Generic exchange manifest and effect boundary; legacy adapter only for old format | V0,V1,V3,V6 | [source](../../../src/orchestrator/graph_runtime/completion.py#L319) |
| A15 | **Durable declaration/binding shapes are insufficient.** RoutineSnapshotValue knows decision-v1 and dynamic_feature; semantic_schema_id is commonly node-wide, while PortModel carries a schema label rather than a complete receiving contract reference. | Versioned routine graph snapshot and per-exchange binding | V0,V1,V2 | [source](../../../src/orchestrator/graph/models.py#L665) |
| A16 | **Public progress is primarily steps/tasks.** graph_step_summaries presents graph state through RoutineConfig.steps and task-region ownership. | API generic graph/contract readback with existing step/task compatibility view | V0,V2 | [source](../../../src/orchestrator/api/presenters/graph_steps.py#L64) |
| A17 | **The specialized design and tests are intentional.** Decision-v1 explicitly forbids replacing its built-in executable plan with a custom routine schema. Existing frozen evaluation cases measure that protocol. | New routine-defined protocol plus historical compatibility; separate future qualification | V0,V5,V6 | [source](../../../docs/intent/31-decision-runtime/contracts.md#L26) |
| A18 | **Unknown authoring fields can disappear.** A read-only real-object probe supplied graph to RoutineConfig: validation accepted it but the serialized model discarded graph. The current top-level model uses Pydantic default extra-field handling. | Config/API versioned authoring schema | V0 | [source](../../../src/orchestrator/config/models.py#L748) |


One small behavioral probe also matters: today `RoutineConfig` accepts an unknown `graph` field and then omits it from serialization. See [the real-object authoring probe](authoring-probe.json). The new authoring mode must reject misspelled or unsupported policy instead of silently losing it.

## Contract and ownership decisions

### A consumer contract is more than JSON Schema

The routine supplies the payload schema, its meaning, acceptance obligations, evidence requirements, and any allowed choices. Distinguish three kinds of acceptance: structural/schema validation; deterministic checks; and semantic judgment by a configured independent node. JSON Schema does not prove a natural-language obligation. The producer and the configured reviewer must receive the same frozen obligation text, and deterministic checks must actually execute.

A schema-valid artifact and task fulfillment are distinct accepted facts. A configured check/review may still reject the work. Independent judgments retain fresh LLM contexts and exact evidence bindings; a role label alone does not establish independence.

For `source.output → target.input`, the target input references one exact routine contract version. The source declares an output port, not a second handwritten schema. A routine’s declared result is also a consumer, so a terminal output has an authoritative receiving contract even without another agent.

Initially require fan-out consumers of one output to resolve the same contract identity and effective constraints. Reject conflicting contracts before execution. Use separate outputs or an explicit adapter node for conversion. Do not build a schema-subtyping engine, merge schemas heuristically, or silently translate values.

### Separate definition from execution binding

An immutable **definition** includes schema, instructions/meaning, and declared obligations. Its digest covers all of those, not only schema shape. A frozen **exchange binding** identifies the producer/consumer ports, exact definition/version, graph position, resolved choices and evidence references. It has its own digest. Canonical records remain authoritative; derived packets carry IDs/hashes and bounded views rather than becoming another record store.

The producer receives the safe contract view: exact authored fields, constraints, choices and evidence duties. Runtime-owned record IDs, snapshots, leases and hidden command bodies stay runtime-owned. No validator may demand an authored value that the producer was never given authority or information to produce. If required context cannot fit, refuse before runner construction, baseline/start admission or budget charge; do not truncate mandatory rules.

Freeze the binding before the call. A graph update cannot change an in-flight consumer contract. Late answers must match the original binding, and cannot be rebound to a newer contract. Changing a contract requires a new version and an explicit future-work transition; format repair does not change the contract.

### Keep the owners distinct

| Owner | Owns | Must not own |
|---|---|---|
| Routine author and versioned routine data | Domain contracts, node definitions/templates, connections, evidence relationships, acceptance, semantic repair choices and terminal obligations | Lease authority, trusted candidate facts or arbitrary runtime privileges |
| `config` | Strict versioned authoring models, loading and diagnostics | Runtime graph mutation, runner calls or business-stage defaults |
| `graph` contract resolution | Pure receiving-contract lookup, per-port compatibility, definition/binding identity | Filesystem hydration, transport rendering or application-stage inference |
| `graph` topology compiler | Routine graph/template expansion into existing validated operations, explicit ownership and local identity allocation | Model invocation, prompt prose or independently authored copies of schemas |
| `graph` acceptance and canonical records | Validate against the frozen binding, enforce provenance, publish accepted facts atomically | Choosing a different contract after seeing the answer |
| `graph_runtime` | Bound evidence hydration, dispatch/staging/witnessing, cancellation, budgets and process settlement | Authoring payload meaning, rubrics or mandatory workflow stages |
| `runners` | Render/transport the supplied submission contract and deliver the callback | Importing reliable-plan families or deriving workflow policy |
| Existing finalization and lifecycle owners | Quiescence, accepted-tree receipts when repository changes exist, lifecycle signals | Requiring a final audit merely because a custom graph has run |
| API, CLI and presenters | Validate requests; show contracts, graph state, blockers and results | Becoming an alternate execution or lifecycle writer |

Retain platform handler kinds and capability limits. Domain role names and application ports come from the routine, not string-prefix conventions. Keep pure logic separate from I/O, dependencies explicit, Pydantic at boundaries, and imports through top-level public APIs. A resolver must not need a runner, DB session and Git manager. No global routine registry, mutable cross-request cache, new scheduler, or second event store is introduced.

Static graph nodes retain the routine definition key as their authoring owner. Dynamically created instances retain the defining template/node key, construction record and explicit instance key. Allocate internal ownership IDs from those lossless identities; never infer ownership by splitting names or invent step/task rows to fit the old presenter. Existing step/task identity generation stays unchanged for legacy routines.

## The thin path and how it widens

The starting routine is deliberately unrelated to coding: a read-only worker produces a tiny facts object; a read-only consumer echoes the accepted object; a declared result receives it under the same contract. Start with the existing semantic-artifact carrier and smallest supported ports. There is no implied planner, verifier, batch, audit, repository candidate or repository commit. Process/effect checks and quiescence still apply.

The proposed authoring surface has a strict versioned `graph` alternative to legacy `steps`: contracts, node definitions, edges, declared results and acceptance obligations. A contract reference is ordinary data identity, not `ref:`/`use:` YAML inheritance. Keep all definitions explicit and source-versioned. Reuse canonical semantic schema, requirement, artifact and binding records; the new graph definition and binding must be durable, not recoverable only from a live YAML file.

The new `graph` version selects the new authoring protocol. It cannot be combined with legacy interaction flags or a competing `steps` definition. Omission continues to select the existing legacy behavior; rejection of a new definition never falls back to it.

The first implementation chooses the minimal precise serialized form while exercising that whole path. Treat interface names below as responsibilities, not a mandate to prebuild classes or modules. Keep a small versioned exchange descriptor if existing strict record shapes need extension. Do not hide policy in free-form provenance or overload human-facing decision/approval records.

| Slice | Routine and graph behavior | Producer and acceptance behavior | Observable proof |
|---|---|---|---|
| V0 | One contract, one producer, one consumer, one declared result | Actual context/tool schema derive from consumer; invalid submission refuses; valid result is handed off | Public API reaches completed with exact consumer value and contract identity |
| V1 | Required fields, enum choices and bounded repair | Change only routine data; old-shaped answer fails, new-shaped answer passes; restart preserves binding | Consumer sees only accepted value; prompt/tool/validator/readback identities agree |
| V2 | Different domains, arbitrary application ports, fan-out/join and no-agent graph | Same generic path supports each shape; conflicting consumers refuse early | Routine-only edits change topology and outputs; no automatic reliable-plan nodes |
| V3 | Optional checks/review, repository effects and causal evidence relationships | Same obligations reach producer, checks and review; preserve exact current/prior facts | Positive and negative output/evidence cases, plus accepted Git proof for a write routine |
| V4 | An agent constructs a bounded graph using routine-owned definitions | A generic construction contract governs accepted operations; declared rejection/repair branches run | Atomic expansion, new-node execution, restart and terminal result through public route |
| V5a–c | Reliable-plan becomes a selectable preset, widened in three working increments | Same contract and runtime path; no new core family/stage branches | Basic, dependent/audit, then amendment/recovery behavior with captured failures retained |
| V6 | New-run routing and cleanup finish | Default path derives contracts generically; legacy is an explicit bounded compatibility boundary | Different routines run unchanged engine code; forbidden policy dependencies are absent |

### V0 — Make the smallest complete exchange real

**Scenario.** Load a versioned routine through the normal create/start path. The receiver requires `{topic: string}`. A scripted native transport reads the actual `turn/start` context/tool schema and first submits the wrong shape, then a valid object within one permitted execution. The consumer observes the accepted object; the run completes and its detail/digest show the bound contract. Do not give the script a fixture-private answer or a separately maintained schema.

**Work across owners.** `config` accepts the new graph alternative strictly; graph compilation accepts its schema/obligation records and bindings; contract resolution reads the receiving port; runtime hydrates its safe view; the existing `SubmissionContract` and callback carry it; acceptance and completion publish the result. This slice includes minimal read-only completion so integration is not postponed. Preserve repository-write acceptance on the legacy path.

**Exit.** One public joined test proves success and refusal, actual packet contents, consumer value, durable identity, zero unexpected file effects, settled resources and completed status. Unknown contract/mode/field rejects with 422 or a typed preflight error. Ambiguous `steps` plus `graph` rejects. No core switch recognizes `topic`, the routine ID or its role label. Do not start a wider schema framework until this path works.

### V1 — Widen constraints, repair and restart together

**Scenario.** A second routine version changes the receiving field and adds an enum chosen from supplied runtime values. Only routine data changes. The former answer is now rejected, the prompt and submit schema contain the new requirement, and the next permitted answer succeeds. Restart at the binding/staging boundary and reproduce the same result.

**Work across owners.** Config versioning, pure resolver, native context/tool rendering, validator feedback and durable binding evolve together. The same contract is used for initial submission and bounded repair. Schema preparation is scoped and detached; every value is still validated. The consumer never sees a staged/rejected answer.

**Exit.** Tests change only the receiver definition and assert the same definition/binding digests at all five boundaries. Counterexamples cover omitted field, extra field, wrong enum, stale version, graph update during execution, late callback, duplicate delivery, and required context too large before admission. Verify exact reconstruction after fresh SQLite reopen and multiple process hash seeds. No retry/case budget increase is allowed as a repair.

### V2 — Prove graph generality and routine-owned completion

**Scenarios.** Keep V0 green while adding (a) two extractors feeding a merge/classify node, with named inputs; (b) one producer feeding two compatible consumers; and (c) a deterministic-only graph. Use domains and labels unrelated to discovery, implementation or audits. Add an incompatible fan-out case that refuses before dispatch.

**Work across owners.** Widen routine node/port/edge definitions, graph binding/cardinality, runtime output assembly, generic completion and API graph readback in the same pass. Associate each application output with its exact per-port contract; the current node-wide `semantic_schema_id` must not be used as a multi-output shortcut. If the strict carrier requires a versioned extension, add it here and prove old serialization unchanged. Application ports must not depend on names such as `verification_report_*`.

**Exit.** Editing only a routine adds a node, changes connectivity and selects terminal results, without a Python registry edit. The no-agent graph has zero agent starts. Read-only graphs finish without synthesized coding candidates/audits. Engine-wide pending work, quiescence and authority checks still block completion; a routine cannot disable them. Existing step/task API views remain compatible, while generic graph nodes/contracts/results are visible without fake task ownership.

### V3 — Add checks, judgment, evidence and repository writes

**Scenarios.** First add a deterministic check to the facts exchange. Then add an independent reviewer. Separately use a tiny write routine that produces a file and accepted-tree receipt. Keep the unchecked read-only routine working. Each is a complete widening, not a new verification subsystem built in isolation.

**Work across owners.** Routines declare obligations, checks and evidence relationships. The graph layer validates exact current-output and accepted-dependency relationships; runtime gathers those bound records. The reviewer sees the same normative text plus the configured evidence. Checks, snapshots and FileState remain controller-produced. Generic policies evaluate references/statuses using existing typed selectors/check nodes; there is no arbitrary expression interpreter.

**Exit.** Cover a correct payload with missing/wrong evidence, a wrong payload with passing broad checks, legitimate historical predecessor proof, and foreign/late/mutated proof. The latter refuse without discarding applicable history. Repository writes retain existing scope, clean-snapshot checks, accepted-tree proof and process-external Git ownership. The routine may choose valid acceptance structure for a new graph; it may not downgrade already sealed requirements or legacy/frozen qualification safeguards.

### V4 — Let an agent construct and repair a graph

**Scenario.** A graph-building node selects routine-defined nodes/templates and connects them into either a short chain or a fan-out/join graph. The decision is derived from supplied task data. Reject an invalid connection, then accept an authorized construction/repair and execute the new nodes to a declared result. Restart after expansion.

**Work across owners.** The receiving graph controller has a routine-selected construction contract over existing graph operations and explicit template definitions. Reuse `submit_graph_patch`/atomic command handling; do not add a second mutation transport. Code assigns canonical IDs and checks generic topology, capabilities, ownership and bounded growth. The routine declares semantic branch/rework choices; engine recovery owns crashes, leases, settlement and safe redelivery.

**Exit.** The complete graph definition and required receiving contracts exist before a producer is dispatched, even if a later branch is not yet instantiated. Unknown templates/contracts, dangling ports, forbidden cycles, invalid cardinality, excess growth, stale reads and capability escalation refuse atomically. No partial nodes or starts leak. A graph-building LLM cannot rewrite its own receiving contract to make an answer pass. Corrective work preserves exact failed-input linkage. A new routine can authorize a different construction pattern without a core stage-name branch.

### V5 — Move the reliable-plan preset in working increments

Use routine-owned contracts/templates/policies to express the existing reliable-plan behavior. The reusable preset is versioned data selected by a routine, not a universal implicit path. Keep the generic examples running in every increment.

| Increment | Complete behavior added | Acceptance and retirement |
|---|---|---|
| V5a | Plan → one batch → checks/review → declared result | Consumer contracts replace new-path family selection; compare intended old/new outcomes, not accidental node IDs. Retire equivalent new-run stage routing only after proof. |
| V5b | Two dependent batches → final checks/audit | Routine declares prerequisite and whole-feature evidence needs. Reproduce captured omissions and preserve current versus historical candidate identity. Move horizon/finalization defaults into preset data. |
| V5c | Failed plan/batch/audit → bounded amendment or correction → result | Routine declares replacement/refinement rules and completed-prefix obligations. Reproduce exact failed-lineage cases and foreign/stale negatives. Remove corresponding new-path compiler/callback special cases only when the replacement path passes. |

Each increment crosses authoring, compilation, dispatch, acceptance, recovery and readback. Do not migrate “all schemas” first and leave the existing compiler to guess their meaning. Generic engine primitives validate binding, provenance and allowed effects; they do not learn new reliable-plan stage names. Any truly custom deterministic semantic check is an explicit configured check, not an implicit branch in shared dispatch.

### V6 — Finish routing, remove duplicates, protect history

Make all supported newly authored graph routines use the common resolution/dispatch/acceptance path. Prove a contract-only edit and a topology-only edit in unrelated routines with no engine source change. Audit the named hotspots again: no business-family switch in shared prompt/submit/runtime/completion code; no role-prefix port inference on new graphs; no implicit audit/coding topology.

Legacy formats remain explicitly versioned. Isolate their interpretation rather than maintaining a second scheduler, runner stack or event store. Never auto-convert an active run or replay an old receipt under changed semantics. Preserve original source-pinned receipts and their known limitations. Retain only the compatibility code required for supported old readback/resume; list each remaining call site and retirement condition. Delete duplicate live producers/resolvers once all new-run callers have moved. Do not call the refactor complete while both old and new new-run implementations remain available indefinitely.

Add a narrow ownership/import gate: generic runtime/runners must not import preset family models or dispatch on preset stage names. Keep a reviewed legacy allowlist with explicit call sites; it cannot become a blanket exclusion. Run the existing architecture, storage/projection, transition and signal-routing gates as well.

## Durability and compatibility rules

The immutable run definition must capture routine graph/contracts, meaning and obligation references, template versions, and compiled binding identity. Recovery must not reread mutable routine files to decide what an earlier producer was required to emit. Store schemas once in canonical schema declarations, obligations in canonical requirement records, and refer to them from graph/exchange bindings. Use existing outbox, CAS and accepted-record mechanisms.

Existing `RoutineSnapshotValue` and port records are not sufficient merely by adding an unvalidated JSON dictionary. Introduce strict explicit versioned nested payloads where needed. Old envelopes, omission/null distinctions and serialized output stay unchanged; test original fixtures and every-split replay. Do not change SQL schema, add migrations, rewrite journals, remint receipts or rebuild the live database. Validate supported storage against disposable fresh databases. If an actual storage-layout change becomes necessary, stop and revise this plan before implementing it.

Old `decision-v1` remains a distinct historical protocol. A compatibility adapter may translate supported old *new-run authoring* into the common compiled representation where equivalence is demonstrated; it must not silently reinterpret already accepted events. Keep existing resume/lifecycle owners and explicit runner selection. No legacy fallback is selected after a new graph contract fails validation.

The five frozen model cases, oracle, authority, limits and stop rules remain untouched. They describe their existing protocol. Generic graph qualification needs its own deterministic cases; a future paid comparison needs an explicitly frozen, authorized protocol/card. Neither passing this plan’s tests nor preserving old cases authorizes another paid run.

## Fast iteration and proof discipline

Work by behavior, not by module. One builder may touch several owners for one narrow scenario; each function still has one responsibility. Keep one immutable exchange descriptor and typed return boundaries, not a central object that loads YAML, hydrates files, calls models, validates answers and mutates the graph. Independent review checks the receiving contract and public behavior, not just the builder’s selected files.

For every widening:

1. Choose one observable scenario and one counterexample. Use current public routes and native callback paths with real objects. Begin with a failing behavioral proof for the missing capability.
2. Implement the small complete path across its actual owners. Add no unused future framework or placeholder implementation of the next slice.
3. Verify the producer’s actual packet and tool schema, accepted/rejected callback, consumer value, public readback and source-pinned durable facts. Parse structured values; do not assert JSON whitespace or reproduce the implementation in tests.
4. Keep previous scenarios green. Record changed behavior, contract identity, proof command, elapsed time, source revision, deletion achieved, and remaining gap in a compact ledger.
5. If the path does not work, reduce the behavior surface or correct the owning boundary. Do not continue building later modules against imagined interfaces.

Use the existing context-driven scripted native transport, actual FastAPI integration harness, real Git/files, real disposable SQLite and injected clocks. No mocking/patching. A script derives fields/choices from the actual dispatched packet; it must not know a fixture-private schema or manufactured passing report. Scripted transport proves infrastructure, not model capability.

Native-transport probes use an injected scripted JSON-RPC endpoint, not a real provider connection. A test configured as a Codex Server boundary test must still fail if it attempts a paid model call. User-selected runner semantics remain explicit.

Suggested new joined suite: `tests/integration/test_routine_contract_exchange.py`, with small names such as `consumer_change_drives_prompt_submit_validation_and_handoff`, `stale_contract_refuses_before_start`, and `different_routine_changes_graph_without_engine_edits`. Extend existing focused tests where they already cover a boundary. Add deterministic accepted cases to `graph_qualification`; paid tests remain separate and opt-in.

Once the first new test exists, the basic edit loop is:

```bash
uv run pytest -n 0 tests/integration/test_routine_contract_exchange.py -k consumer_change
uv run pytest -n 0 tests/unit/test_graph_dynamic_contract.py tests/unit/test_decision_schema_consumers.py
uv run ruff check <changed-python-files>
uv run pyright
uv run python scripts/check_graph_projection_boundaries.py
```

The new test path and changed-file placeholder above are planned work, not commands already run. Add the affected callback/storage tests for the slice; do not treat this short list as a substitute for the required final gates.

Timing targets guide decomposition: pure cases under one second; the initial two-node joined case under ten seconds; a compact V0–V2 matrix around thirty seconds. These are design goals, not replacement watchdogs. Record actual times; profile if they drift. Prepare an immutable schema once per operation while checking every value. Never solve slow iteration by skipping checks or increasing frozen model budgets.

During edits, run the new focused case, affected owner tests, Ruff/type checks and relevant permanent boundary checks. Use `make test-changed` where its coverage map is reliable. Run `make test` on held source at coherent checkpoints after V2, V4 and V6, and when new failures justify it; do not rerun a thirteen-minute full gate after every field edit. If committing, the mandatory pre-commit full gate is the gate—avoid a redundant full run immediately before it. All failures still must be fixed; no bypasses, suppressed tests or silent dependency skips.

At ninety minutes without a demonstrable thin path, review slice size and ownership before continuing. Two failed correction cycles on the same acceptance scenario trigger a design review, not a third broad rewrite or model probe. These are review checkpoints, not promises that a slice finishes in ninety minutes. Track engineering, focused proof, full gate and coordination elapsed time separately; record unknown time honestly.

## Acceptance checklist and first work order

The refactor is accepted only when all of these are observed:

- A receiver-only routine change changes the producer’s actual context, tool content schema, validator and consumer binding consistently.
- Contract identity/version, meaning, constraints and effective choices survive staging, rejection, bounded repair, restart and replay without a hidden second specification.
- At least three substantially different routine graphs work: a read-only exchange, a fan-out/join or deterministic graph, and an effectful checked/reviewed graph. An agent can construct a permitted new topology from routine definitions.
- Payload contracts and graph changes require routine data edits, not Python family/role/stage additions. Multi-output ports are bound independently.
- Generic structural, effect, provenance, budget, ownership, finalization and lifecycle safeguards remain enforced. Semantic evidence/recovery choices are routine policy.
- Reliable-plan is an explicit selectable preset through the common path; duplicate live special-case producers are retired, and remaining legacy call sites are listed.
- Historical fixtures/storage/receipts remain exact, the required regression/static gates pass, and the real-model hold remains active.

**Start with V0 only.** Its first work order is the consumer-owned `{topic: string}` exchange through real create/start/submit/consume/readback, plus one invalid answer. Deliver that proof, its ownership map, and the changed-source diff before widening. A collection of new contract classes without the working exchange is not a completed slice.

## Audit and baseline scope

Audited checkout: `/Users/peter/code/task-world/worktrees/graph-only-cutover`, source diff `c21823073f9d1e0acfb911abc7c0f5ab94fa4325fce06535167739056a135dc6`. The existing held baseline passed 6,833 default Python tests, 488 graph qualification tests and 516 UI tests. That is evidence for the current code, not for this proposed refactor. This task performed source inspection and one real-object configuration probe; it did not implement the refactor, restart the live server, run paid models or repeat the full test suite.

Update `docs/ARCHITECTURE.md`, routine authoring examples and `AGENTS.md` when each new public authoring/runtime behavior lands, so documentation no longer implies every task must take the same builder/verifier path. Do not rewrite old failure reports as successes.
