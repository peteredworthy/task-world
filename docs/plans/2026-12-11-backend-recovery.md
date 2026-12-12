# Restore Task World’s backend

**Revised 12 December 2026 · Keep feature delivery opt-in.** The job is to give Task World a feature, walk away and come back to a tested commit. It needs to change its plan as it learns. Independent delivery remains unproven.

**Current result.** [Both original failures now pass their regression tests](../reviews/backend-recovery/review-repair.md). The next proof is [a blind delivery](backend-recovery/acceptance.md#blind-delivery-trial).

The [December 11 report](../reviews/backend-recovery/requirements-ledger.md) covered a different revision. Its script knew the solution, chose the stages and awarded the grades. Passing 56 tests demonstrated the quality of that particular commit. It could hide a reviewer being asked to grade unfinished work and a graph getting stuck after an accurate negative audit.

## Who decides what

| Decision | Owner | Evidence required |
|---|---|---|
| What should the product do? | The operator supplies the committed spec. [Routine YAML](../../routines/feature-delivery/routine.yaml) declares scope, review level and mandatory checks. | Frozen source, definition and approved commands. |
| What should change next? | The planner proposes one testable contribution. The [preset](../../src/orchestrator/config/coding.py) validates its scope, dependencies and references. | Current tree, open goals, accepted work and any new finding. |
| Did this task pass? | A fresh reviewer grades the local objective. The [graph](../../src/orchestrator/graph/verification_assessment.py) applies thresholds and mandatory checks to that candidate. | Same candidate for every check and grade. A local failure revises only this task. |
| Do we need a different plan? | The [graph](../../src/orchestrator/graph/delivery.py) decides when to ask. The planner decides how to fix the gap. The [compiler](../../src/orchestrator/graph/compiler.py) appends accepted work once. | A concrete finding on the reviewed tree or a request for the next contribution. |
| Is the feature complete? | A fresh auditor judges the entire tree. The graph accepts only a current pass with all applicable evidence. [Finalization](../../src/orchestrator/workflow/graph_finalization.py) records the exact commit after work settles. | Current audit, checks, review records, candidate ancestry and no outstanding work. Merge remains a separate choice. |

**The planner can request an audit. It cannot pass one.** A prompt presents the contract the graph froze. It cannot change the criteria, grant a retry or make work complete.

### Example

A task adds version restore. The local reviewer can accept restore with its tests while quota handling is still open. If the whole-feature audit later finds that restoring a file can exceed quota, the graph keeps the accepted work. It sends the finding and reviewed tree to a new planning decision. The correction gets its own checks and local review. Only a fresh audit of the changed tree can authorize completion.

## Delivery order and stopping rules

1. **Keep local and product evidence separate.** [C1](../../tests/integration/test_delivery_task_acceptance.py) must reject a real local omission even when the command passes. The repaired first task must pass before the second exists. A feature can have work assigned and still be open.
2. **Recover from a wrong finish decision.** [G6](../../tests/integration/test_delivery_review_repair.py) must produce one correction for a failed audit and preserve earlier accepted work. Verify replay, stale evidence, [both result orders](../../tests/integration/test_delivery_integration.py) and a stop with the exact finding when no more decisions are authorized.
3. **Test an unscripted delivery.** Follow the [blind trial procedure](backend-recovery/acceptance.md#blind-delivery-trial). Only the operator-selected runner gets the job. Give it the product goal and public checks. Keep solution files, prescribed milestones, expected verdicts and protected tests out of reach. Preserve every attempt, including pauses.
4. **Try to disprove the result.** Independently grade the committed tree. Review what new observation actually changed each later decision. Repeat on a different project using the same preset. A successful single-pass feature proves that delivery only. Do not force extra planning calls to hit a number.
5. **Switch defaults only after demonstrated reliability.** Require three consecutive unattended workspace deliveries on the same backend, routine and settings, plus the independent transfer exercise. Keep the existing default if evidence is missing. No automatic retry of paid trials.

## What counts as recovered

| Proof | Evidence |
|---|---|
| General runner | Mixed and command-only examples still branch, join and return correct typed results. |
| Architecture | C1, C6, G2 and G6 verify local and feature ownership, rule changes, equivalent expansion and actual repair. |
| Feature delivery | Real decisions change the executed work after at least two fresh observations. The operator receives a commit without rescue. |
| Correctness | That commit passes the app suite, 56 independent checks and a real application restart. |
| Reliability | The repeated trials and interruption tests preserve progress, leave no live owners and expose genuine blockers. |

**Where to look** · [Design](backend-recovery/design.md) · [Acceptance cases](backend-recovery/acceptance.md) · [Operator guide](../reviews/backend-recovery/operator.md) · [Original trial history](../reviews/backend-recovery/release/attempts.md)

<details>
<summary>Original engineering work orders</summary>

The following build sequence is retained for context. Use the decisions and release criteria above for the current revision.

### 0. Establish the release test

**Deliver** a repeatable test command that starts a disposable backend, discovers a committed routine and uses the same HTTP calls an operator will use. Capture actual runner inputs and independently grade the resulting files. First exercise today’s fixed routine and the typed revision path as controls.

Freeze the [workspace inputs](backend-recovery/workspace-inputs.json) and the independent grader outside the operator’s repository. Register all [release cases](backend-recovery/acceptance.md) up front. Record baseline gaps as open. Add each failing regression before changing its owner. Keep the normal test gate green at each merge. The separate release check must refuse missing, skipped or stale evidence.

**Exit** — Another checkout can reconstruct the fixture. A missing feature fails a product assertion. A run marked completed without required evidence fails the harness. No private factory can rewrite the shipped definition in a release case.

### 1. Establish one ordinary launch and one exchange

**Deliver** an opt-in version of the routine format and a shipped read-only routine. A producer offers a fact. A consumer uses it. Change one required field on the receiving input. Follow the new rule from YAML to the actual runner, through rejection of the old shape, to the accepted record and consumer.

Route the supported CLI through the API. Validate the effective typed config before saving a run or consuming launch authority. Seed from that frozen definition. Reuse the current submit callback and event transaction. Fix incorrect receipts for oversized reviews and long IDs at this boundary.

**Retire** separate config interpretation, stage-based answer inference and prompt-summary reconstruction for this path. Keep legacy contracts explicit.

**Exit** — [Launch and exchange tests](backend-recovery/acceptance.md#launch-and-exchange) pass through a real local runner transport, cold restart and replay. Changing a permitted input leaves effect permissions and reply protocol unchanged.

### 2. Make deterministic work a producer

**Deliver** a supervised command that consumes typed inputs and publishes a validated observation. Use the same edge, artifact, retry and binding rules as an agent. Preserve separate mandatory pass/fail checks.

Ship a non-coding example. Two read-only steps examine different inputs. A command combines the results. An agent uses the joined result. Replace the agent with a command through routine data and run again. Add one deterministic conditional so known choices require no planning call.

**Retire** log transcription by agents and synthetic coding gates on read-only results. **Exit** — [Data-flow tests](backend-recovery/acceptance.md#data-flow) pass. A command-only run spends zero agent starts. A crash publishes no result. A successful observation of a failed product remains available to its consumer.

### 3. Compile the coding workflow once

**Deliver** a shipped `feature-delivery` routine on the same execution path. Start with two known dependent changes. The preset expands a work declaration into builder, candidate, required checks, independent review, revision policy and final duties. Compile the known ordering and required invocations. Keep trial-only instructions out of grading criteria.

Use the existing assessment for both recipients. Validate every original check binding. Preserve the whole chain when the dependent task itself needs repair. Resolve the current duties once for scheduling, audit and completion. Require exact candidate evidence even for files too large to inline.

**Retire** duplicate generated grades, prompt-authored check policy, inferred final ordering and routine-ID switches for this format. **Exit** — [Coding and evidence tests](backend-recovery/acceptance.md#coding-and-evidence) pass. Both placements of the deliberate failure reach a valid audit. The known two-file case uses no planning calls.

### 4. Let evidence change unfinished work

**Deliver** a planner that can propose a new, scoped piece of work after earlier results arrive. It can add readers, dependencies, a join and a writer, or refine pending work. The proposal names the evidence and outstanding requirements. The compiler instantiates only accepted work. No model reconstructs the entire graph just to advance it.

Prove the same coding template works for a fixed task and a planner-created instance. Add a third task while an older audit is in flight. Preserve completed work, reject stale whole-feature proof and stop repeated equivalent proposals with a specific explanation.

**Retire** automatic “proceed” calls where the next step is already determined. **Exit** — [Growth tests](backend-recovery/acceptance.md#growth) pass. Two otherwise identical runs receive different observations and execute meaningfully different work. A rejected amendment changes no executable topology. Reuse the frozen preset on an unrelated feature without changing code or prompts.

### 5. Make interruption and diagnosis part of execution

**Deliver** a backend read path for one task, revision and execution. It must answer what was required, what evidence was available, what reached the runner, what it returned, why the graph acted and what can happen next. Record these facts as each earlier order lands.

Interrupt real processes during a check, proposal, staged submission, revision and commit. Settle ownership before retry. Preserve scoped operator recovery for uncertain outcomes. Declare what blocks every unfinished run that has no runnable work.

**Retire** reconstruction from current node names, mutable worktrees, log text and “latest” results. **Exit** — [Recovery tests](backend-recovery/acceptance.md#recovery-and-diagnosis) pass from a fresh process. Every recoverable case finishes unattended with one accepted effect. Only the deliberately ambiguous case may wait for the operator. Prove its public recovery action through completion.

### 6. Prove the feature and switch new launches

**Deliver** the [release experiment](backend-recovery/acceptance.md#release-experiment) using the shipped routine, public CLI/API and a clean target repository. First prove infrastructure with scripted agents. Run separately authorized real-model trials against the full specification. Keep every attempt, including pauses.

Make the proven preset the documented path for new feature runs. Remove superseded production branches for the new format. Restrict old behavior to explicit older definitions and frozen runs. Re-run fixed, mixed, deterministic and growing examples with the same backend. Publish the exact launch command, example YAML, operator recovery procedure and evidence.

**Exit** — All five proofs at the top have reproducible results on the release revision. I propose three consecutive unattended feature deliveries before switching the default. Until real-model evidence exists, report “scripted backend qualified, feature delivery unverified” at most. Roll back new launches by disabling the new preset. Preserve existing runs and event history.

</details>
