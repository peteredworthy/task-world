# C4 · Persisted refusal of a substituted check

The [named-preset restart test](../../../tests/integration/test_coding_fault_readback.py) extends the [in-memory binding controls](coding.md). Run it with the normal development environment.

```sh
uv run pytest -n 0 --run-slow -q -rP tests/integration/test_coding_fault_readback.py --tb=short
```

The fixture commits a one-file variant of `feature-delivery-fixed` with two approved commands. The last argument distinguishes the invocations. Public qualification, creation and start lead to a completed control with two separate passing receipts for the same candidate. The test then stops that application, copies the event prefix ending before the reviewer's lease and substitutes the first check receipt on the second port. It persists the damaged prefix through the event store in a fresh disposable database. The original database remains intact.

For run `ee5b554c-b524-40b7-b4bf-ada4b478dbb2`, the production driver and signal consumer paused the restored run. No new runner baseline or physical agent start occurred. The run API returned the following durable error.

> graph has failed node(s): verifier-delivery-base: base: check_result_1 does not prove the bound candidate and invocation

The result API returned 409. Reading the run again returned the identical error and left the event count unchanged. The focused test passed in 14.67 seconds. Ruff and Pyright passed on the test file.

This is a fresh application and database in one test process. The deliberate substitution represents damaged history. The control uses scripted agent responses and real command processes. Separate [process recovery tests](recovery.md) cover server death.
