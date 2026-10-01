# Independent validation — F01 and F03

Validated on 1 October 2026 in `/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world`. This was a read/test-only implementation review: the validator changed no application code or tests and made no commit. All databases and Git repositories used by the probes were disposable. No live orchestrator database or paid model transport was used.

The focused acceptance checks pass on the final inspected source. The full merged gate remains parent-owned. These findings describe the isolated worktree, not a deployed change. Historical data in the old identity format remains unsupported; this work adds no schema or identity migration and did not update operational data.

## Independent extensions and product observations

| Boundary | Evidence and observed result |
| --- | --- |
| Real execution → graph history API | A fresh production driver run dispatched worker then verifier and completed. `/api/runs/{id}/trace` returned two finalized execution receipts, each with the correct explicit owner, node role, 13 input tokens, five output tokens, and unavailable pricing. |
| Repeated same-node history, pagination, append during pagination | After that run, additional schema-valid lease/baseline/usage facts were appended through the production `GraphEventStore` and reducer into the same disposable database. Three pages of sizes 2, 2, 1 retained five distinct execution IDs, including repeated executions of the original worker node. A new baseline appended after page one did not shift, duplicate, or skip the older pages. This extension proves the read contract against accepted canonical facts; it does not claim a second real retry dispatch occurred. |
| Usage identity and completeness | A duplicated usage key was counted once. Two models in one execution produced exactly 18 input / five output tokens, 741 ms and seven actions; latency/actions were counted once and a captured zero cost stayed `0.0`. An execution with only index 1 of two usage facts was marked incomplete and missing rates produced null cost. An execution with no usage facts returned `usage: null`. |
| Detail/digest/activity/SSE/current evidence | The independently rerun production observability test checks completed task parity, worker/verifier receipts, activity and SSE labels, and the actual current-node output. The history UI tests consume a newly generated production probe's exact serialized API responses, including separate pages and current-node evidence. The UI explicitly distinguishes current node evidence from an execution receipt and states that historical transcripts are unavailable. |
| Bounds and unavailable read models | Independently rerun API tests returned 422 for invalid limits/cursors, distinguished an empty draft from unavailable non-draft history, and exposed unavailable/null structure in both detail and digest when the maintained summary was truncated. Missing model usage retained 741 ms and seven maintained actions and left cost unavailable. Source inspection confirmed scalar history reads and no checkpoint replay or legacy attempt hydration in the new history reader. |
| Saved identity, edited labels, independent runs, pause/resume | Two real API-created runs used routines saved to disk and parsed again, before and after step/task label changes. Both went through graph seed, start, pause and resume commands and fresh public detail reads. `(a/b,c)` stayed region `5002625f-dd06-5cde-9c4f-d9d9d899bbb4`; `(a,b/c)` stayed `f35be0b8-7efc-5766-b0ad-66f5899573f0`. Labels changed from `Original …` to `Renamed …`; regions remained distinct and unchanged. Pause/resume statuses read `paused` then `active`. |
| API owner rejection | Actual `POST /api/runs` rejected duplicate steps and duplicate tasks within one step with 422. The extended three-owner compiler collision described below now also returns 422 before seeding. |
| Exact UI clarification serialization | The actual `ui/src/api/client.ts` was bundled with the disposable proof server's base URL and executed with native fetch, without replacing its request code. `getPendingClarification` succeeded for `/tasks/c/clarifications/pending?step_id=a%2Fb` and `/tasks/b%2Fc/clarifications/pending?step_id=a`. Both returned the correct empty result. The integration suite separately verifies a real pending clarification remains owned only by `(a/b,c)`. |
| Dynamic ownership and retries | Final focused tests pass for admitted dynamic nodes, revision worker/verifier ownership, region-reassignment rejection, duplicate explicit-owner rejection, and an ownerless companion inheriting an explicit owner regardless of operation order. Source review confirms maintained node detail carries explicit IDs and labels and the read contract revision is 11. |
| Removal and identity consumers | Searches found no retained `RunTraceAttempt`, `RunTracePhase`, attempt-log hook/client, or deleted legacy log-viewer/accounting references in current API/UI source. The current task hook resolves the explicit owner and uses the backend's opaque region key; it does not split the region string. |

## Defects found and closed during this review

