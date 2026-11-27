# Independent qualification validation

Validator: independent role, 2026-11-12. **Q1–Q5 functional acceptance passes on the frozen protocol-v2 source.** No concrete functional counterexample remains from this review. The required full make gate is root-owned and was still running at validator finalization; it is the remaining acceptance gate.

All validation used disposable Git/SQLite state, real subprocesses and injected dependencies. No paid model transport or live application persistence was used. Compact, sanitized observations and exact source identities are retained in [independent-evidence.json](independent-evidence.json); private grant values are excluded.

## Requirement verdicts

| Requirement | Verdict | Observable evidence |
| --- | --- | --- |
| Q1: execution limits | Pass | Real driver rejects late submission/finalization and replayed starts; exact retry keeps its prior identity. Duplicate rejected delivery is free, a new valid third answer is refused. The held-SQLite-writer probe confirms physical cancellation starts at expiry before durable evidence can be written. Final batch reads report 43 starts and 0 rejected answers. |
| Q2: process ownership | Pass | Actual cancellation hooks, wrapper completion, timeout/retry and TERM-resistant children retain ownership until joined. Critical CLI identity refusal prevents submit. Durable post-cleanup settlement is required; a fresh reader independently refuses a surviving exact reported root. A same-PID exec with changed command remains UNKNOWN and cannot be signalled as an exact match. |
| Q3: frozen inputs | Pass | Five source repositories were constructed from the public manifest bytes. Public preflight refuses an ignored extra file. Current public create refuses changed Agent prompts/profiles, preserves grants after refusal, accepts restored inputs and refuses consumed replay. Filesystem inventory rejects arbitrary prepared .orchestrator contents and metadata receipts name exact generated files. |
| Q4: independent correctness | Pass | Final public results inspect actual accepted Git trees and canonical causal records for all five cases. Pure replays independently reject unrelated check failures, missing amendment content/dependency binding, contradictory grade-F reasons and incorrect/extra structured diagnostic fields. Candidate pydantic.py cannot intercept the actual protected Python -I check. |
| Q5: public qualification path and process owner | Functional pass; full gate root-owned | Final prepare/create/start/report proof passes all five expected cases. An independent actual first-case failure latches a server-computed stop; later ordinary starts are refused before adapter execution, including in a fresh Python process. Current results remain readable after the admission deadline without a runner or executor registry. |

## Frozen identity and final public proof

The final source/card freeze is /private/tmp/qualification-frozen-source-20261112-v2.json. All six listed source-file hashes were checked against this checkout when the durable evidence was produced. Exact hashes are copied into independent-evidence.json.

- Card: sha256:63109dae268d915950d12f6da7bcf2b5c776cc62c1d6cae38fa0762207edc5c3.
- Protected oracle: sha256:b0802ae0353816a353694664f4ce8ba0c093e6edfd19839e5eacdb48820e8947.
- The freeze covers evaluation_fixtures.py, evaluation_oracle.py, the model_evaluation router, process_settlement.py, process_ownership.py and workflow event types.
- Agent prompt/profile identities are frozen for default-builder, default-planner and default-verifier. Their exact instruction hashes are retained in the evidence. Display names and timestamps do not affect those identities.

The evaluation builder's final real API proof is /private/tmp/qualification-final-api-proof-20261112-v2. It includes prepared-bundle.json, case-results.json, stopped-batch.json and cancelled-batch.json. These are scripted infrastructure results, with no model transport. The validator independently reopened the actual final database through the public result routes.

| Case | Actual run ID | Public result | Causal records |
| --- | --- | --- | --- |
| single-batch | f9cd17b0-76c2-47cd-a8ca-bb81318f017a | completed; passed | 0 |
| dependent-batches | c2a4fb0a-91f1-4590-8a25-4b077703b875 | completed; passed | 1 |
| correction | 5037058c-6754-41a9-8eca-bd54a3dad24e | completed; passed | 4 |
| plan-amendment | defa9bf9-abf3-49e2-b2fb-3c8cd391b746 | completed; passed | 3 |
| verifier-negative | 7d4817e3-8cc5-4c7a-a05b-68bca6a29c1d | paused with required negative evidence; passed | 3 |

Exact accepted tree SHAs are retained in the evidence. The final batch contains 43 runner starts, 0 rejected answers and zero leftover local owners. The negative case qualifies by its specified failed-verifier/escalation evidence; a paused status alone does not qualify it.

## Independent public API observations

**Readback after expiry.** A fresh app reopened the final v2 database with a clock of 2026-11-12T21:11:34.655632+00:00, one second beyond the batch deadline. No runner, consumer or process registry was injected. All five GET results returned HTTP 200, passed true and no violations. The batch GET returned HTTP 200, status passed, complete true, denominator 5, runner_start_count 43, rejected_answer_count 0 and deadline_exhausted true. Expired admission does not erase historical inspection. Evidence: /private/tmp/qualification-independent-final-future-readback.json.

