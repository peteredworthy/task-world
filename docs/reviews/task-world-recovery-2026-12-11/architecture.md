# Task World should run a versioned program

[Report](index.html#plan) · [Reproduced handoff failure](handoff.md) · [Source and history](evidence.md) · Proposed design for `faa10c1b3`

**A routine defines what can happen. A run records what did happen. A plan is the part of the routine that has been decided so far.**

A fixed routine can produce all its work up front. A dynamic routine leaves some decisions open. When evidence arrives, a planner can resolve one of those decisions. Both paths produce the same kind of executable work. A runner should be able to execute it without knowing how it was planned.

[Ownership](#who-gets-to-decide) · [Step structure](#what-the-compiler-hands-to-the-engine) · [Diagnosis](#which-loop-should-run) · [Refactor order](#how-to-change-the-code)

## Where the design split

The [September design](../../intent/31-decision-runtime/architecture.md) put mechanical consequences in code. The [November proposal](../../intent/32-routine-defined-contracts/refactoring-plan.md) would let each receiver define what its producer owes. Keep both ideas. The gap is how an application rule survives the trip through the running system.

| One question | Who answers it today? | How to catch the split |
|---|---|---|
| Which checks belong here? | [Plan policy](../../../src/orchestrator/graph/implementation_plan.py#L138), [prompt overrides](../../../src/orchestrator/graph_runtime/prompts.py#L803), [review instructions](../../../src/orchestrator/graph/verification_decision.py#L357) and [conditional matching](../../../src/orchestrator/graph/decision_support.py#L519) | Change one required invocation. Can the old one still pass by being mentioned in prose or omitted? |
| What can an escalation planner return? | [Node construction](../../../src/orchestrator/graph/commands/task_units.py#L236) deliberately omits inputs because [protocol selection](../../../src/orchestrator/graph/decision_support.py#L947) uses the snapshot edge. [Prompt code](../../../src/orchestrator/graph_runtime/prompts.py#L1125) reads the history separately. | Adding read access to the history must leave the reply type and write permissions unchanged. |
| What failed? | The [graph](../../../src/orchestrator/graph/verification_decision.py#L1731) grades all findings. Two [prompt paths](../../../src/orchestrator/graph_runtime/prompts.py#L1863) reconstruct different answers. | [A17](handoff.md) isolated a single F. The reviewer received it. The builder got an empty list. |

**The common error is letting each consumer reconstruct meaning from partial data.** A summary loses obligations. An input edge doubles as a protocol switch. Instructions repeat executable rules. Adding another prompt paragraph leaves those competing interpretations in place.

## Who gets to decide?

| Owner | Decides | Produces |
|---|---|---|
| Routine author, in versioned YAML | Required results, evidence, allowable scope, checks, dependencies, review thresholds, decisions left open and terminal conditions | Strict, typed definition plus validated run inputs. A named preset can supply explicit defaults. |
| Coding preset, pure Python | How a declared coding task expands into a builder, candidate, checks, fresh reviewer and revision loop | Explicit steps and edges, each traceable to an author declaration or versioned preset rule. |
| Agent | Which permitted work to propose, how to implement it, or how evidence bears on an assigned criterion | A proposal, work product or grade with stated reason and citations. |
| Graph domain, pure Python | Whether a proposal is legal, a record applies, a grade meets its frozen threshold and the next transition is justified | Validated operations, assessments and proposed events. |
| Runtime and existing event transaction | How to fetch bound records, own processes, execute commands, check current authority and publish accepted effects once | Exact inputs, receipts and durable events. |
| Prompt and runner adapters | How to express supplied data and return an answer on the selected transport | Role-specific packet, submission tool and delivery receipt. |

**Placement rule.** If a different routine could reasonably choose differently, put the choice in its definition. If repeating a pattern by hand would be error prone, put its expansion in a named, versioned preset. If violating a rule could corrupt any run, enforce it in the engine. A prompt can explain a decision. Changing prompt wording must never change the valid answers or the effects they authorize.

The routine selects the preset version and supplies its parameters. Expand its defaults into the frozen run definition with their source locations. Later execution never looks up the latest preset. Reject conflicting declarations, unavailable mandatory evidence, unknown fields and incompatible consumers as early as they become knowable. Avoid an expression language in YAML. A genuinely new algorithm belongs in a tested Python function or a declared executable step.

## What the compiler hands to the engine

Use the current graph as the executable representation. Each executable instance needs a durable link to the resolved rules that produced it. This example shows the proposed fields for a revised builder.

```text
Origin       feature routine v2 / coding preset v1 / implement task
Identity     restore quota / revision 2 / builder
Wait for     revision opened on candidate 1
Read         original requirements, candidate 1, failed findings,
             check receipt and file state for candidate 1
Return       work result under the frozen reply contract
May do       edit the granted paths, submit a candidate
Next         check candidate 2, review it independently, decide the unit
```

- **Dependency.** A state edge says when the step may run. An input edge says which records it consumes. [Both exist](../../../src/orchestrator/graph/models.py#L593). The task unit owns revision transitions. No backwards dependency edge or second scheduler is needed.
- **Data.** Extend [node and port declarations](../../../src/orchestrator/graph/models.py#L317) with the resolved contract identity. Reuse [input bindings](../../../src/orchestrator/graph/models.py#L580) for concrete sources. Keep the run, declaration, instance and creating decision traceable even when two tasks share a title.
- **Protocol.** The reply contract drives the existing [submission tool](../../../src/orchestrator/runners/types.py#L205) and validation. Display labels and input presence never select it.
- **Effects.** The routine requests capabilities. [Platform handler constraints](../../../src/orchestrator/graph/contracts.py#L62), operator grants and current ownership bound what is allowed. A planner can narrow these rights. It cannot widen them.

Keep the dependency direction explicit. The coding compiler uses graph operations. The generic scheduler, reducers and prompt renderer have no dependency on the coding compiler. Compile the allowed continuation templates at launch. After an agent proposes a template and parameters, pure graph code validates and instantiates them. Record the resulting operations. Replay reads accepted events without running a planner or the latest compiler.

## Follow one piece of work

1. **Compile.** Resolve the receiving input contract, including meaning, allowed answers and obligations. A terminal result is also a receiver. A producer with incompatible receivers needs an explicit transformation. Record the resolved definition and its source version. A preset update cannot change an existing run.
2. **Expand.** Fixed inputs or an accepted planner choice instantiate the same template. Record the parent decision and evidence IDs. Validate scope, dependencies, ownership and outstanding obligations atomically. A planner can add future work only within its granted scope. It cannot erase failed requirements, rewrite accepted history or declare itself finished.
3. **Bind.** Resolve the exact inputs for this task, revision and candidate. Keep the reply protocol, input dependencies and permitted effects separate. Freeze the binding before admitting the execution. A missing required record blocks here. A stale binding cannot silently retarget its answer.
4. **Execute.** Render the role’s allowed evidence packet, prompt and submit schema from that binding, or invoke an approved command. Capture what crossed the boundary. Keep one accepted record per fact and refer back to it by ID.
5. **Accept.** Check the answer against the same binding. Recheck the live lease, snapshot, ownership and permissions at the effect boundary. Stage, settle and publish through the existing transaction. A valid submission can contain a failing verdict. A passed task can leave the run unfinished.
6. **Continue.** A pure transition consumes accepted facts. It can release work, request a revision, open a planning decision, wait for the operator or finish. The existing scheduler runs what is ready. Finalization checks quiescence and commits the exact accepted tree for a writing routine.

A **definition** says what would count. A **binding** says which facts the engine selected for this attempt. Delivery requires a separate receipt. **Authority** says whether an effect is still permitted now. Even an identical Git tree under a superseding snapshot can invalidate the old authority. Preserve [that counterexample](../../../tests/integration/test_graph_final_audit_source_ownership.py#L169).

## Which loop should run?

| What changed? | Owner and response | Identity to keep |
|---|---|---|
| Malformed answer | Submission boundary returns precise validation errors within the allowed repair policy | Same question and binding |
| Command timed out or runner died | Runtime settles the old owner before any authorized retry. Block if uncertain. | Same intended work, new execution ID on retry |
| Builder left partial work | Task unit retains a checkpoint. Record incompleteness without fabricating a review. | Unit and checkpoint source |
| Candidate violated its own requirement | Wait for assigned evaluators. Reopen that unit with all applicable findings. Escalate on exhaustion. | Same task, next revision, new candidate |
| New evidence changes remaining work | Planner chooses a permitted continuation and cites the evidence. Compile only that addition. | Accepted predecessors and outstanding duties |
| Required input was unavailable | Binding owner identifies the absent or inapplicable record. Repair the handoff before spending another start. | Exact consumer and missing source |
| Product intent is ambiguous | Ask the operator for the missing policy, record the answer and bind future work to it. | Original question and affected scope |

An execution retry must never consume a semantic revision by accident. A revision must never turn into a new task just to avoid an exhausted limit. Keep the operator’s allowance separate from these transitions.

## Example — one feature, several planning rounds

Use [Versioned File Workspace](../../graph-approach/complete/big-comparison/spec.md#L78). This is a proposed experiment. The results below are illustrative.

**Known at launch.** Restoring over quota must return HTTP 413 without changing trash, file contents or version history. Declare those facts once. Bind the public probe and independent final grader separately. Only the public probe feeds planning.

**Round 1.** The planner chooses how to split implementation after inspecting the repository. The compiler creates scoped work, checks and independent review. It can schedule read-only investigations in parallel and join their results before releasing a writer.

**Round 2.** A deterministic inventory of the accepted work shows whether trash and version restore use a common mutation path. With a shared path the planner may choose a shared guard. With separate paths it can request two inspections, compare the findings and propose where to enforce quota. Require its decision to cite that inventory.

**A revision inside round 2.** The public probe runs successfully and reports `{status: 413, trash_entry_preserved: false}`. Its typed observation is valid. The declared product check fails. Reopen the quota task with the exact evidence. A new plan would be the wrong response to this failure. A crash producing no valid observation would require runtime recovery.

**Round 3.** After the quota task passes, the planner uses the accepted mutation paths and remaining obligations to choose the integration work for tags, moves and copies. If no choice remains, continue deterministically. Test two input histories that differ in an observation and require a meaningful change in selected work. Calling a planner more often proves nothing by itself.

**What survives a plan change?** Every terminal obligation needs a subject, the evidence relationships it requires and a supersession rule. Extend the [existing report selection](../../../src/orchestrator/graph/commands/final_gate_policy.py#L369) and [plan applicability](../../../src/orchestrator/graph/semantic_applicability.py#L331). One pure query returns applicable records or a precise blocker for scheduling, handoff and completion.

Accept A and B. Add required work C before the A+B audit returns. Keep A and B accepted. A late A+B pass cannot close A+B+C. Require C and an audit covering the resulting tree. An unrelated event alone must leave valid evidence applicable. Repeat both after restart.

## How to change the code

Start inside a real revision loop. It already has a producer, two different consumers and an observable failure. This replaces the tiny example proposed as the November starting point. Keep its unrelated read-only case as a test that the solution generalizes.

### 1. Give the graph sole ownership of failed findings

Extract the assessment from [verification_decision](../../../src/orchestrator/graph/verification_decision.py#L1687). A pure function takes frozen obligations, linked findings, thresholds and required receipts. It returns outcome and reasons keyed by source declaration, candidate and evidence. Reuse the same rule for acceptance and reading an accepted typed judgment. Verify the exact report, judgment, producer, request and candidate links. Keep the stored verdict authoritative. A conflict is a read error.

Expose this through the public graph query used by [revision feedback](../../../src/orchestrator/graph/projection_queries.py#L1976). Delete grade comparisons in both prompt paths for typed judgments. Render different detail for each role from the same assessment. Keep earlier findings distinct from current proof. Historical report-only records retain their known limits. A broken required judgment link must block dispatch with its missing ID.

**Exit.** Pass the [A17 counterexample](handoff.md), mixed B/F thresholds, a failed check with all grades passing, a missing link and cold replay. No new stored copy of the truth.

### 2. Give one exchange one definition

Take one existing builder → verifier → revised builder cycle through the normal API. Freeze a typed receiving contract, protocol and source identity with the run. Keep selection pure in `graph`. Resolve record IDs there, hydrate permitted bytes in `graph_runtime` and render with `runners`. Use the existing [submission boundary](../../../src/orchestrator/graph/commands/boundary.py#L1266) and [completion checks](../../../src/orchestrator/graph_runtime/completion.py#L640).

Produce a record of the handoff while rendering. For each mandatory or optional item identify its source, recipient and form (full, summary, reference or omitted with reason). Block before admission if required material cannot be supplied as promised. Keep protected artifacts access-controlled. Link their hashes and the actual sent payload digest when available. Remove [summary reconstruction](../../../src/orchestrator/graph_runtime/prompts.py#L1356) for this path.

**Exit.** Change one receiver field. The question, submit schema, rejection, accepted value and downstream packet change together. Verify the actual transport and callback. Restart mid-exchange. Reject old answers against new bindings. Adding history to escalation leaves its recovery reply type intact.

### 3. Extract the coding preset

Use a strict, opt-in routine version. Start with the known two-file dependency. Specify paths, required checks and terminal duties once. Separate the deliberate bad draft from product criteria. Compile the fixed and later-planned forms into the same operations using [existing construction](../../../src/orchestrator/graph/reliable_plan_horizon.py#L307) and [patch acceptance](../../../src/orchestrator/graph/commands/patches.py). Emit explicit evidence dependencies and protocol choices. Preserve independent review of ambiguous work.

**Exit.** Change one approved check argument in routine data. The old receipt cannot qualify. The exact new invocation reaches scheduling, execution, review and final acceptance. Renaming the routine or rewording instructions changes none of that. Retire [ID-based selection](../../../src/orchestrator/graph/compiler.py#L1439), stage-based reply inference and prompt policy overrides for the new version. Prove the same exchange on a read-only, non-coding routine with no synthetic final audit.

### 4. Make a command a producer, then let the plan grow

Use [supervised command execution](../../../src/orchestrator/graph_runtime/check_execution.py#L143) for an approved, bounded, read-only transformation in a disposable checkout. Validate output against the receiving contract. Bind the invocation, inputs, snapshot, result and receipt. An observation can describe a product failure. A mandatory gate still controls acceptance. Remove prompt instructions to transcribe logs. A deterministic-only path consumes zero model starts.

**Exit.** Prove the three rounds above, both branches, A+B+C, invalid output, timeout, stale receipt and duplicate delivery. Interrupt a check, submission and final commit separately. Require owner settlement, replay equivalence, one writer and one accepted commit. Score the [56 independent tests](../../graph-approach/complete/big-comparison/acceptance/test_acceptance.py) on the exact committed tree without manual rescue. Keep [model qualification](evidence.md#feature-release-experiment) separate from scripted proof.

### Keep the migration small

- Keep the existing scheduler, [SQL transaction](../../../src/orchestrator/graph_runtime/store.py#L2678), immutable projection, leases, lifecycle and [finalizer](../../../src/orchestrator/workflow/graph_finalization.py). Preserve the explicit runner selection and fresh context for every phase.
- Use pure functions and frozen values behind existing public module APIs. A compiler cannot run commands. A renderer cannot query extra history or decide pass/fail. A runner cannot publish graph effects itself. Enforce this with dependency checks plus the change-one-input tests above.
- Pin active and historical runs to their recorded semantics. Compare old and new derivations offline, with one writer. Retire each superseded branch for new runs as its proof passes. Roll back by disabling new launches of the preset. No database reset, second engine or reinterpretation of past events.
- Defer UI and allowance changes. An optional ordinary overage including 0% belongs at admission. Sealed evaluation caps stay fixed.
