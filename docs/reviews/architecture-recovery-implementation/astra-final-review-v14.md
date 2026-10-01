# Fresh Astra Medium final gap review — v14

**Verdict: NOT CLEAN. G30 reopens R04: historical higher phase-local counters still own current attempt/budget metadata and suppress the canonical current grade.** G29's exact candidate/report ownership correction passes independently rerun controls. Another augmented correction and fresh full-target review are required.

Fresh role `/root/astra_final_gap_review_v14`, requested Astra Medium with no inherited conversation. Acknowledged immutable criteria-v14 SHA-256 `169b04d992d9dd7f4668dd8e9f1ac0782f9221918f5d69957a45e5fd1037fa9c`. Reviewed the original implementation prompt, recommendations, original report/all21 finding summaries and sidecar scope/evidence, recorded owner decisions, local instructions/architecture/proof obligations,17-row ledger/scope map, previous fresh v8/v10/v12/v13 reports, ordinary proof reports, builder/v14 and fresh verifier/v14 evidence. Mechanical inventory confirms exactly21 original finding IDs map into17 requirement rows.

All1,172 gate11 source hashes matched current files before and after these probes. Gate11 before/after maps are identical. `/private/tmp/astra-v14-review-binding.json` records criteria, source and new evidence digests. I changed no production source, tests, criteria, ledger, Git, auth or live database/history. New scripts, disposable SQLite and evidence are under `/private/tmp`; no model transport or application lifespan over copied history was started.

## G30 — highest historical local counter overrides current execution metadata (R04, P2)

Owning boundary: `GraphRunLifecycleService.task_progress`, `src/orchestrator/graph_runtime/lifecycle_service.py`. Its report branch now correctly selects exact canonical candidate/report authority, but the same reader still selects retry policy by `(attempt, row.kind == "worker")` across every retained worker/verifier row and sets current attempt to their numeric maximum. It then gates current grades with `report_attempt == value["attempt_number"]`. Thus unrelated historical counters can suppress an exactly identified, genuinely accepted current report. `api/presenters/graph_steps.py` and actual `RunBoard` expose that result.

This is a provenance defect, not a request for a global task counter or a change to intentional same-attempt worker policy precedence. Independent nodes legitimately have local counters. Prior real leased planner evidence established multiple worker/verifier pairs in one region are supported. The new probes additionally exercise current report admission through the actual controller.

Reproduce from the implementation worktree:

```
PYTHONPATH=. UV_CACHE_DIR=/private/tmp/astra-v14-uv-cache uv run --no-sync python /private/tmp/astra-v14/higher-old-budget.py
PYTHONPATH=. UV_CACHE_DIR=/private/tmp/astra-v14-uv-cache uv run --no-sync python /private/tmp/astra-v14/lower-old-budget.py
```

Both scripts create disposable real SQLite and supported retained histories for older candidate1 and newer candidate2. Candidate2's worker is localattempt2/max5. Its current verifier has a genuine matching lease/input binding/requirement and submits C/failed through real `GraphController.submit_callback`; durable `callback_accepted`, accepted report, `verification_failed`, completed-node and released-lease events result. Actual run/full-node GETs return200, and both explicit maintained/archival owner rebuilds preserve identical steps.

The two scripts differ only in the prior candidate's verifier local counter:

| Prior candidate verifier | Actual current run summary | Expected |
| --- | --- | --- |
| localattempt1 | current2/max5, gradeC, current outcome failed | Control passes |
| localattempt3 | current3/max3, grade null, outcome at purported current3 null; C/failed remains only at history2 | Current2/max5/C must remain unchanged by old verifier metadata |

Both old and current exact reports remain in full-node detail. Current blockers are correctly the current candidate's revision/requirement reasons; G29 is not being reasserted under another name. The remaining numeric selection is what conceals current grade and labels historical budget as current.

`higher-old-exhausted.py/.json` confirms the same interaction with a different owner: production `GraphController.agent_died` actually exhausts an older leased worker at3/max3, then newer worker2/max5/candidate2 receives the real current C verifier callback. Typed old exhaustion is correctly suppressed as current disposition by G28, but its local counter/budget still leak as current3/max3 and suppress C. This joins both actual command producers with retained candidate/worker setup; it is not a claim of a full modern recovery-planner execution.