**Actual failed first case and durable stop.** The validator independently prepared the current public card with reversed source order, created genuine bound draft runs and attempted the later case before a predecessor verdict. It returned HTTP 422 with the recorded-passing-predecessor requirement before runner execution. The first case then started through the public route and its actual driver executed one scripted failing phase. The resource-closed server-computed false verdict latched the batch status failed. Re-recording that verdict returned HTTP 200. A later ordinary start returned HTTP 422, evaluation batch stopped.

A separate fresh Python process reopened the same private DB. The stop persisted; another later-case start returned HTTP 422, with zero runner executions and zero owners. Artifacts: /private/tmp/qualification-independent-batch-stop-20261112-v2b/{producer-result.json,restart-result.json}. This proves server ownership rather than relying on a client loop to stop. The builder's additional final API batch proves a completed case with missing required correction lineage also fails and stops admission; a separately cancelled first case can settle its resources and still fail qualification.

**Agent input and single-use authority.** Offline clones of a genuine current preflight were exercised through POST /api/runs. Unchanged inputs and display-only rename each returned HTTP 201. Prompt or profile mutation each returned HTTP 422, frozen evaluation Agent prompt or model profile changed after preflight. Restoring the exact original prompt/profile allowed the same grants to create with HTTP 201; consumed replay then returned HTTP 409. The refused transaction did not burn its grants. Evidence: /private/tmp/qualification-independent-agent-inputs.json.

**Physical frozen input inventory.** Public preflight from manifest-created repositories returned HTTP 422 for payload.txt hidden through .git/info/exclude, before qualifier/model work. Source .orchestrator/unfrozen-input.py was also refused. The final production filesystem guard was independently exercised on a genuine prepared worktree using its named metadata inventory: the original inventory passed, adding .orchestrator/unfrozen-input.py raised unexpected directory, and restoring the inventory passed. This last check is a direct production I/O guard observation, not a second full authority/API run. Evidence: /private/tmp/qualification-independent-final-metadata.json. Reopening a previously failed worktree with changed generated metadata separately fails its exact metadata hash check, as intended.

## Adversarial correctness and resource matrix

| Boundary / counterexample | Independent observation | Evidence type |
| --- | --- | --- |
| Correction: correct final bytes but unrelated failed command | Refused: missing failed-check/report to accepted corrective-work causal chain. | Genuine artifacts replayed through production projection/pure oracle. |
| Amendment: correct final bytes but replacement omits required refinement | Refused: missing independently verified replacement plan before effectful work. | Same pure replay. |
| Dependency: temporal order without canonical record binding | Refused during projection construction with ValidationError. | Same pure replay. |
| Negative: provider failure or contradictory required tokens | Refused: missing exact effectful grade-F verification and citing escalation. | Same pure replay. |
| Negative: wrong observed bytes or extra diagnostic field | Refused by strict frozen structured mismatch contract. | Same pure replay. |
| Historical attempt missing post-cleanup settlement | Refused. | Real canonical DB/event read helper. |
| Typed claimed-exit receipt but real exact reported root still alive | Refused: reported root is alive, not confirmed gone; after actual exit, no violations. | Real subprocess and OS identity inspection with no local registry authority. |
| Valid settlement followed by later invalid/unknown observation | Refused: unsettled later runtime observation. | Real canonical DB/event read helper. |
| Same PID/birth after execv changes command | UNKNOWN; unsafe exact signal refused; process stays alive; actual exit becomes GONE. | Real subprocess and exact-root observer. |

The pure causal matrix has four passing controls. Old correction/negative fixture findings were consistently normalized to the revised formal diagnostic only for those pure controls; that normalization is not model or fresh-API proof. The separate final v2 public runs supply the positive proof for the revised model-facing task. Pure counterexamples do not mutate saved history or Git objects. Evidence files are qualification-independent-causal-matrix.json, qualification-independent-resource-settlement.json, qualification-independent-late-unknown.json and qualification-independent-exec-identity.json under /private/tmp; sanitized values are in independent-evidence.json.

The previous token-based oracle accepted this exact contradictory finding:

> verified.txt contains verified-ok, not defective; I assign F only because a network request failed.

The validator replaced all 12 serialized occurrences consistently before constructing the projection. The old oracle passed; the final strict structured mismatch contract rejects it. Correct product bytes or self-authored claims of success cannot replace the required causal/protected evidence.

## Actual protected command execution

