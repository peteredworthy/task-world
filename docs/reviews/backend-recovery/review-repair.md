# Task acceptance and audit repair · 12 December 2026

**The two reported stalls are fixed for new runs using the revised routine.** These experiments demonstrate backend behavior with controlled inputs. No independent model delivery ran. Leave the default unchanged.

| Counterexample | Before | After |
|---|---|---|
| [Local review](../../../tests/integration/test_delivery_task_acceptance.py) | A valid first module exhausted three attempts because the second module was missing. | The reviewer rejected a missing local test even though the command exited zero. With that test added, the first module passed. The feature stayed open. |
| [Negative audit](../../../tests/integration/test_delivery_review_repair.py) | A missing output left no work. Resume returned to the same pause. | One correction received the finding. The earlier task stayed closed. A new audit passed on the changed tree. Exhausting the decision limit exposed the finding and withheld the commit. |
| Stale audit sources | Completion could accept a current verdict with obsolete source IDs while result readback refused it. | The same substitution now blocks both. |
| [Concurrent check and audit](../../../tests/integration/test_delivery_integration.py) | The command could trigger repair. The independent verdict alone could not. | Both arrival orders produced one correction for either a passing or failing command paired with a failed review. A dispatched question stayed unchanged. |

## Repeating the missing search case

Run `653e35ef-7a57-4277-9f11-6a27ae4a9d2e` used the normal CLI, local Codex app-server and a disposable target. The scripted planner requested a finish after history and quota. The first auditor ran `grep -n 'search' main.py` and found no route.

| Observed fact | Value |
|---|---|
| Finding | Section 3 requires /api/search. No search route in main.py. |
| Record received by the next planner and corrective worker | `semantic-artifact-exec-f1611877c6c346db9f61b1ee6b5fefa6-semantic_artifact` |
| Audit trace | `acknowledged`, then `replanning_opened` |
| Fresh command | `check-exec-1e5b3a273d0e4f42a9100657ca259e8e` ran the application tests and function inventory, exit 0 |
| New verdict | `semantic-artifact-exec-5721be4918f04248aed818bcbde8fb9d-semantic_artifact`, passed |
| Commit from branch receipt | `d0e5ed0aa70a8855826991d04aa4f11cb2917abb` |
| Independently graded tree | `e8b8fa7110d47f7aa081180e5fa4fb1138266690` |

The grader passed 56 protected cases, seven application tests and a process restart. All 15 leases were released. The scheduler and pending actions were empty. The scripted worker used prepared solution files. The grade establishes correctness of those bytes. It says nothing about an independent model's ability to produce them.

## Checks

`make test` passed 7,768 default tests with five skips, eight serial timing tests, 1,254 graph cases and 532 UI tests. `make test-codex-e2e` passed 16 local transport cases. Ruff, Pyright and the graph projection boundary check passed.

The [collector](../../../scripts/backend_recovery/observe.py) now includes the local and negative audit controls in C1 and G6. Both contribute to the architecture proof. The source fingerprint was `18992a16d875827db746b595ee459b8cbcef87341ffd8b4ea09744bcef375220`. Local receipts are under `tmp/review-dec12/suite/`. Use the [capture procedure](release/observations.md) to recreate them.

The complete release check still refuses promotion at **E3, no real trials**. The [revised plan](../../plans/2026-12-11-backend-recovery.md) specifies how to test that claim without supplying the decisions, reviews or code.
