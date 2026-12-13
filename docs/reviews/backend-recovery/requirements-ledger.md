# Backend recovery evidence · December 11, 2026

**Historical snapshot.** The [December 12 follow-up](review-repair.md) supersedes the local review and audit findings below. The report in `release/current` belongs to the December 11 source. The new [blind delivery trial](../../plans/backend-recovery/acceptance.md#blind-delivery-trial) remains open.

[Plan](../../plans/2026-12-11-backend-recovery.md) · [Acceptance cases](../../plans/backend-recovery/acceptance.md) · [Operator guide](operator.md) · [Reproduction](release/observations.md) · [Trial history](release/attempts.md)

**Scripted backend qualified, feature delivery unverified.** The [release report](release/current/report.json) verifies 32 of 33 cases and three of the five overall proofs. The general runner, correctness of the scripted output, and architecture checks passed. E3 is open. Independent feature delivery and unattended reliability require three consecutive authorized real-model runs on unchanged source and settings. The [graded patch](release/delivery/workspace.patch) reproduces both final scripted trees.

The evidence separates three questions. Can the backend coordinate and recover work? Did the exact scripted output implement the requested behavior? Can an independent model plan and deliver that feature repeatedly? The last question still requires separate authorization and real trials. The default stays unchanged.

Each ID links by group to the full acceptance criteria. The evidence pages record observed HTTP responses, run IDs, event positions, files and counterexamples. The [collector](../../../scripts/backend_recovery/observe.py) maps each ID to exact regression cases. “Validated” means the stated product boundary was exercised, including scripted collaborators where specified. None of these rows evaluates UI behavior.

## [Launch and exchange](../../plans/backend-recovery/acceptance.md#launch-and-exchange)

| ID | Status | Behavior, owner and product evidence | Limit or next proof |
|---|---|---|---|
| T0 | Validated | [Control harness](release/README.md) recreated tree `05907d9c9a1a7f7094a08e228bb4d55ffc5277bb`, served the existing list and detected 49 genuine product failures among all 56 cases. Removing the final receipt invalidated the completed control. [Independent tests](independent.md) rejected stale, fabricated and relabeled evidence. | Evidence consistency still requires independent review of model origin. |
| L1 | Validated | [Online CLI and HTTP](launch.md) used separate coding grants. Same frozen definition, runner and nine nodes with 15 edges. Both read-only calls also matched. Creation returned 201, start 202, then both ran to completion. | Local Codex app-server used scripted responses. |
| L2 | Validated | [Launch binding](launch.md) refused invalid versions, stale source, changed invocation, unknown fields, string timeout, unsupported runner and spent authority. A revoked executable returned 422 before start. | The coding grant authorizes an exact preflighted request. It does not measure model performance. |
| L3 | Validated | [Port binding](launch.md) rejected three obsolete shapes, delivered the corrected enum and refused an old execution reporting 99. Two server deaths left a single accepted answer of two. | Transport and crash timing use separate controls. |
| L4 | Validated | [Feedback receipts](feedback.md) covered both protocols at 50 and 16,000 characters. Actual oversized attempts paused before the refused runner baseline. Long IDs stayed atomic. | Event and prompt budgets remain finite. |
| L5 | Validated | [Escalation](controls.md) saw optional history in three launches with the same plan and effects. Contradictory receivers created no run. | Checkout isolation and requested runner policy were observed. No operating-system sandbox guarantee is inferred. |

## [Data flow](../../plans/backend-recovery/acceptance.md#data-flow)

| ID | Status | Behavior, owner and product evidence | Limit or next proof |
|---|---|---|---|
| D1 | Validated | [Program ports and command supervision](data-flow.md) joined the exact two reader IDs in both completion orders. Both reports identified paper as missing. | Readers and reporter were scripted. |
| D2 | Validated | [Command-only branches](data-flow.md) ran three or four commands, zero agents, no coding audit and no new commit. [Independent CLI run](independent.md) preserved a dirty checkout and returned the same committed Unicode values after restart. | Requires approved host commands. |
| D3 | Validated | [Same-run repair](growth.md) retained the zero-exit 413 observation, reopened only the failed quota correction, then proved preservation. [Failure cases](data-flow.md) published no fact on timeout, crash, unavailable executable, oversized or malformed output. | The deterministic 413 control uses a file-backed probe. The workspace grade separately exercises HTTP. |
| D4 | Validated | [Process and checkout tests](data-flow.md) refused unapproved inputs, source drift and mutation. Cancellation settled the child. Duplicate callback returned the existing answer. [Replacement waited for exit](recovery.md). | Only trusted commands should be approved. |

## [Coding and evidence](../../plans/backend-recovery/acceptance.md#coding-and-evidence)

| ID | Status | Behavior, owner and product evidence | Limit or next proof |
|---|---|---|---|
| C1 | Validated | [Fixed delivery](../../../tests/integration/test_coding_program.py) passed a mechanically legal draft to review, revised to base-ok, then released the dependent file. Only one audit and no planner ran. | Scripted first-builder defect. |
| C2 | Validated | [Named controls](coding.md) and [independent audit](audit/README.md) recovered A2 and B2/B3 ancestry with exact handoff and two checks. Missing links and altered authority refused the result. | Earlier drafts explain ancestry only. |
| C3 | Validated | [Assessment and both prompts](coding.md) kept passing B and separately authored same-text A out of the repair list. Both roles saw the F and failed command, then the all-A command-only failure. | Distinct acceptance/rubric fields also use the typed decision control. |
| C4 | Validated | [Cold fault](coding-fault-readback.md) restored a substituted second check, paused before any new start, named `check_result_1` and returned 409 on result. Missing judgment remained identifiable through pending actions. | Deliberate history damage used disposable storage. |
| C5 | Validated | [Exact-candidate inspection](coding.md) read the defect at offset 5,001 despite another corrected checkout. A mandatory packet over budget caused no start. | Large-file access uses the isolated checkout. |
| C6 | Validated | [One-argument change](coding.md) reached compilation, execution, both roles, replay and audit. The old receipt failed. Independent amendments yielded 3, 3 and 4 grades. | A same-text declaration with a distinct ID remains a separate obligation. |

## [Growth](../../plans/backend-recovery/acceptance.md#growth)

| ID | Status | Behavior, owner and product evidence | Limit or next proof |
|---|---|---|---|
| G1 | Validated | [Observed entry points](growth.md) led to one or two independent readers, all required before the new writer. | Choice logic was scripted. |
| G2 | Validated | [Equivalent expansion](growth.md) matched authored and proposed nodes, edges, contracts, rights and final duties. The unchanged preset produced working CSV including commas and quotes while preserving JSON. | Compared declarations after removing launch provenance and absent optional fields. |
| G3 | Validated | [Nine rejected proposals](growth.md) left topology unchanged. One valid writer was accepted. [Server death after publication](recovery.md) caused no second insertion. | One ordered writer per proposal. |
| G4 | Validated | [Competing graph commands](growth.md) acknowledged both read leases, added C, then delivered the A/B audit. The expanded obligation remained. A post-close proposal was stale and replay preserved the result. | Alternate ordering uses production graph commands over the public prefix. Physical checkout access remains serialized. |
| G5 | Validated | [Repaired proposal](growth.md) received exact evidence and no-progress diagnostics. The same valid prefix survived rejection. The base defect stayed local. | Decision count, repairs and inspections are bounded. |
| G6 | Validated | [Integration repair](growth.md) changed the trash path after two local passes. New observation, final review and committed files agreed. | Integration command is an opt-in declaration. |

## [Recovery and diagnosis](../../plans/backend-recovery/acceptance.md#recovery-and-diagnosis)

| ID | Status | Behavior, owner and product evidence | Limit or next proof |
|---|---|---|---|
| R1 | Validated | [SIGKILL cases](recovery.md) covered binding, accepted expansion, revision opening and witnessed submission. Both final multi-stop deliveries agreed with their own cold replays at positions 381 and 380. | One earlier development read reported a stale checkpoint. Its cause was not isolated. |
| R2 | Validated | [Check ownership](recovery.md) retained a live process group, then retried after exit. Both stopped cases accepted a single result. | Uncertain ownership stays blocked. |
| R3 | Validated | [Finalizer](recovery.md) recovered an intact commit once. Wrong branch with identical tree and changed committed tree both stopped. | Refused checkouts were preserved. |
| R4 | Validated | [Operator recovery](lifecycle.md) refused resume while the original marker was missing, then completed after settlement. Racing decisions returned 200 and 409. A replayed extension failed. | Positive ownership proof remains necessary. |
| R5 | Validated | [Restarted applications](lifecycle.md) restored the paused draft, kept cancellation terminal and delivered only one exact clarification answer. Revert during ownership returned 409. | Draft retention is for task-unit runs. |
| R6 | Validated | [Driver run one-start](../../../tests/integration/test_graph_run_driver.py) granted the builder and the ready README check. It recorded exit 0, one model baseline, no reviewer, zero active leases and a 1/1 start blocker. Deadline and final-turn controls remain. | Sealed evaluation allowances are unchanged. |
| R7 | Validated | [Execution trace](trace.md) joined exact prompt, turn, callbacks, command exit and output references, criteria, citations, files and next action after step summary loss and process restart. | Other adapters may report unavailable delivery. |

## [Release experiment](../../plans/backend-recovery/acceptance.md#release-experiment)

| ID | Status | Behavior and product evidence | Limit or next proof |
|---|---|---|---|
| E1 | Scripted | [Named CLI trial](release/attempts.md) used three evidence-dependent planning decisions, changed actual operations and finalized without intervention. | The scripted implementation is known in advance. Independent planning is unverified. |
| E2 | Scripted | [Exact-tree grader](release/README.md) passed 56 protected and seven app tests, then checked durable metadata in two server processes. [Independent reconstruction](validation.md) reproduced the tree and probed additional interactions. | A correct scripted result establishes the backend path and fixture. |
| E3 | Blocked | Zero authorized real attempts. No launch-default change. | Three consecutive clean, separately authorized model deliveries on one source and settings are required. |
| E4 | Validated | [Both make targets](release/current/E4-e974f09a5edbf3093420268a9183a5f1728a2c2b2828c9f52c1facb375cb5d9a.json) passed on the same source. [Operator procedure and rollback](operator.md) and [complete capture sequence](release/observations.md) are available. | E3 is still required for a release. |

## Final release checks

The source fingerprint is `efb1db568d8372c717f3f7533d56e7cdc70b64588ad6dc260e167a06b7de9623`. It covers the working source and tests, routine definitions, input contracts and release tools. It identifies these files without requiring a commit in the operator checkout. Each row in the [report](release/current/report.json) includes the fixture and definition hashes, command, outcome and sibling artifact digest. The report SHA-256 is `2dfeed90ba7d710874051dd77dbec711bb4f3407555479b53cb315f1204eb2d7`.

| Boundary | Evidence on the final source |
|---|---|
| [Fixture and controls](release/current/T0-e1ff6f128f79eb99dabb23cd48c22bb4259ab79a325311ac51a6231795975ada.json) | 17 tests passed. The baseline passed seven and failed 49 of 56 product checks. No setup errors or skips. Typed control `b0ec765a-d04b-48eb-99ab-4c9f67d4f469` reached position 534 and commit `a238c0fb8a6365f1da2b7a144d231e0c05e5e05b`. Removing the mandatory final check invalidated the result. |
| [CLI and HTTP](release/current/L1-59069e13ef34d35acc3651398fd79529c2de73421dc7a887353cd34afd617fd4.json) | `make test-codex-e2e` passed all 16 cases with installed Codex CLI 0.172.0 and local scripted responses. |
| [Restart](release/current/R1-c9ac6256c4f65cc601a71b1c279e317fee73df79ef49f8506fb2a9e25fc7b57b.json), [ownership](release/current/R2-81a3ffd5efa1237da1a00ead4245ce8e3bac21d54bd90096728c761ad0607aa9.json) and [commit recovery](release/current/R3-9990093a1c4131f3931190a39e657d1035b2cd143a1b5c949300ebabaf291237.json) | Both full-suite invocations passed every R1–R3 probe. The two multi-stop deliveries used four distinct server processes each. Live check owners settled before replacement. Branch and tree changes prevented a false success. |
| [Exact output](release/attempts.md) | Two clean scripted deliveries produced the same three trees from distinct runs. Each passed 56 protected and seven app tests and restarted with durable state. The saved bundle and independently applied patch both reproduced the graded tree. |
| Repository | `make test` passed 7,765 default tests with five environment skips, eight serial timing tests and all 1,251 parallel graph cases. The required UI subtarget also passed. UI behavior is outside this review. |
| Projection and static checks | All 1,108 tests in the ten focused projection files passed with slow cases enabled and a single worker. Ruff lint and formatting passed, Pyright reported zero errors and warnings. Projection, lifecycle, transition ownership, module import and signal routing checks passed. |

The five default skips cover invalid UTF-8 filename support and four Docker/OpenHands environment combinations. No required recovery case depended on those skips. The suites overlap, so their totals should be read separately. Raw XML, logs and the initial scripted receipt are in `tmp/backend-recovery/release-2`. A separate comparison verified all 169 mapped observations for the 28 L, D, C, G and R cases against the three captured XML files. It also checked E1 and E2 against the same full trial and T0 baseline. Individual verification accepted 35 entries out of 38, including the three overall proofs listed above.

Running the following command against the preserved report exited with make status 2 and `Recovery check failed: E3: not run`. No automated release or launch-default change follows from a scripted pass.

```sh
make check-backend-recovery-release REPORT=docs/reviews/backend-recovery/release/current/report.json
```

## R2 restart follow-up on 12 December 2026

A server restart paused a built-in check when the OS could no longer report a
live supervisor but could still see its group. Three isolated macOS probes
returned `EPERM` before the parent reaped its child and `ESRCH` afterward.
The [unreaped supervisor test](../../../tests/integration/test_graph_check_restart_ownership.py)
reproduced the premature return. Recovery now waits for group disappearance
within the original check deadline after verifying the supervisor identity.
Cleanup still requires an absent group. Both [restart cases](../../../tests/integration/test_graph_commit_process_restart.py)
completed with one accepted result and a settled checkout. This follow-up
used disposable processes and left the prior release receipts unchanged.

## Evidence chronology

The [first review](validation.md) identified gaps in launch validation, trace delivery, in-graph 413 repair, late audits, process recovery and evidence checking. Those observations predate the focused follow-ups linked above. The first broad run exposed 20 failures. The repairs covered projection schema and flexible values, command fixtures for committed programs, legacy prompt errors, strict candidate handoffs, result readback, source-stable rejection replay and planner cancellation after delivery of its tool response. The next [independent pass](independent.md) rejected seven kinds of inconsistent release evidence. All release controls use disposable state, with raw captures kept under the ignored `tmp/backend-recovery` directory.

The first full capture on source `a75c0148` stopped with one failure and 1,250 passes in parallel graph qualification. The [deadline rollback controller](../../../tests/integration/test_graph_run_driver.py) did not forward the added runtime authority flag and failed before the witness write. Forwarding the exact flag restored the cancellation and rollback assertions. The isolated test passed. A separate comparison with the XML exposed an unrecognized xdist group suffix on L4 and missing second observations for C2 and C5. The [reader regression](../../../tests/unit/test_backend_recovery_observe.py) now requires both copies to pass and rejects an unrelated group. The report and reader suites passed all 16 tests. The incomplete capture remains in `tmp/backend-recovery/release-1`.