Additional controls, all actual API200 and rebuild-equal:

- `higher-old-active.py/.json`: after current failed report, add a newer leased running replacement worker2/max5. Historical3/max3 still wins. Canonical region remains needs_revision because its prior candidate is still current; no invented in_progress claim. Suppressing old current grade for this active incarnation is appropriate; the budget label remains wrong.
- `higher-old-ready.py/.json`: a ready replacement worker2/max5 also retains historical3/max3. This is a retained-history readback input, not proof of a new production scheduling transition.
- `higher-old-passed.py/.json`: real current verifier accepts A/passed for candidate2, yet summary still says3/max3/null grade and labels passed at history2. Canonical task is pending in this bounded fixture; this proves accepted report handling, **not** complete task acceptance/finalization.

`render.ts` builds and renders the actual current RunBoard from all five API responses, using installed esbuild and react-dom/server. The paired bad case shows **Attempt3of3** and omits C; paired control shows **Attempt2of5** and C. `render.json` contains actual HTML and boolean observations. This is component SSR, not browser interaction. `g30-assertions.py/.log` independently asserts intended equality of current attempt, limit and grade between paired cases and intentionally exits1 on the observed defect; it also verifies actual callback acceptance, full-node200 and rebuild equality. It does not assert the defect is desired.

### Correction acceptance

Select current attempt and applicable retry policy from canonical current execution/work/candidate provenance, consistently with current report ownership. Keep historical attempts and exact reports available without allowing a higher unrelated counter to define current state or gate the current grade. Preserve worker2/max5 versus verifier2/max3 precedence, a genuinely later verifier3/max3 with no report yielding no current grade, revision-ready action reasons, current exhaustion, and bounded repair-free serving. Handle ambiguous historical provenance explicitly. Revalidate active/ready/current-report and historical-higher-counter interactions through producer/storage/rebuild/API/RunBoard, and generated plus declared task summaries. Do not infer chronology from local numeric counters or node names.

## Independently rerun green controls

Inspected and copied the ordinary verifier scripts to `/private/tmp/astra-v14`, then executed against fresh disposable state: `same-candidate-producer`, `reused-verifier-producer`, `passed-assert`, `producer`, `pending`, `late-output`, `missing-report`, `bounded-101`, `route-isolation`, `grade-budget`, and `revision-ready`. All11 exited0. These retain real repeated same-candidate and same-verifier-generation2 accepted callbacks; current C ownership despite old passed/A collision; typed exhaustion; pending sibling/late-output provenance; explicit missing-authority unavailability and owner repair;101 declared regions with100 bounded authority owners; two-app collaborator isolation; same-local worker budget precedence/later-verifier3-null; and revision-ready reasons. Results and logs are independently generated in this review, not copied success claims. They do not cover G30 until the additional old-higher-counter probes.

## Full-target reconciliation

Other product receipts remain attributed to their original verifiers/root. I did not regenerate all browser/driver/62GB restore proofs. No additional mechanically demonstrated defect beyond G30 is asserted.

