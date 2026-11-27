# Codex CLI graph execution

The original graph driver refused the Codex subprocess before launch. Calling the adapter directly then exposed the obsolete `--full-auto` argument. Both failures occurred before model inference. [Original finding 4](README.md#4-a-supported-runner-family-can-contain-a-refused-configuration)

| Required behavior | Verified outcome |
| --- | --- |
| Launch the selected Codex CLI | Factory and process tests cover the current default, saved `--full-auto` settings, explicit sandbox and model, and absolute executable paths. The installed `codex-cli 0.172.0` consumed the selected model in both requests of the planner test. [Adapter tests](../../../tests/unit/test_cli_agent.py) |
| Submit through per-execution tools | The installed CLI discovered only `submit_graph_patch` in its graph namespace, called it and received the patch acceptance receipt. The public node detail recorded the submitted check as passed. [Installed binary test](../../../tests/e2e/test_codex_cli_graph.py) |
| Keep tool access scoped | Simultaneous executions received different tool catalogs and bearers. Cross-execution and ordinary REST requests using an execution bearer were refused. Completion, cancellation and runner error retired the endpoint. An installed `codex mcp get` also resolved an existing stdio registration and the new execution’s HTTP registration independently. [Transport tests](../../../tests/integration/test_graph_mcp_second_runner_smoke.py) · [Cancellation and dispatch tests](../../../tests/unit/test_graph_dispatch_on_output.py) |
| Start concurrent runs in the same repository | Qualification exposed a failure while creating the shared worktree lock, before runner launch. On this Mac, 420 of 500 simultaneous first opens failed. With exclusive creation, both processes opened the same inode in all 500 trials. All 30 worktree allocation and ownership tests passed. [Lock creation](../../../src/orchestrator/git/coordination.py) · [Concurrent allocation tests](../../../tests/integration/test_concurrent_worktree_allocation.py) |
| Agree on graph compatibility | `codex exec` showed `supported` before launch and after completion. `codex mcp list` showed `unsupported` and the driver refused it before dispatch. Both consumers call `is_graph_capable_configuration`. Model validation follows the selected CLI executable, including an absolute path. [Driver and digest test](../../../tests/integration/test_graph_run_driver.py) · [Model selection tests](../../../tests/integration/test_api_runs_codex_agent_types.py) |
| Preserve existing graph execution | Claude SSE and Codex Streamable HTTP both handled typed submission, duplicate delivery, rejection of a conflicting replay and finalization. Codex also corrected an initially invalid answer. An independent installed-CLI worker and verifier run completed with a recorded grade A. [Managed decision tests](../../../tests/integration/test_graph_decision_runtime.py) |

## Installed binary evidence

On November 25, 2026, the authenticated REST API started disposable run `80215f4d-1f37-404d-be3a-487f69ca52c6`. The installed `/opt/homebrew/bin/codex` submitted patch `patch-43d58f2a545a452d82b2645f3b848212`. Orchestrator accepted it at graph position 20, finalized the planner at 25, recorded the new check as passed at 42 and reported the run completed at 46. A second run, `c05ce0a0-726e-4c9c-9ff1-84f0d9414caa`, independently reproduced the patch acceptance, passing check and digest status before and after execution.

The model responses were scripted on localhost. They directed the real CLI to use the graph namespace it discovered and captured the acknowledgement it sent back. Each run used a disposable Git repository and Orchestrator database. [Loopback model](../../../tests/integration/codex_cli_loopback.py)

The digest reports whether Orchestrator supports the configured invocation for graph execution. Binary installation, credentials and provider availability are checked when their respective paths run. Unselected and retired runners retain the digest status `unavailable`.

Run the installed-binary test with a local `codex` on `PATH`.

```sh
uv run pytest --run-e2e -n 0 -q tests/e2e/test_codex_cli_graph.py
```

The final installed-binary test passed from the saved `--full-auto` preset. The default backend suite passed 6,937 tests with five skips using two workers. Graph qualification passed all 527 cases, including eight serial projection tests. The UI lint and type checks passed, along with all 516 UI tests.