1. **Generated task-node collision beyond the original slash pair.** The valid owner set `(a/b,c)`, `(a,b/c)`, `(01-a,b-c-01)` originally compiled two nodes named `worker-01-a-b-c-01`: positional disambiguation of the first owner collided with the third owner's natural stem. I reproduced the duplicate directly before reporting it. The builder added a generic duplicate generated-node guard and made public routine validation compile the actual static topology. The exact request now returns HTTP 422: `duplicate graph node 'worker-01-a-b-c-01' generated for owners [('a/b', 'c'), ('01-a', 'b-c-01')]`.
2. **Same-patch companion ownership.** Inspection found that an explicitly owned worker and an ownerless verifier for the same newly created region could normalize to different owners. The builder added a prepass over explicit owners. Independently rerun tests now pass with the verifier both before and after the worker.
3. **Remaining UI slash fallback keys.** I identified fallback concatenation in Dashboard and TaskFilesPanel. The builder replaced those with lossless compound keys. These were missing-region fallback paths, not a demonstrated current canonical-region collision.

No unresolved F01/F03 defect was demonstrated in this bounded validation. This does not establish correctness over every scheduler/recovery interleaving. In particular, repeated execution readback was extended with accepted canonical facts, and the actual scripted driver proof covered one worker and one verifier. No model-reliability claim is made.

## Commands and results

With `UV_CACHE_DIR=/private/tmp/task-world-uv-cache`, `PYTHONPATH=$PWD/src:$PWD`, `uv run --no-sync --offline`, and pytest cache `/private/tmp/task-world-architecture-pytest-cache`:

- Initial combined focused Python selection: **20 passed** — history API, real production observability API test, graph readback labels, task-owner unit tests and task-owner API tests.
- Final F03 rerun after collision/companion fixes: **17 passed** — `tests/unit/test_task_owner_identity.py` and `tests/integration/test_task_owner_identity.py`.
- Independent UI selection: **10 passed** — RunTraceExplorer, taskIdentity, ActivityFeed.dynamicIdentity, RunCard.dynamicIdentity. The readback cases spawn their real API probe; they do not invent successful trace DTOs.
- The standalone extension probe: **PASS**, including repeated-node usage/page assertions, saved label identity, pause/resume readback, duplicate-owner 422, and adversarial generated-ID 422.
- Exact bundled UI clarification client requests: **PASS** for both slash-containing owner pairs.
- `git diff --check`: passed at inspection time.

Counts overlap and should not be added into a distinct total. No full suite, performance qualification, deployment, or commit was run by this validator.

## Retained evidence

- `evidence/readback-identity/independent-proof.json`: actual API trace pages, owner snapshots, duplicate-owner responses and corrected collision response.
- `evidence/readback-identity/independent-probe.py.txt`: standalone reproducible probe source (text suffix keeps an ad hoc evidence script outside test/lint discovery). Run with `uv run --no-sync --offline python <path>` from the worktree; it writes its JSON receipt to `/private/tmp/readback-identity-independent-proof.json`.
- `evidence/readback-identity/client-clarification-proof.json`: exact serialized URLs and native-fetch results from the real UI client against the builder's disposable HTTP app.

The first ad hoc prototype was corrected to supply matching lease facts before baseline facts (the reducer properly rejected the absent lease), and to complete both pause/resume lifecycle passes before asserting final status. These were probe setup corrections, not product defects.

## Final narrow F03 boundary recheck

After the initial review, the builder corrected normalization of malformed supplied dynamic owners and prohibited input-template markers in persistent owner IDs. I independently reread those changes and checked only that boundary.

Source now defaults an owner only when its supplied value is null/missing. Non-null values are retained and both IDs are validated against `RoutineOwnerId`; existing-region comparisons use equality rather than membership in a set, avoiding an unhashable-value `TypeError`. The shared owner validator rejects `{{` and `}}`, so runtime inputs cannot reinterpret a declared persistent key.

The independent extension matrix covered 36 dynamic admissions: both `step_id` and `task_id`, new and existing regions, and each of integer, boolean, empty list, object, nonempty list, empty string, opening template marker, closing template marker, and traversal value. Every case returned `graph_patch_rejected`, created no node, and raised no uncontrolled exception. This confirms rejection rather than silent normalization.

For the same nine malformed values in each declared step/task ID, 18 raw JSON requests through the real disposable app returned HTTP 422 from `POST /api/runs`. Each corresponding YAML request to `POST /api/routines/validate` returned HTTP 200 with `valid: false` and validation errors. The create requests supplied an `owner` runtime input, so marker rejection happened before that input could replace the key.

Focused regression rerun: **14 unit cases passed**, covering malformed dynamic owners, invalid/template declared owners, and companion ordering; **one real API integration case passed**, proving parameterized task content and the dynamic routine remain accepted before runtime inputs. The source was not changed by this validator, no heavy suite was run, and no test process remains active.

Additional receipts:

- `evidence/readback-identity/final-owner-boundary-proof.json`
- `evidence/readback-identity/final-owner-boundary-probe.py.txt`

No failure was found in this narrow follow-up. Results remain bounded to the tested identity/validation paths; the merged gate remains parent-owned.