| Rows / original findings | Evidence-backed assessment and limits |
| --- | --- |
| R01 / UI-IDENTITY-03 | Actual leased duplicate declared-task clarification/answer/retry/verifier isolation, canonical rebuild and real browser serialized answer routes are retained. Generated same-name planner-group navigation, inspector/activity and output-batcher ownership have later independent receipts. Historical ambiguous identity is explicit. |
| R02 / STRUCT-08 | Real retained detail/prompt/file/inspector browser receipts, late-page coherent node lookup, positive file records, normal completed cache preservation and original broken-history automatic recovery exist. Missing exact historical prompts remain unavailable. G30 affects summary metadata consumed beside these details. |
| R03 / LIFE-03 | Exact owner-approved58 mode-sensitive retirement is explicit and immutable; audit/Git preserved. Current root refresh has174 retired detail/start/resume404s,38 retained graph200s,117956 events/96 audit rows unchanged and repeated bootstrap stable. Prior full62GB fresh restore remains separately source-bound; current full-DB refresh and96-carrier bootstrap are not a second full restore. |
| R04 / UI-IDENTITY-05 | Reopened by G30 despite corrected typed/current exhaustion and exact report ownership. Current metadata must share ownership with current report selection. |
| R05 / LIFE-02 | Retained actual confirmation/cancel requests, skipped agent notice, identified lifecycle and correctly process-wired fresh shutdown recovery support OptionC. Omitted-registry setup remains a fixture limitation. |
| R06 / UI-IDENTITY-01,04 | Actual unavailable→available/stopping→terminal browser receipts and retained compound final output support the requested behavior. Missing authority was independently rerun here. |
| R07 / STRUCT-02 | Typed injected submission collaborators, durable lock/admission/receipt/redelivery/cancellation/crash/restart proofs replace executor-private wrapping. Cached per-app dependency ownership independently passes again. |
| R08 / STRUCT-01 | Fresh import/qualification/public export and normal startup receipts support targeted lazy loading; eager scenario helpers3→0, eager SCC5→2. Remaining potential coupling is documented, not claimed removed. |
| R09 / STRUCT-04 | Actual qualification/create requests establish consumed409 independent of wording, unknown/invalid422, and typed downstream unbound cause. No invented unreachable HTTP cause. |
| R10 / STRUCT-07, CONTRACT-03,04 | Deterministic CLI/Codex/OpenHands exact scoped URL, adapter-to-durable acceptance/rejection/duplicate/replay and owned root/thread cleanup receipts remain. Docker container lifecycle and MCP scope remain explicitly **unproven**, permitted by the original unavailable-environment rule. No paid model reliability or arbitrary detached-descendant containment claim. |
| R11 / LIFE-01 | Production command/durable callback/restart receipts pin completed authority rejection versus permitted late evidence-only callbacks, preserving failed/cancelled behavior. Safeguard, not a claimed previously reachable completed mutation. |
| R12 / STRUCT-03,LIFE-05 | Bounded reference/public-contract inventory supports unused internal removal; actual detection/factory/public prompt receipts retain live path. ToolDetector/RunnerFactory map is corrected. Unknown third-party internal consumers were not claimed surveyed. |
| R13 / CONTRACT-01 | Real strict API/stored0/1/16/17 and durable16-start restart enforcement proof supports shared bound/single counter. This run-level budget is distinct from G30's node retry metadata. |
| A01 / STRUCT-05 | Representative transitive query map establishes genuine joined projection reads and preserves immutable public ownership. Scoped existing-behavior disposition; no exhaustive440-function or identity-only redesign claim. |
| A02 / STRUCT-06 | Explicit consumer meanings and real mutation/cancel/reducer/prompt probes preserve terminal versus dead-source versus successful distinctions; no forced universal predicate. |
| A03 / CONTRACT-02 | Original invalid finalized checkpoint and45 omission controls, six-phase/legacy carriers and replay/checkpoint safeguards have independent receipts. Current960 pure closure supports regression, not artifact-resolution claims. |
| A04 / LIFE-04 | Retained paired failed list/detail marker readback and identified driver resume show marker is display-only compatibility, not authority. No unsupported history cutoff. |

Root gate11 is source-bound regression evidence:6,305 default Python passed/4 skipped,123 qualification (8+115),511 UI/66 files, Pyright0, Ruff/format/UI checks and permanent boundaries; pure projection closure960passed10.58s. I inspected saved gate results and matched source hashes, but did not rerun the full gate. They cannot close the newly reproduced product counterexample.

Record G30, issue identical revised full criteria to fresh builder/verifier roles, correct the coherent current-metadata owner, run required gates, then obtain another fresh Astra Medium full-target review. Retain this report, `/private/tmp/astra-v14-review-binding.json`, and `/private/tmp/astra-v14/` evidence. Whole-task acceptance remains blocked by G30; R10's permitted environmental limitation remains visible separately.
