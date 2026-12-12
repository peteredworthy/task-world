# Growth, failed observations and late audit evidence

The [coding declaration](../../../src/orchestrator/config/coding.py) sets the permitted scope, named duties, approved checks, decision limit and local revision budget. The [compiler](../../../src/orchestrator/graph/compiler.py) expands one writer at a time. A proposal can also add up to four separately bound inspections. All must reach the writer. Accepted work remains in order. The next question receives the exact prior check and review IDs, changed tree, remaining duties and original specification. Returning `finish` assigns the remaining work. Final acceptance still requires proof on the last tree.

The cases below used committed routines, public qualification, creation and start, disposable Git and SQLite, the normal driver and scripted agents. Public readback and the final commit were checked independently of the runner. Identifiers describe focused runs. The release report links the repeated test results to the source fingerprint.

```sh
uv run pytest -q -n 3 --dist load -rP --run-slow --tb=short \
  tests/integration/test_delivery_growth.py \
  tests/integration/test_delivery_amendments.py \
  tests/integration/test_delivery_integration.py
```

## G1 and G2 · Same preset on a CLI

For [CSV export](../../../tests/integration/test_delivery_growth.py), the inventory reader examined the committed entry points. The planner requested a separate inspection for each file. Each observation carried the path that the writer needed. The reviewer read the candidate past byte 4,096 and matched its digest. The test executed each CLI directly from the committed Git blob in a fresh interpreter. The JSON output and CSV parser both returned one row with the exact strings `one,two` and `say "hi"`.

| Run | Observed paths | Bound inspections | Commit |
|---|---|---:|---|
| `48b1788f-ab63-46c0-8be9-555cfe971549` | `export.py` | 1 | `83c517115e41be0f42190a99fcd68e2ef33c9c1d` |
| `1f8a7980-3a7b-48ef-a7a3-a8d9df928ace` | `export_one.py`, `export_two.py` | 2 | `e70345a2b558aa093fb3b2e74fb04388ffce37e5` |

Both installs used the same shipped file bytes. Temporary Git commit times may differ. The same work was compiled as a fixed declaration. Comparison kept every node, edge and unit declaration for the work, including contracts, access rights, inputs, outputs, command arguments and audit dependencies. It removed the startup inventory and planner, run and patch IDs, and absent optional values normalized to null by the compiler. Both comparisons passed.

## G3, G4 and G5 · Competing answers

The [amendment test](../../../tests/integration/test_delivery_amendments.py) first reproduced two generic rejection messages that prevented the planner from repairing the request. Run `aa7afd35-c437-4681-b0e4-08200207efa7` received a specific request to cite each source on the initial question, then a specific no-progress reason after trying to repeat a completed objective under a new key. Corrections on those same questions added exactly two pieces of work. No writer was created for the repeated proposal. The local base-file failure reopened its own revision.

The [ordering test](../../../tests/integration/test_delivery_integration.py) used run `3800c2aa-0db8-4d26-be9b-3fb3b937aafc` and commit `26f62c8f7f5860e331a6d743b7ae7a1cf89d263e`. The public run required a third change after two local passes and returned the third audit. The alternate order was exercised through the graph command boundary. Physical access to one local checkout remains serialized. Trying to make one physical reader wait for the second one while holding the checkout timed out, so the test uses the accepted two-unit prefix, actual observations and a new deterministic event sequence for this race.

1. Grant and acknowledge both read leases. Capture the audit input on the A and B tree. Accept the integration failure. Its arrival leaves the previously bound audit question unchanged.
2. Try nine invalid amendments covering identity reuse, scope, missing or conflicting dependencies, self-dependency, nonexistent predecessor, replacement checks, an invented duty and missing or fabricated evidence. Each returns only a conflict. Executable state stays unchanged.
3. Accept the valid C proposal. Deliver the A and B answer after C exists. Its audit stays in history. Result resolution refuses closure while C is outstanding. Full replay reproduces the same projection.
4. Deliver the delayed proposal against the completed public history. It returns a stale callback. The fresh result is unchanged on replay.

The [interruption test](recovery.md) separately kills the serving process after an accepted expansion. It finds one writer and one accepted effect on restart.

## D3 and G6 · One graph through a failed observation and local repair

Run `7548e5c5-e7d7-41a8-9dee-fb5df271c34e` passed local review of version and trash restore. The public integration command exited zero on that candidate and reported a 413 with a lost entry. Its accepted record was `semantic-artifact-exec-7f41e86e7ed14657a57250d3c38028ae-semantic_artifact`. The command is a deterministic product probe over files, not a hosted HTTP service. The separately graded workspace actually exercises HTTP restore and quota behavior.

The planner cited that observation and added only a repair to the trash path. The worker received both the observation and its record ID. Its first repair still lost the entry. The mandatory check exited nonzero, named the HTTP 413 requirement and reopened that unit. Final revisions were 1, 1 and 2. The corrected command produced `semantic-artifact-exec-e2d0b1e09a70402f8b5fc93a90ab1cd9-semantic_artifact` with preservation true. Only that record satisfied the final audit. Both files in `039d375a1c84698dfcafd495c7241b50d785ba3e` had quota enforcement and no obligations remained.

## Current bounds

This preset appends work to a verified prefix. It supports a bounded inspection join and one dependent writer per decision. It does not expose arbitrary rewrites of pending tasks or simultaneous writers. Local repair and bounded escalation use the existing task-unit controls. The integration command and concurrent audit policy are optional routine declarations. The workspace release trial uses the shipped YAML unchanged.
