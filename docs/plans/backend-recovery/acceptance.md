# Backend recovery · required tests

These are the exit tests for the [implementation plan](../2026-12-11-backend-recovery.md). The deterministic controls establish what the engine does for given inputs. Only the [blind trial](#blind-delivery-trial) can establish what an independent agent chooses.

## Build the harness first

Use `make test-backend-recovery` for the initial controls. Drive production routes, the signal consumer, scheduler, actual callbacks, process supervision and Git finalization. Put deterministic graph cases under `graph_qualification` and real local Codex transport coverage in the existing opt-in E2E suite. Reuse the [joined harness](../../../tests/integration/test_graph_sequential_product_path.py) for fast cases, then start a real disposable server for CLI, delivery and process-death cases. Use real Git and SQLite, injected clocks and scripted agents. Never use live operator state or paid calls in CI.

Seed one small fixed task and the [existing two-task control](../../../tests/integration/test_graph_decision_unit_product_path.py). Retain them throughout the refactor. Verify the public result, the files and the evidence separately. Deliberately remove a required receipt from a disposable example. The independent checker must refuse a green status.

For each work order add an entry to the same run report with case ID, code revision, fixture and definition hashes, exact command, actual result, evidence path and remaining failure. An unrun or skipped required case stays open. A failed reproduction is evidence for a repair, never a passing assertion that the defect persists.

The release checker reads the complete case list below and the five proofs in the main plan. It must reject a ledger containing only the handoff tests. It must also reject a pass copied from an older revision, a missing result artifact or a scripted trial labeled as real. Keep the quick per-change target separate from this whole-release decision.

## Launch and exchange

| Case | Action and expected observation |
|---|---|
| L1 · Shipped launch | Discover by committed ID. Send typed config through CLI and HTTP independently. Compare the effective definition, routine SHA, actual selected runner and generated operations. No embedded replacement or private grant. Require creation 201, start request 202 and then applied lifecycle events. |
| L2 · Bad launch | Send the previous string timeout `"180"` over HTTP and require a field-level 422. Send numeric `180` or omit it and seed successfully. Cover unknown fields, unsupported versions, mixed authoring forms, missing mandatory commands, unsupported runner capabilities and stale or wrong-version grants. Invalid requests create no run and consume no grant. A valid grant is single-use. |
| L3 · Receiver owns shape | Add a required enum field only to the receiver. Inspect the native submit tool and actual prompt. Reject old, unknown and extra fields. Accept a corrected answer. Only that value reaches the consumer. Restart after binding and after staging. A late callback cannot move to a different binding. |
| L4 · Evidence delivery | Test useful prior feedback with a 50-character and a 16,000-character requirement. For both typed and report-only revisions, the next recipient receives the required reason or dispatch refuses before spending a start. A receipt must report any actual omission. Long candidate IDs remain lists of IDs when `fact_ref` compression applies. |
| L5 · Independent controls | Grant escalation read access to prior history without changing its recovery reply or permitting edits. Reword the prompt and rename the routine. Accepted values, obligations and effects stay unchanged. Reject an incompatible receiver before execution. |

Use the existing [Codex loopback](../../../tests/e2e/test_codex_server_task_units.py#L249) to compare the pre-adapter prompt, actual turn text, turn acknowledgement and submit callback. Assert durable readback after process restart without relying on the log capture fixture.

Exercise L1–L5 first with the read-only routine, then with the coding preset in order 3, including the grant cases that apply to coding. The release caller selects a routine by ID, carries typed inputs and selects the runner. If qualification is required, obtain a matching reference from the public server. Use `POST /api/runs` and `POST /api/runs/{id}/start`. Follow `GET /api/runs/{id}` to the applied status. Verify that the CLI sends equivalent requests. The [current fixture override](../../../tests/integration/test_graph_sequential_product_path.py#L1368) is a control only.

## Data flow

| Case | Action and expected observation |
|---|---|
| D1 · Mixed | Run two readers in both completion orders. Feed typed inventories to a deterministic difference command. Pass the accepted difference to an agent producing a report. Verify named ports, exact values and source identities. A consumer waiting for two inputs cannot run on one. |
| D2 · Deterministic | Use command readers and a command consumer, with no model configured. Empty difference finishes directly. A nonempty difference selects the declared report branch. Both spend zero agent starts and finish without a coding audit or repository commit. |
| D3 · Outcome | A command exits zero and reports HTTP 413 with a missing trash entry. Preserve the observation. Fail the check and reopen the responsible task. Repeat with a nonzero exit, missing executable, timeout, invalid or oversized JSON. Publish no valid observation in those cases. |
| D4 · Isolation | Request a forbidden path or unauthorized executable. Refuse before invocation. Test mutation of a disposable checkout, changed source snapshot, cancellation with a live child process and duplicate delivery. No worker sees unaccepted writes. A replacement waits for positive settlement. Publish once. |

## Coding and evidence

| Case | Action and expected observation |
|---|---|
| C1 · Known work | Define the original two files, approved commands and A → B ordering. Ask the first builder alone to produce `base-draft`. The shell permits draft or final. Product review requires `base-ok`. Catch the draft, revise in place, release B only after acceptance, pass audit and commit. Zero plan rewrites or bookkeeping calls. |
| C1 · Local acceptance | On the shipped feature routine, grade the actual local rubric. A missing test must fail despite an exit-zero command. Repair it. Accept the first task while the second file is still absent. Confirm that `unassigned` is empty and the product goal remains in `remaining`. |
| C2 · Both positions | Run A1 → A2 → B1 and A1 → B1 → B2. Add a third revision and two separate checks. Require the auditor to identify the exact original handoff and every revision link from delivered evidence. Missing intermediate records, different authority over identical bytes, later foreign passes and stale receipts block acceptance. |
| C3 · Findings | Reverse verifier answer order. Combine a passing expected B, one failed acceptance F, a same-text explicit passing rubric, and a failed command. Both recipients identify the same failures and sources. Also test all grades A with only the command failing. Keep historical findings separate from current aliases. |
| C4 · Faulty replay | Substitute the first of two receipts for the second while retaining the second port name. Remove a judgment from an exhausted task. Refuse dispatch, name the broken link and still persist and read the blocked status. Do not silently regrade from a summary. |
| C5 · Large files | Use the full feature spec and an eligible changed file larger than 4 KiB. Put a defect beyond byte 4,096. Dirty a different checkout with the corrected file. The reviewer must read the exact candidate bytes, cite the defect and reject the candidate. Over-limit mandatory context without a usable reference blocks before launch. |
| C6 · Change locality | Change one check argument in routine data. Verify the new invocation at compilation, execution, review, replay and final acceptance. A prose mention or old receipt fails. Three generated amendment duties yield three grades. A separate authored same-text duty adds one grade. |

The existing [inline limit](../../../src/orchestrator/graph/candidate_inspection.py#L20) omits entire oversized blobs. A metadata entry alone cannot satisfy C5. For C2, change which task fails in the [joined regression](../../../tests/integration/test_graph_decision_unit_product_path.py#L453). The December review observed completed runs with zero handoffs for the B2 case. Check the actual final packet.

## Growth

| Case | Action and expected observation |
|---|---|
| G1 · A real choice | Feed a read-only inventory from the accepted tree into the planner. One fixture shares a mutation path. Another has separate paths. Require different accepted work, such as one inspection versus two readers joined before implementation. Check the cited observation and the actual new operations. |
| G2 · Same engine | Give the same work as a fixed declaration and as a validated proposal. Compare normalized operations, dependencies, contract identities, rights and terminal duties. Use the same frozen preset on a separate tiny CLI repo. Add CSV export. Independently check commas, quotes and the existing JSON output. Only the repo, spec, approved commands and operator settings may change. |
| G3 · Bounded change | Reject invalid scope, missing or invented evidence, attempted replacement of accepted work, dangling ports, cycles, conflicting writers, removed checks and stale proposals atomically. A new valid proposal can add previously unnamed work. Restart after publishing the expansion. No second insertion or writer. |
| G4 · Late audit | Accept A and B. Start their audit. Accept required C before the result arrives. Keep A and B, discard the late result as current authority, require C and fresh whole-product proof. A new unrelated event alone preserves authority. If closure wins first, refuse further growth. Replay both orderings. |
| G5 · Progress | Reject an initial plan, then reject an amendment. Require the correct failed evidence and last valid baseline in each repair. A newly discovered interaction may add work. A local defect stays in its unit. Repeating the same proposal with no material change produces an actionable blocker. No unbounded review loop. |
| G6 · Integration | Pass all local units, fail a public cross-feature check, repair only the affected scope and prove the new tree. The hidden grader stays inaccessible. Record a fresh final check and audit. Completion cannot rely on the old pass. |
| G6 · Audit | Request audit early on the unmodified routine. Let an independent file check decide the verdict. Require the exact finding on the next decision and worker. Require a new audit, replay and a correct commit. Replace the final source IDs with the failed audit’s IDs. Both completion and readback must reject them. Exercise both parallel arrival orders, plus exhausted authority with no commit. |

## Recovery and diagnosis

Run each interruption in a disposable project. Restart the service from durable state, with empty memory and no previous runner object. Compare a cold replay against the live projection, including pending actions and exact ownership. Check that passive readback performs no mutations.

| Case | Cut or condition | Required result |
|---|---|---|
| R1 · Staging | Stop after binding, accepted expansion, revision opening or witnessed staging, before acknowledgement | Resume automatically once authority is established. No lost or duplicated work, repeated model charge for a staged answer or second accepted effect. |
| R2 · Process ownership | Stop after a check exits and before cleanup. Repeat with a process still alive | Reconcile the precise process and workspace. Reuse a durable valid result or retry only after settlement. No overlap. An unambiguous case finishes unattended. |
| R3 · Commit | Stop after Git commit and before its receipt | Recover the matching commit and receipt once. Refuse a different branch or tree. No duplicate commit. |
| R4 · Ambiguity | Make previous ownership genuinely uncertain | Preserve the block and files. Show the exact missing proof. After positive settlement exercise the supported API resolution through completion. Two operators racing for one retry cannot both succeed. Reject an action from a prior exhaustion. |
| R5 · Lifecycle | Pause, cancel or request clarification during work | Observe requested then applied state. Answer the exact pending question. Repeated answers cannot produce duplicate work. A stopped run retains no live owners. A review write to an actively owned checkout is refused. |
| R6 · Allowance | An allowed deterministic step and another agent are ready at the ordinary start ceiling | Drain the allowed step. Admit no new model. If required work remains, expose the actual blocker. Preserve deadline and sealed evaluation semantics. |
| R7 · Readback | Trace a revision after the step summary is unavailable and events span pages | From run, unit, revision and execution IDs retrieve the rule, binding, actual packet reference, file changes, commands, exit status, output references, explicit reasons, citations and next action. Distinguish omitted, unavailable, delivered and cited data. |

Use [check restart](../../../tests/integration/test_graph_check_restart_ownership.py), [task resolution](../../../tests/integration/test_graph_task_unit_resolution_api.py), [snapshot replacement](../../../tests/integration/test_graph_final_audit_source_ownership.py) and [prior operational incidents](../../reviews/2026-12-06-run-consistency.md) as starting points.

## Release experiment

### Prepare the target once

1. Use the [input manifest](workspace-inputs.json) to verify the five starting files, [specification](../../graph-approach/complete/big-comparison/spec.md) and [grader](../../graph-approach/complete/big-comparison/acceptance/test_acceptance.py). The local source is gitignored. In order 0 package this small baseline as a versioned test fixture or reproducible, access-controlled archive. Require a matching hash on a second checkout. Record the baseline tree, executable environment and test dependencies.
2. Create fresh, separate target and grading roots. Seed the files and directory named by [the test fixture](../../graph-approach/complete/big-comparison/acceptance/conftest.py). It resets the filesystem twice using a root derived from the app. Constrain both resets to the grader’s own disposable `desktop_fs` and reject other targets. Never run the archived provisioning scripts against an operator checkout. Keep tests and results outside runner access.
3. Demonstrate a working existing endpoint and a genuine failing feature assertion first. Confirm actual collection matches all 56 test identities with no omissions. Do not count setup failures as missing features. The December copy smoke returned 200 on home and file listing, 404 on quota, trash and activity. That was a fixture check only.

### Blind delivery trial

**Question** — Can a runner build the feature and adapt to what it discovers? The [scripted trial](../../../scripts/backend_recovery/trial.py) is a transport control. Never import its implementation, public check, choice function or grading replies into this trial.

1. **Freeze before starting.** Capture the source fingerprint, committed routine SHA, baseline tree, public command, runner, model assignments, limits and start time. Use a fresh disposable target per attempt, under an isolated server's repositories directory. Keep the grader, solution fixtures, prior trial logs and Task World checkout inaccessible to the runner. Verify that separation before launch. A worktree alone does not isolate a process.
2. **Give the normal runner the problem.** Use the committed specification as written. Install the unchanged routine. The public command can discover and run project tests with the approved interpreter. It must allow partial contributions and cannot require particular implementation names or a prescribed file layout. Keep whole-feature checks out of the per-task command. No forced milestones, answer templates containing solutions, induced failures or rescue.
3. **Observe without steering.** Start through the [operator path](../../reviews/backend-recovery/operator.md#launch-through-the-server) with explicit model authorization. Collect the applied state, paginated graph events, acknowledged turns, checks, traces, pending actions and branch receipt. Retain pauses, failed attempts and costs. Stop the trial if a human has to answer or change anything.
4. **Grade the exact commit.** Require an empty scheduler, settled owners, zero outstanding duties, a current passed audit and a matching branch receipt. On a separate grading host run the app tests, all 56 protected tests and the two-process restart. Fail on missing, skipped or retried cases. Keep the grade private until the attempt ends.
5. **Check the reasoning against facts.** For each decision after the first, independently match the preceding tree, check output or inspection, the cited record, the stated reason and the actual change in scheduled work. Would the same change have been chosen without the new observation? If the record cannot tell us, count the planning claim as unproven. Citation counts and turn counts alone are insufficient.

The following are separate stages. `TARGET` is a new path in the isolated server's repositories directory. `REPO` is its registered name. The grading copy must contain the final branch. Take `RUN_BRANCH`, `COMMIT` and `TREE` from `branch-status`. Never grade a working directory in place.

```sh
# Prepare outside the runner's view
uv run python -m scripts.backend_recovery seed "$TARGET"

# Run only after authorization, with explicitly chosen settings
uv run orchestrator --json runs create feature-delivery --repo "$REPO" \
  --branch main --agent "$RUNNER" --agent-config-json "$AGENT_CONFIG" \
  --qualify --config-json '{"feature_spec_path":"SPEC.md"}'
uv run orchestrator --json runs start "$RUN"

# After settlement, on the independent grading host
uv run python -m scripts.backend_recovery grade "$GRADING_COPY" \
  --branch "$RUN_BRANCH" --commit "$COMMIT" --tree "$TREE"
```

### Record independent verdicts

| Claim | What would prove it | What stays open |
|---|---|---|
| Delivered | A correct tested commit with no intervention. | A one-pass success cannot demonstrate replanning. |
| Adapted | Two later decisions materially change work based on new evidence. | A predetermined sequence with citations remains a control. |
| Recovered | A naturally occurring negative audit leads to a scoped correction and fresh pass. | If no audit fails, report live recovery as unobserved. The forced case remains deterministic evidence. |
| Generalized | A second project, chosen after the preset is frozen, passes its own independent tests with unchanged orchestration. | A solution tailored to the workspace benchmark cannot establish reuse. |

One clean real delivery demonstrates feasibility. For unattended use, require three consecutive clean workspace runs on unchanged settings and report all attempts. Review the raw model origin separately. The [release checker](../../reviews/backend-recovery/release/README.md) checks supplied receipts and cannot establish independence on its own. The second project and causal review are explicit review steps. If real execution is unavailable, record **unverified** and keep the routine opt-in.
