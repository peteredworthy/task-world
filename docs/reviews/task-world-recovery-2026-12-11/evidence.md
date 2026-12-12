# Task World evidence and engineering notes

[Return to the report](index.html) · 11 December 2026 · Main `faa10c1b309e388b27a3911b1f2cb08dbe5ef1bb`

Start with the [architecture and refactor](architecture.md) or [trace a failed criterion](handoff.md). This file separates observed behavior, historical evidence, code inspection and proposed tests. Links use the current checkout. Line numbers refer to the revision above.

## What the API showed

Read-only local REST requests on 11 December. The [run list](http://127.0.0.1:8000/api/runs?limit=100) returned 28 records created 12 November through 9 December in UTC. These are retained examples from different source revisions. The server's own loaded source was not independently fingerprinted.

| Routine | Returned | Completed | Paused | Cancelled | Step summary unavailable |
|---|---:|---:|---:|---:|---:|
| dynamic-graph-feature | 18 | 5 | 12 | 1 | 17 |
| quick-change | 10 | 2 | 6 | 2 | 2 |

All five completed dynamic runs were single-batch qualification fixtures, and **all five lacked the step summary**. The response contains no complete history of deleted runs. Several pauses were deliberate. Treat these as examples of product behavior, never a success rate.

### Four two-batch trials

| Run and seed | What stopped it | Evidence and resolution |
|---|---|---|
| [4999d120](http://127.0.0.1:8000/api/runs/4999d120-abf1-43b5-bee3-92f8a2d4716f) · `03422dc6d` | Manual pause after the corrected base was questioned | Operator diagnostic and Codex `01a24e8b` line 14343. Prior failure and reopening context were missing. `8202f06c1` addressed prior review evidence. |
| [7765c13c](http://127.0.0.1:8000/api/runs/7765c13c-44b9-446f-9651-9048cda5372f) · `8202f06c1` | Manual pause after the dependent candidate passed its command but failed review | The API confirms the pause. The request for a pre-write fact outside the reviewer’s view comes from the session at line 15852. A fixture can ask an impossible question. |
| [79afe4d9](http://127.0.0.1:8000/api/runs/79afe4d9-a6f8-4ad3-b097-be2ad79f5cca) · `8202f06c1` | 16/16 after final audit | Dependent verifier passed at 704. Unit closed at 710. [Audit answer at 752](http://127.0.0.1:8000/api/runs/79afe4d9-a6f8-4ad3-b097-be2ad79f5cca/graph/events?from_position=752&limit=4&payload_mode=full) had seven A findings and one B. The missing snapshot handoff caused failure at 755. The report itself has an empty grades array. Read the linked judgment. |
| [8826fe82](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea) · `faa10c1b3` | 16/16 before the revised base could start | Latest run used the handoff fix but never reached audit. [Current resolver](../../../src/orchestrator/graph/verification_decision.py#L1278) checks the precise lease, file state, accepted predecessor, snapshot and check citations. |

### The 694-event case

The [graph](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph) reported 28 nodes and 21 task-region entries, untruncated. These include planning, recovery and controller records. They do not represent 21 user tasks. The [digest](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/evidence-digest) explicitly reported partial coverage, zero pending operator actions, zero active or suspended leases and no remaining starts. The [trace](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/trace?limit=30) covered 16 executions at the same position with no more pages. The run detail reported `graph_step_summary_available=false`, `steps=[]`, and allowed Resume and Cancel.

The trial required an intentional draft followed by correction. Both batches had exact paths, file contents and commands in the supplied spec. The timing of operator activity belonged outside the product rubric. I read the bounded event summaries across positions 1–694 and full payloads at the critical positions below.

| Graph position | What happened | Implication |
|---|---|---|
| 3–4 | Routine snapshot selects `decision-v1` | This is an embedded, configured variant of the dynamic routine. |
| 22, 65, 103 | First planner, discovery, reviewer | Three starts before the first decision on plan quality. |
| [116](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=116&limit=1&payload_mode=full) | B. The draft stimulus became a product obligation. | Separate builder instructions from grading criteria. |
| 195, 274, 355 | B, B, B. Premature final-audit dependency, missing combined review detail, premature final receipt. | Make stage order and available evidence explicit. These are reviewer explanations, not proof the scheduler accepted a literal cycle. |
| 436, 517 | B, then A. The draft leaked again. Version six passed. | Repetition is visible even though the rejection counter stayed at zero. |
| 536, 578, 600, 640 | Release, task unit declared, builder started, first candidate recorded | The correct unit is identified by the declaration and accepted records. |
| [656](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=656&limit=1&payload_mode=full), 665, [678](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=678&limit=1&payload_mode=full) | Command passed. Fresh reviewer started and graded F for `base-draft` instead of `base-ok`. | Correct behavior for this trial. A validated submission, passing command and accepted product are separate facts. |
| [684–694](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=684&limit=11&payload_mode=full) | Same task reopened. Worker, verifier and check became planned at 686–688. The scheduler refused at 689. Pausing and paused followed at 693 and 694. | Preserve attempt history. No evidence the revision 2 builder received feedback because it did not start. |

**Usage calculation.** Sum the input and output fields once per trace execution. The first three starts used 85,033 tokens. Paired rewrite and review totals were 90,860, 92,999, 93,601, 94,644 and 94,608. The successor used 27,109, the builder 525,454 and the reviewer 34,189. Combined usage was 1,115,821 input and 22,676 output. Prices were unavailable for all 16 events. Start and pause signal creation times were 23:28:49 and 23:51:35 UTC. They approximate elapsed time.

**Conditional estimate.** The [earlier trace](http://127.0.0.1:8000/api/runs/79afe4d9-a6f8-4ad3-b097-be2ad79f5cca/trace?limit=30) reached audit with three initial calls, two successor planners, three worker/reviewer pairs including the deliberate revision, and one auditor. That totals 12 plus four repair calls. At the same cost, five rewrites and reviews would require 22 starts to reach audit. This arithmetic says nothing about whether an audit would pass. The proposed fix removes degrees of freedom in known structure, while keeping a configurable allowance secondary.

## Probes I ran

All Python used the project environment through `uv run`. I made no direct reads of the operator database, live writes or paid model trials. REST returned the live observations. The lifecycle and integration probes created isolated state.

| Probe | Observed result | Limits |
|---|---|---|
| [Deterministic lifecycle](../../../examples/recovery/deterministic_lifecycle.py#L434) | Run `stage3-deterministic-73598b75da8a` passed. Seven finalized executions, two commands passed, three distinct verifier instances. One exact file `stage3-smoke.txt`, clean checkout, commit `2de4d1dc9413158d81dd6e881c425770fab55f11` in a disposable repository. No pending outbox work, owned processes, active or suspended leases. | The signal consumer reported one automatic driver re-arm. The fixture selects decision-v1 and supplies permissions. This does not test ordinary launch or model judgment. |
| [Revision and successor](../../../tests/integration/test_graph_decision_unit_product_path.py#L39) | One passed in 40.03 s. HTTP completion, accepted revision, handoff to dependent work, audit context and fresh replay. [Handoff assertions](../../../tests/integration/test_graph_decision_unit_product_path.py#L308). | Production graph path with scripted collaborators. No live validation of the last audit fix. |
| [Single failed criterion](handoff.md) | The stored judgment and the next verifier contained the failed acceptance item. The next builder received no failing grades. The run still completed. | Disposable joined run with scripted agents. The live trial above never dispatched its next builder. |
| [Form input conversion](../../../ui/src/components/dashboard/CreateRunModal.tsx#L90) | Ran extracted TypeScript for template defaults, config merge and request construction, then passed the serialized request to the real schema, factory, routine preflight and seed compiler. The timeout string failed at compilation. Numeric values and omitted defaults each compiled ten events. | Isolated serialization exercise with the checked-in template and user fields. No mounted form, HTTP creation or live launch. The template API independently returned numeric defaults. |
| [React task panel](../../../ui/src/components/GraphPanel.tsx#L394) | Compiled the current `TaskStatesSection` from TSX and rendered it with React’s server renderer using actual run and graph responses. At position 694 the component received 21 task states and zero steps. It rendered **No task states yet**. | Isolated component with canonical graph states supplied directly. The usual client discards these states even earlier. The full screen includes a separate partial-coverage warning. |
| [Historical authoring](../../../src/orchestrator/graph/compiler.py#L146) | Loaded `65a188864:routines/integration-smoke/routine.yaml` from the isolated archive. The current model accepted it. Compilation refused S-03 repeat. The first two steps still compiled. A standalone script also loaded and was refused. Adding `graph.nodes` beside a valid step silently dropped the new field. | Configuration and compilation only. Confirms the earlier [authoring probe](../../intent/32-routine-defined-contracts/authoring-probe.json). |

Commands for the two scripted cases, from a checkout of the reviewed revision

```sh
uv run --no-sync python examples/recovery/deterministic_lifecycle.py
uv run --no-sync pytest --run-slow -n 0 -q -m graph_qualification tests/integration/test_graph_decision_unit_product_path.py
```

The serialized request shape from the launch probe, with no advanced overrides

```json
{
  "routine_id": "dynamic-graph-feature",
  "repo_name": "example",
  "branch": "main",
  "config": {
    "acceptance_command_timeout_seconds": "180",
    "patch_budget": "8",
    "gap_policy_profile": "standard",
    "feature_spec_path": "test.md",
    "acceptance_command": "make test"
  }
}
```

Minimal offline reproduction using that request shape

```sh
uv run --no-sync python - <<'PY'
from pathlib import Path
from orchestrator.api import CreateRunRequest
from orchestrator.config import load_routine_from_path
from orchestrator.graph import FakeClock, SequentialIdGenerator, compile_routine, validate_graph_routine
from orchestrator.state import create_run_from_routine

routine = load_routine_from_path(Path("routines/dynamic-graph-feature/routine.yaml"))
for fields in ({"acceptance_command_timeout_seconds": "180", "patch_budget": "8"},
               {"acceptance_command_timeout_seconds": 180, "patch_budget": 8}, {}):
    request = CreateRunRequest.model_validate({
        "routine_id": routine.id, "repo_name": "example", "branch": "main",
        "config": {"gap_policy_profile": "standard", "feature_spec_path": "test.md",
                   "acceptance_command": "make test", **fields},
    })
    run = create_run_from_routine(routine, request.repo_name, request.branch, config=request.config)
    validate_graph_routine(routine, task_units=run.config["task_units"])
    try:
        events = compile_routine(routine, FakeClock(), SequentialIdGenerator(),
                                 run_id=run.id, run_config=run.config, task_units=run.config["task_units"])
        print(fields, len(events), "events")
    except ValueError as error:
        print(fields, error)
PY
```

## Engineering map

### One runtime, two kinds of policy

| Boundary | What to preserve | What to change |
|---|---|---|
| Authoring | [Explicit routine model](../../../src/orchestrator/config/models.py#L757), versioned snapshot, selected runner and task-scoped tools | [Request validation](../../../src/orchestrator/api/schemas/runs.py#L37) and [factory](../../../src/orchestrator/state/factory.py#L72) retain the string. [Preflight](../../../src/orchestrator/api/routers/runs.py#L690) lacks the effective config. [Driver](../../../src/orchestrator/workflow/graph_driver.py#L693) and [compiler](../../../src/orchestrator/graph/compiler.py#L1474) finally see it. Reuse one typed validation path before persistence and at seed. |
| Launch | [Shipped routine](../../../routines/dynamic-graph-feature/routine.yaml), [protocol selection](../../intent/31-decision-runtime/contracts.md#L8) and [server-issued permissions](../../../src/orchestrator/api/routers/runs.py#L790) | The [smoke](../../../examples/recovery/deterministic_lifecycle.py#L459) overrides the protocol. Expose an explicit supported preset through create/start. Verify runner configuration using [the registry](../../../src/orchestrator/runners/agent_factory.py#L107). Availability alone does not demonstrate successful graph execution. |
| Planning | [Validated patches](../../../src/orchestrator/graph/commands/patches.py) and [task membership](../../../src/orchestrator/graph/patch_task_units.py) | [Literal ID selects dynamic inputs](../../../src/orchestrator/graph/compiler.py#L1439). [Stage selects answer type](../../../src/orchestrator/graph/decision_support.py#L976). [Runtime assembles the submission](../../../src/orchestrator/graph_runtime/dispatch.py#L598). Derive the new path from one immutable input definition. |
| Evidence | [Exact candidate resolution](../../../src/orchestrator/graph/final_audit_evidence.py), [final batch order](../../../src/orchestrator/graph/commands/final_gate_policy.py#L34), independent grading | Move the choice of required relationships from the [coding workflow](../../../src/orchestrator/graph/reliable_plan_horizon.py#L307) to the preset. The engine must still prove each relationship. [Command declarations](../../../src/orchestrator/graph/implementation_plan.py#L138) should use approved bindings. [Current matching](../../../src/orchestrator/graph/decision_support.py#L519) is intentionally non-exhaustive. Declare required batches separately. |
| Deterministic work | [Checks](../../../src/orchestrator/graph/contracts.py#L1106), [workspace execution](../../../src/orchestrator/graph_runtime/check_execution.py#L143) and [ownership](../../../src/orchestrator/graph_runtime/check_ownership.py#L36) | A check produces a check result. Add one typed data-producing command with a bounded record, approved invocation, exact source and explicit failure behavior. Do not turn arbitrary model text into an executable. |
| Revision | [Task decision](../../../src/orchestrator/graph/commands/task_units.py#L174), [existing decisions D1–D7](../../plans/2026-11-29-task-revision-loop.md#L1285) | Keep one unit for the task. Wait for all evaluators. Reopen on failure, checkpoint incomplete builders, retain prior findings and grade against the original rubric. Keep crash retries and review revisions distinct. |
| Persistence | [Single event transaction](../../../src/orchestrator/graph_runtime/store.py#L2678), immutable projections, replaceable checkpoints, outbox, [lifecycle acceptance](../../../src/orchestrator/graph_runtime/lifecycle_acceptance.py), [accepted-tree finalization](../../../src/orchestrator/workflow/graph_finalization.py) | Keep old snapshots authoritative for their own runs. Roll back by disabling new launches of a preset. No second event store, competing writer or historic reinterpretation. |

### Further tests for the proposed design

The [architecture](architecture.md) sets the order of work. These tests expand on the [November contract proposal](../../intent/32-routine-defined-contracts/refactoring-plan.md) and the two-batch trial.

1. **Freeze the receiving definition.** The routine owns the intended fields, purpose, permitted effects and evidence duties. Hash them together. Resolve ports, choices and evidence references once per exchange. Store exact IDs internally. Give the agent only the safe, necessary choices.
2. **Exercise the public path.** Select a runner, launch the ordinary preset, reject a wrong answer, accept a corrected one and show the downstream input. Change only a routine field and repeat across restart. Reject unknown fields in the new format, incompatible consumers and late answers to superseded bindings.
3. **Make the command useful.** A disposable product probe returns an observation such as `{operation: "restore", status: 413, trash_entry_preserved: false}`. The runtime binds the snapshot and result identity. The probe can run successfully and observe a product failure. A mandatory gate still rejects a bad candidate. Test a bad output, timeout and duplicate delivery.
4. **Require real adaptation.** A new, cross-feature observation can add scoped readers and one writer. A failed requirement on the current task reopens that task. A missing fact the runtime already owns is a delivery defect. A missing product decision goes to the operator. Keep these four cases distinct.
5. **Remove the replaced implementation.** Retire the covered stage-to-answer switch and duplicate evidence assembly from active routing as parity is established. Keep historical decoding isolated. Split dispatcher responsibilities along real effects such as preparing evidence, supervising commands and settling executions. Moving lines alone is no exit test.

### Deferred UI and recovery cases

| Evidence | Next test |
|---|---|
| [Run response](../../../src/orchestrator/api/routers/runs.py#L452) withholds steps if the bounded summary is unavailable or a dynamic region lacks sufficient ownership. [Graph steps](../../../src/orchestrator/api/presenters/graph_steps.py#L179) can show generated tasks when coverage permits. The exact failed predicate in the latest run is unknown. | Keep the partial warning. Provide independently confirmed node and unit states even when all step summaries are withheld. Never infer owners from names. |
| [Browser projection](../../../ui/src/api/client.ts#L467) combines run, deprecated topology, scheduler and health. Task states come from steps. [Graph panel](../../../ui/src/components/GraphPanel.tsx#L394) iterates the steps again. [Run detail](../../../ui/src/components/dashboard/RunDetail.tsx#L162) chooses the first worker or verifier loaded for a region. | Test a 694-event run with empty steps, a later revision and a second task sharing a local ID. Keep selection across graph, history, file review and Back. Remove the [per-task topology scan](../../../ui/src/hooks/useApi.ts#L480) once the bounded query works. |
| The [digest](../../../src/orchestrator/api/schemas/runs.py#L313) already includes effort, control signals, position and coverage. [Trace](../../../ui/src/components/detail/RunTraceExplorer.tsx#L6) distinguishes executions but warns about current node evidence. | Link using run, explicit region/unit, revision, execution and candidate record. Pin exact findings. Show feedback as delivered only with a receiving record. Page nearby evidence. Keep graph and workspace receipt positions separate. On stale data reload together. On 202 show requested until applied. |
| [Unit dialog](../../../ui/src/components/detail/TaskUnitExhaustedDialog.tsx#L69) sends an action and reason. [Server](../../../src/orchestrator/api/routers/graph.py#L2081) samples current position on arrival. [Resolution](../../../src/orchestrator/graph/commands/task_units.py#L443) acts on the then-current exhausted unit. | **Inspection risk.** Have two clients view the same unit. One grants an extension and the unit exhausts again. Confirm the old dialog cannot accept the new candidate. Bind reviewed position, revision and record ID. Return 409 on mismatch. No such stale acceptance was attempted. |
| [Restart test](../../../tests/integration/test_graph_check_restart_ownership.py#L285) checks fencing and settlement. [Death handling](../../../src/orchestrator/graph/commands/records.py#L611) can produce a blocker. [Scheduler](../../../src/orchestrator/graph/scheduler.py#L139) requires authorization. | Continue the scenario until a safe check actually succeeds. Test one exact retry after positive settlement and allowance validation. Refuse stale, duplicate and ambiguous ownership. Show blocked work independently of active lease count. |
| [Optional limits](../../../src/orchestrator/config/budgets.py#L6), [counter](../../../src/orchestrator/graph_runtime/run_budget.py#L65) and [resume request](../../../src/orchestrator/api/schemas/runs.py#L342). [Driver](../../../src/orchestrator/workflow/graph_driver.py#L1224), [controller](../../../src/orchestrator/graph_runtime/controller.py#L505) and [dispatcher](../../../src/orchestrator/graph_runtime/dispatch.py#L3318) can check the start ceiling before choosing work. | **Inspection risk.** With the last permitted model start spent, queue a deterministic check and another agent together. Prove that allowed deterministic work drains while no extra agent starts. Keep deadlines, sealed limits and safety rules intact. Run 8826fe82 really did need a model for revision 2. |

### Feature release experiment

The [feature brief](../../graph-approach/complete/big-comparison/spec.md), [56-test suite](../../graph-approach/complete/big-comparison/acceptance/test_acceptance.py) and [quota interaction](../../graph-approach/complete/big-comparison/acceptance/test_acceptance.py#L428) exist. The [fixture](../../graph-approach/complete/big-comparison/acceptance/conftest.py#L25) resets the application’s filesystem. Use an isolated test root and independent disposable checkout. The old provisioning script uses a machine-specific source path, so freeze and hash a clean baseline before comparing. I did not run that script or modify desktop-test.

A useful release record ties the frozen spec, base tree and grader hashes to the actual selected model, exposed tools and run config. Record each planning decision, the new fact that caused it and the work added or retired. Score the final committed tree independently. Record any manual intervention, corrective starts, command time, reported tokens, pricing coverage, final state and resources still held. Prevent a high test score with manual rescue from being counted as an autonomous shipment.

## Git and historical records

The Git review used an isolated bare copy. Main had 1,471 reachable commits and 948 first-parent commits. The review compared 3,934 tracked source, test, UI, routine, documentation and supporting files with the checkout. It excluded unmerged branch work, including the recovery handoff branch. Counts are physical lines including blanks and comments in tracked Python and TypeScript files. UI includes its tests.

| Main snapshot | Backend | Graph | Graph runtime | Python tests | UI |
|---|---:|---:|---:|---:|---:|
| 11 Jun · 65a188864 | 58,895 | 0 | 0 | 82,816 | 28,286 |
| 13 Jun · 05f29d94c | 70,315 | 6,664 | 2,066 | 100,201 | 30,005 |
| 28 Aug · eb8aef667 | 116,587 | 31,244 | 17,879 | 170,199 | 33,198 |
| 27 Sep · a4134972b | 163,231 | 48,795 | 34,337 | 250,634 | 34,065 |
| 29 Sep · f86279751 | 139,404 | 49,052 | 35,465 | 201,872 | 33,720 |
| 28 Oct · 797575e13 | 140,946 | 50,233 | 37,226 | 206,830 | 30,153 |
| 27 Nov · 5575df0ac | 151,948 | 53,797 | 42,907 | 223,869 | 30,241 |
| 9 Dec · faa10c1b3 | 164,461 | 59,240 | 48,806 | 253,899 | 31,061 |

Since `65a188864`, first-parent changes touched graph/projections.py 101 times, graph_runtime/dispatch.py 86 times and graph/models.py 80 times. In 40 commits both projections and dispatch changed. These are commit touches, counted without rename tracking. The backend measure is `src/orchestrator/**/*.py`. Tests use `tests/**/*.py`. The UI uses `ui/src` TypeScript and TSX.

| Change | What it explains |
|---|---|
| `6d5ae0125`, `d42145877`, `a2aed9615` | [Original goal](../../intent/03-PRD.md#L10), fresh contexts, scripts and per-file execution. The two-environment integration routine combined conditions, fan-out and review. |
| `77a7a2eee`, `f7e5bd9f4`, `ad3f374c1` | Super-parent work, shutdown recovery trouble, and removal. Coordinating independent controllers was a real problem. |
| `65a188864`, `05f29d94c`, `51eb300c8`, `36bf8b763` | [June graph proposal](../../graph-approach/execution-graph-prd-plus.md). API default on June 13, dynamic planning June 16 and CLI default July 5. The [live comparison](../../graph-approach/complete/big-comparison/results.md#L39) distinguishes the adaptive harness, interrupted then finished, from the thinner product run. |
| `3e6e608cb`, `659f56b23`, `eb8aef667` | [July incident](../../dynamic-graph/incident-2026-07-04-w2-driver-crash-w3-final-check-strand.md), [operator jobs](../../jtbd/README.md), [typed graph goals](../../dynamic-graph/typed-work-graph-requirements.md), immutable projections and [August comparison](../../dynamic-graph/dogfood-reliable-plan-evaluation.md#L46). The three arms were historical examples with different model assignments. |
| `fc9c40bde`, `db434a42c`, `f26b8d73d`, `797575e13` | Explicit compiler refusals, retired sample and legacy engine removal, [graph-only storage and recovery](../graph-only-cutover/storage-and-recovery.md). Do not rebuild the retired executor to recover one behavior. |
| November | [Nine stopped qualification batches](../real-model-qualification/qualification-time-accounting-2026-11-13.json) across successive revisions recorded 99 native executions and 12 rejected answers. [The November proposal](../../intent/32-routine-defined-contracts/refactoring-plan.md) identifies policy embedded in the engine. It remains a proposal. |
| `632b72220` to `faa10c1b3` | [Fixed-task experiment](../../plans/2026-11-29-task-revision-loop.md#L963) after earlier failures, [growing graph hardening](../../plans/2026-12-04-growing-graph-revision-hardening.md), [worktree ownership](../../manual-review-worktree-ownership/evidence.md), and the two-batch results above. |

## Session sources

Only Task World material was selected. These are paraphrases with local locators, not exported transcripts. A user report establishes the desired behavior or experience. I used code and run evidence to check current behavior independently.

**Claude Code.** Project filtering of the local history index yielded 2,438 entries from February through August, including commands and repetitions. Targeted project transcripts extend into December. H means a line in the history index. C means a project session prefix and line.

| Local locator | Intent or reported experience |
|---|---|
| 1–26 Feb · H52, 206, 225, 806, 809 | Trace each grade, instruction and feedback to its attempt. Progress and UI issues existed early. |
| 4–11 Mar · H988, 1142–43, 1210 | Routines could create another plan. Incomplete results still passed checks. Preserve requirements while adding work. |
| 15 May – 15 Jun · H2095–96, 2125–26, 2192–93, 2211–12 | Avoid parent/child recovery ambiguity. Defer detail until the next planning point. Use real work and measure cost. |
| 2–26 Jul · H2237, 2251–66, 2388–93, 2454–57 | Unclear choices and leases. Keep selection across map and timeline, see actual feedback and grades together, prototype early. |
| 27 Aug · H2491 · 27 Sep · C4e7d7a3e lines 415, 574, 592 | Provide a dependable base for experiments. Keep completed terminal and consolidate lifecycle ownership. |
| 29 Nov – 2 Dec · Cbc4b7f3f lines 943, 1446, 1652, 9578 | Continue the same failed implementation, require end-to-end proof and extend it to growing plans. |

**Codex.** 415 historical interactive launch records in the exact project root were indexed, including archived sessions. Selected user turns and outcome reports were examined. Forks and automated prompts may recur. Subagents, worktree launches, execution jobs and the separate task-runner project were outside this filter. Locators give rollout ID prefixes and lines in decompressed JSONL.

| Session and lines | Intent or reported experience |
|---|---|
| 25 Jan · 019bf6c4 lines 5, 201 · 20 Feb · 019c7976 line 481 | Specify expected behavior before watching a run. Questions need a usable way to answer. |
| 2 May · 019de6ac line 539 · 5 May · 019dfb32 line 125 | Reusable routines, compact summaries, detect lack of progress, show recovery attempts. |
| 9 Jun · 019eadc8 lines 332–369 · 21 Jun · 019eeaa8 line 208 · 28 Jun · 019f0f03 line 980 | Typed edges, several readers and a writer. Let software supply deterministic facts. |
| 18 Jul · 019f76ed line 57 · 4 Sep · 01a06e56 lines 9, 218 and 01a06e84 line 9 | Minimize view changes. Plan a useful piece, build it, review it, then plan again. Keep protocol work small. |
| 26 Sep · 01a0d94a line 945 · 1 Oct · 01a0f7aa line 546 | Reuse recorded evidence, preserve stable identities and one engine. |
| 13 Nov · 01a1d058 lines 20429–20516 · 25 Nov · 01a2134e lines 1069–1095 | Derive producer and validator behavior from the receiving contract. Separate machine recovery from operator rescue. |
| 7–9 Dec · 01a24e8b lines 2931, 14343, 15852, 15865, 16391 | Missing rationale for a pending action, evolution of the four two-batch trials and the explicit unattended-completion goal. |

**Current decisions.** The requested first useful outcome is shipping a feature that takes several planning rounds. A pre-approved percentage overage, including 0%, is preferred for ordinary runs. The benchmark choice, rounding down, illustrative percentages and repeat threshold are recommendations. No defaults or runtime behavior changed.
