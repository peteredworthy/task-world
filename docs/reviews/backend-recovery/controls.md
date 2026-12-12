# L5 · Escalation history and independent controls

For a committed coding-v1 routine, set `graph.escalation_history: true` to include full grade rows from the reviews that opened previous revisions of the exhausted unit. The default is false. Both settings retain short findings for the attempts. The current failure stays separate. The [graph query](../../../src/orchestrator/graph/projection_queries.py) resolves only the unit’s original review records. The [renderer](../../../src/orchestrator/graph_runtime/prompts.py) refuses an oversized required packet and records the included IDs.

The escalation node declares read access and one recovery plan output. [Dispatch](../../../src/orchestrator/graph_runtime/dispatch.py) assigns a disposable checkout and requests a read-only [Codex thread](../../../src/orchestrator/runners/agents/codex/agent.py). A retry gives the builder the directive. Escalation cannot send a graph patch or publish a checkout change.

## Disposable launch proof

Run the [qualification cases](../../../tests/integration/test_backend_recovery_controls.py) from the project root.

```sh
uv run pytest -q -n 0 tests/integration/test_backend_recovery_controls.py --tb=short -s
uv run pytest -q -n 0 tests/unit/test_codex_server_agent.py tests/unit/test_graph_task_unit_prompts.py --tb=short
```

Before the setting was supported, the committed history variant was absent from discovery and qualification returned 404. The tests installed three committed variants of [feature-delivery-fixed](../../../routines/feature-delivery-fixed/routine.yaml), each with a two-attempt budget. Each used an independent Git repository, SQLite database, HTTP client, server-issued grant and production signal consumer. Only the runners were scripted.

| Variant | Run | Committed routine |
|---|---|---|
| Ordinary | `47b610a0-b7d8-44d8-9de4-08b325af81e6` | `c6f5005da0cea814d6f68fe8c61f04d0556e5e2c` |
| Prior reviews | `df4a56c1-7cff-4cd9-98d3-e5b64689e1b4` | `56a292a4b66d8d581611a364fcc0d9cc3a384ced` |
| Prior reviews, renamed routine and reworded objective | `8360fe83-8713-4e2d-9a25-5c45b9e8ca08` | `596250b42d3536fd874f2d0235abdd3160a630f2` |

Grant and creation returned 201, start returned 202 and result returned 200. The first two drafts failed review. Only the two history-enabled inputs contained the first grade’s marker beyond character 300. Their grade rows matched the original accepted report. The planner saw the second draft and submitted the same retry plan in all three cases. The allowed action was `submit_records`, the sole claim was read access and the runner had no patch callback. A test file written by the in-process collaborator in the disposable checkout never reached the next writer or run tree. The checkout was removed.

The execution trace returned 200 with a packet hash matching the actual escalation input in each case. Its `bound_records.prior_reviews` identified the rendered review only in the two enabled cases. Replaying after the retry yielded the same prior reviews.

The recovery schema, accepted plan, reviewer requirements and authority matched. Revision three passed, the dependent task passed on its first attempt, and all three committed tree `2b3cbff02fd271529be95a9a602e6cf80da66145` with zero outstanding duties. A separate read-inventory variant routed one output to contradictory inventory and count contracts. Routine validation identified the incompatible receivers. Discovery excluded that invalid routine, so creation returned 404 with no draft or execution. Both integration tests passed in 58.45 seconds.

The [Codex handshake cases](../../../tests/unit/test_codex_server_agent.py) examine the actual JSON-RPC thread request with an injected transport under managed, unrestricted and local defaults. They establish the requested sandbox policy. The in-process case establishes isolation even when a collaborator writes inside its disposable checkout. These cases make no claim about live model behavior or operating-system enforcement.
