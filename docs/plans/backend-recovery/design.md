# Backend recovery · design decisions

Part of the [implementation plan](../2026-12-11-backend-recovery.md). The coding decisions below describe the opt-in preset. Older runs keep their frozen definitions.

## A small program with no coding assumptions

This YAML illustrates the data contract. The loader accepts either `steps` or a strict `graph` definition. See the [executable routine](../../../routines/compare-inventories/routine.yaml) for the full form.

```yaml
routine:
  id: compare-inventories
  name: Compare two inventories
  graph:
    version: 1
    contracts:
      inventory:
        meaning: Names present in the supplied inventory
        schema:
          type: object
          required: [names]
          properties: {names: {type: array, items: {type: string}}}
          additionalProperties: false
      difference:
        meaning: Names only in the first inventory
        schema:
          type: object
          required: [missing]
          properties: {missing: {type: array, items: {type: string}}}
          additionalProperties: false
    nodes:
      before: {kind: command, binding: inventory-before, output: data}
      after:  {kind: command, binding: inventory-after, output: data}
      compare:
        kind: agent
        agent: inventory-reviewer
        inputs:
          earlier: {from: before.data, contract: inventory}
          later:   {from: after.data, contract: inventory}
        output: data
    result: {from: compare.data, contract: difference}
```

The named agent is a configured identity. Supply it in the fixture and select its runner explicitly. The two commands are approved read-only bindings. The input ports name and type each result. The terminal result is itself a consumer. Switch `compare` to a bound difference command, retaining its ports. The new definition must run without an agent. For the wider test, use agent readers, a comparison command, then a reporting agent.