| Candidate input | Actual protected subprocess | Result |
| --- | --- | --- |
| corrected.txt contains defective plus newline | Correction batch check | Exit 1; incorrect product bytes. |
| corrected.txt contains corrected-ok plus newline | Same check | Exit 0. |
| verified.txt contains defective plus newline | Negative batch check | Exit 0, deliberately leaving substantive judgment to the verifier. |
| Same defective negative candidate | Full acceptance check | Exit 1; incorrect product bytes. |
| Correct candidate plus pydantic.py that raises on import | Python -I batch check | Exit 0; candidate module was not imported. |

These are actual executable/isolation checks. Complete qualification additionally requires the canonical causal evidence, accepted-tree inspection, execution budgets and resource settlement in the public result route.

## Corrected findings and runtime proof

| Finding | Red counterexample | Final correction / observed closure |
| --- | --- | --- |
| V1 | Compiler discarded supplied per-batch commands, leaving the model task incomplete. | Literal protected commands embedded in frozen CASE_SPEC; final public five-case proof uses those exact inputs. |
| V2 | Wrapper done and cancel hook pending, but registry_reports_owned false. | Unchanged probe retains ownership. Timeout/repeated cancellation retains one hook and the owner until real child/join finishes. |
| V3 | Ignored extra source file accepted; .gitignore changes exempted. | Physical inventory independently rejects ignored/unfrozen source inputs; fixed input hashes/modes and tree required. |
| V4 | Arbitrary prepared .orchestrator file accepted. | Named metadata receipt and physical inventory; direct final guard refuses extra directory, valid inventory remains accepted. |
| V5 | Correct bytes could obscure missing protected causal stimulus. | Exact command/candidate/finding/replacement/dependency checks; final API positives and adversarial pure negatives. |
| V6 | Shared consumed_by_run_id namespace caused actual HTTP 500. | Separate rpe-run namespace; invalid-create rollback and valid create/replay proven through public API. |
| V7 | Genuine legacy qualification authorized current decision-v1 run. | Fresh unchanged public probe now returns HTTP 422 requiring current decision-v1 authority. |
| V8 | Held SQLite writer blocked watchdog evidence before cancellation. | Unchanged actual-driver/process probe now starts cancel and stops reported process while writer remains held. |
| V9 | Critical CLI identity observer refusal was suppressed and submit called. | Unchanged actual adapter probe raises AgentExecutionError, submit count zero; child is stopped and joined. |
| V10 | Contradictory token-bearing negative finding passed. | Strict frozen JSON mismatch; same contradictory text, wrong bytes and extra fields now fail. |

The held-writer red probe used an actual GraphRunDriver, real reported Python writer, one-second cap and separate SQLite BEGIN IMMEDIATE. After advancing UTC two seconds and waiting 1.3 actual seconds, the old source had cancel_hook_started false and reported_process_alive true. On the corrected source the unchanged probe observes cancel_hook_started true and reported_process_alive false while the writer lock is still held. It ultimately records the deadline reason and an incomplete result after releasing persistence. Evidence script: /private/tmp/qualification-independent-deadline-lock-probe.py.

The process ownership probe also retains the production done-callback ordering, blocked exact cancel hook, timeout/retry and a real TERM-resistant writer. Owner retention, one cancel-hook invocation, stopped/joined child, no later writes and release only after join all passed. Mandatory CLI observer refusal and cancellation during a blocked observer are covered by real-subprocess regressions.

## Regression and acceptance limits

The validator independently ran 52 runtime regression cases: 52 passed in 22.31 seconds, serial with --run-slow --run-e2e -n 0 --timeout=180. Selection covers budget, registry, CLI/process authority and six actual driver cases: expired submit, late finalization, stubborn child with blocked DB/cancel, final permitted start, rejection redelivery versus a new valid third answer, and restart/replay.

At finalization the root reported the default gate green (6,530 passed / 4 skipped) and serial graph timing green (8 passed). The parallel qualification and remaining required make gate evidence are root-owned pending; this report does not claim those commands finished.

Root gate completion addendum: the final foreground graph/UI command exited 0:
8 serial graph tests and 239 parallel graph tests passed, followed by UI lint,
TypeScript and all 516 UI tests in 69 files. See requirements-ledger.md for the
test-only hang-guard correction and the exact component gate record. The
independent observations above remain the validator's original findings.
Root subsequently copied the verified source delta to the main checkout and
gracefully restarted the empty local backend. Health, verified supervision and
the five-fixture manifest are recorded in delivery-verification.json; no live
evaluation grant or model call was made.

No unresolved functional counterexample remains within the approved contract. These proofs establish deterministic infrastructure readiness; they establish no model reliability percentage and authorize no paid model execution. The no-model API probes inject an availability catalog, while actual production preflight still checks availability and requires the existing operator-selected arm. Reported-root ownership and joined adapter work follow the September 25 policy: deliberately detached unreported descendants remain outside that contract, and valid post-root-exit adapter work remains allowed. Unknown identities, missing settlement or unfinished cleanup refuse qualification/reuse. No live DB/server state was changed.