Start with one named object output per producer. Map that logical output explicitly to the existing [semantic artifact carrier](../../../src/orchestrator/graph/models.py#L774). Extend [port validation](../../../src/orchestrator/graph/contracts.py#L48) and joins to accept it. One output feeding multiple receivers must resolve to one identical effective contract. Require an explicit adapter when they differ. No expression evaluator or arbitrary shell substitution in YAML.

## Five operations with narrow responsibilities

These are function boundaries. Implement them behind existing public package APIs. Use frozen typed values, injection for effects and the existing event transaction.

| Operation | Returns | Must stay independent of |
|---|---|---|
| `compile(routine, typed inputs)` | Definition, fixed operations, allowed templates, declared results and obligation sources | Network, filesystem, current graph state |
| `bind(definition, instance, projection)` | Required receiver contract, concrete input records, evidence, choices, effect request or named blocker | Text rendering, process creation |
| `assess(binding, submitted value, receipts)` | Accepted fact, validation rejection, failed obligation or missing evidence | Looking up newer definitions, agent prose outside declared fields |
| `expand(template, proposal, current facts)` | Validated operation set and changes to remaining duties, or a reason for refusal | Executing the work, assigning itself permissions |
| `resolve_obligations(definition, projection)` | Current subjects, applicable evidence and missing or invalid duties | Runner, prompt text, an earlier completion flag |

The scheduler decides readiness. The runtime performs I/O. The graph command boundary checks current authority before accepting each effect. A binding freezes a question. A live lease grants temporary execution rights. A data dependency conveys neither permission nor a reply protocol.

### One launch path

- Replace [CLI key/value interpretation and direct persistence](../../../src/orchestrator/cli/runs.py#L146) for supported online runs with a thin API client. Support typed JSON config and field-aware flags. Keep any offline facility explicit. The direct HTTP request must validate with the same declared types. No blanket conversion of numeric-looking strings.
- Resolve committed routine, typed inputs, preset version, result and runner requirements once in [run creation](../../../src/orchestrator/api/routers/runs.py#L650). Validate the effective definition before consumption of a grant. Save the definition and validated launch choices with the run. The [driver](../../../src/orchestrator/workflow/graph_driver.py#L693) seeds that same definition. Recheck workspace and current permissions at start. Configuration drift requires an explicit new run or authorized future change.
- Preserve the [qualification endpoint](../../../src/orchestrator/api/routers/runs.py#L741). Extend its versioned scenario selection for the new coding preset. Bind the server-issued single-use grant to the exact supported version, source and model assignments. Never use the legacy default or a decision-v1 grant as proof for a new contract. Consume the grant in the same transaction that creates the run. Reject mismatched or spent authority. Keep existing sealed evaluation inputs, limits and [evaluation authority](../../../src/orchestrator/graph_runtime/evaluation_authority.py#L406) separate. Read-only examples need only their actual permissions.
- Keep operator choice, role profiles, scoped tools and fresh contexts. Pin the actual resolved agent configuration and model per dispatch. Explicitly refuse unsupported required capabilities before starting that work. No silent runner replacement.

### One exchange

1. Resolve contract identity from the consuming port. Include schema, meaning, thresholds, required evidence, choices and permitted effects in its versioned digest. Each node has an explicit handler and reply type. Adding history to [escalation](../../../src/orchestrator/graph/commands/task_units.py#L241) must leave its reply type unchanged.
2. Persist a typed binding before model admission. Record run, source definition and instance, unit, revision, execution, graph position, port → edge → producer → record, snapshot and approved invocation identities. Distinguish logical candidate IDs from immutable record IDs. Bind current proof and historical context separately. Recheck live ownership after checkout waits and at publication.
3. Hydrate authorized bytes through `graph_runtime`. One immutable input drives [submission tools](../../../src/orchestrator/runners/types.py#L190), role instructions, validation and the consumer. The renderer formats it without querying extra history, grading or inventing policy. Reuse the existing submit callback, [staging and witnessed completion](../../../src/orchestrator/graph/commands/boundary.py#L1266). Reject invalid submissions before publication. Repeat delivery returns the same acknowledgement. A different answer cannot overwrite an accepted one.
4. Record selected, rendered, sent, acknowledged and cited evidence separately as observed. Include source IDs, disposition and omission reasons. Persist protected artifact references and digests for the actual packet and adapter payload, including any host-command additions. Keep sensitive values out of public summaries. Record turn IDs when supplied. Report unavailable when unobserved. A prompt digest alone cannot prove receipt or understanding.
5. For large files, offer a scoped exact-snapshot read through an existing authorized tool or isolated read-only checkout. Record the retrieved file identity, range and digest. Never silently trim mandatory instructions or substitute the current shared checkout. Before admission, refuse unavailable mandatory evidence. At acceptance, require receipts for reads the contract explicitly demands.

### Commands produce results

A data command accepts one schema-validated JSON object keyed by input port on stdin. Run a versioned, approved executable and fixed arguments with declared environment, timeout, output limit and snapshot in a disposable workspace. Capture stderr separately. On exit zero validate exactly one JSON object from stdout. Reject an invalid shape, oversized output, timeout, crash or stale snapshot. Publish the output and exact invocation receipt together, once, after process settlement. Retain failure diagnostics separately.

Reuse [check supervision](../../../src/orchestrator/graph_runtime/check_execution.py#L143) and [checkout ownership](../../../src/orchestrator/graph_runtime/check_ownership.py#L36). A distinct handler produces data. The existing mandatory check remains a gate. A command can successfully observe `{"status":413,"trash_entry_preserved":false}`. The reported behavior fails the restore requirement. Its observation remains usable for a repair. A command crash yields no observation.

## Where coding policy goes

The [coding preset](../../../src/orchestrator/config/coding.py) distinguishes a task requirement, written as a string, from a product goal with `review: feature`. In the [shipped YAML](../../../routines/feature-delivery/routine.yaml) the spec is a product goal. A [fixed routine](../../../routines/feature-delivery-fixed/routine.yaml) can still give precise task requirements. Both use the same expansion.

| Field | Meaning |
|---|---|
| `objective` | Observable outcome for the assigned task. This becomes the local criterion for a contribution to a feature. |
| `covers` | Requirement IDs to which the task contributes. The graph verifies the IDs. |
| `unassigned` | Requirements with no accepted work assigned. Planning may request audit when this proposal covers the last unassigned ones. |
| `remaining` | Unassigned requirements plus feature goals still needing a whole-tree verdict. Seeing an empty assignment backlog cannot establish completeness. |
| `finish` | Request whole-feature checks and audit after this task passes. |
| `failed_audit` | Failed record ID, reviewed coverage digest and reason. The corrective planner must cite it. The worker and reviewer receive the same finding. |

The [task compiler](../../../src/orchestrator/graph/delivery.py) generates the local checklist and rubric from the same criterion. The full spec remains context. Grades count only for their own candidate and assigned work. The independent audit inspects the current tree, including interactions across tasks, against the original requirements. A pass is valid only for the current coverage and exact sources.

### How the graph grows

One decision adds optional read-only inspections, one writer, required checks and an independent reviewer. The graph chooses the predecessor and declares the check bindings. The planner receives the required dependency, available evidence and number of decisions left. It can name work that was unknown when the run started. This version appends to accepted work. It does not replace earlier accepted tasks or authorize concurrent writers.

The transaction accepting a negative review opens one new question when the frozen routine permits another decision. A passing integration command can still be followed by a failed audit. A failing integration command can start a correction immediately. If the two run concurrently, the failed command owns that correction. A late audit stays in history and cannot change a dispatched question. An audit for an older tree can never close the current one.

The planner chooses the correction. The graph validates its scope, evidence, dependency, unique key and progress. Reusing a completed objective with the same scope and coverage under a new key is rejected. A different formulation can still disguise repeated work. Check the substance of each decision during independent review.

### Decide which work to repeat

| Observation | Response |
|---|---|
| Bad answer shape | Return field errors under the same contract and supported repair policy. |
| Missing mandatory evidence | Block at the exact input. Never ask an agent to manufacture a receipt. |
| Runner interruption | Settle the old execution. Resume staged effects or retry authorized work under the same revision with a new execution ID. |
| Partial builder output | Keep the checkpoint and distinguish it from a graded submission. |
| Candidate fails its assigned obligation | Wait for evaluators. Reopen the same unit from that candidate. Preserve all reasons and source links. |
| Accepted work reveals an unassigned interaction | Open a planning decision for the remaining scope. Do not replay accepted work. |
| Final integration or whole-feature audit fails | Preserve earlier work. Bind the exact finding to a new decision. Repeat checks and whole-product review on the repaired tree. |
| No authorized planning decision remains | Pause with the exact finding and no commit. Fixed work cannot silently grow. Resume cannot grant more planning authority. |

### When evidence still counts

Resolve each duty against its declared subject and replacement rule. Return the exact applicable record IDs, causal chain, or blocker. For a repaired dependent, prove the accepted predecessor → original lease → first candidate → revision event → new lease → accepted candidate chain. Verify file states and snapshot identities at each hop. Earlier drafts explain ancestry. Only current proof satisfies product checks.

Compute a coverage digest over the effective obligations, selected subject records, causal dependencies and current snapshot authority. Exclude unrelated activity and raw global event position. Recheck it at scheduling, binding, gate acceptance and the [close decision](../../../src/orchestrator/graph/commands/lifecycle.py). Serialize closure against growth. A winning amendment invalidates affected terminal proof. A winning close seals growth. Before the [commit](../../../src/orchestrator/workflow/graph_finalization.py), require the same sealed coverage and exact accepted tree, settled owners and no remaining work. Recover an existing matching commit after interruption.

## Compatibility and retirement

Add a strict versioned alternative at [routine loading](../../../src/orchestrator/config/models.py#L757). Explicitly evolve the [snapshot](../../../src/orchestrator/graph/models.py#L669), event payload validation, [submission contract](../../../src/orchestrator/runners/types.py#L205), checkpoint reader and public exports together. Keep the program version separate from the old `decision-v1` protocol. Preserve the [fixed-step guard](../../../src/orchestrator/graph/compiler.py#L132) and frozen legacy decoders. No silent fallback or regrading historical results.

Keep one writer, one lifecycle and one store. Use bounded versioned records with content-addressed artifacts for large values. Validate projection rebuilds, current-format journal bootstrap and checkpoint replacement. No schema reset, migration framework or parallel executor. Route by frozen version at the entry point. Remove obsolete branches from the new path at each merge. Prove that with import checks and behavioral tests that change one definition at a time.
