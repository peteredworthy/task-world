# Execution evidence for R7 and the delivery portion of L3 and L4

Use the authenticated `GET /api/runs/{run_id}/graph/executions/{execution_id}/trace?unit_id={unit_id}&revision={revision}`. The unit and revision filters are optional. Supplying either with a different identity returns 404. Execution IDs come from the run history or the lease in a graph start event.

The response joins the actual runner packet and transport observations with the graph start, bound inputs, revision opening, accepted callback output IDs, file inventory, checks, verification reports, typed judgments and next recorded unit action. `input_ports` describes selection. `bound_records` and `revision_feedback` describe rendering, including missing, omitted, referenced and truncated data. `delivery` separately records `sent`, `acknowledged` or `unavailable`. Citations distinguish graph evaluation from evidence named by an authored finding. An acknowledged turn establishes adapter receipt only. The callback receipt records the observed request and constructed response before the response is sent.

The private project artifact store holds the actual UTF-8 packet, Codex turn text, completed command and output, and canonical JSON callback request and response. Their reference hashes do not authorize public downloads. The workflow journal retains references, independently of the step projection. The reader restricts returned command and callback observations to the latest 12 of each, resolves up to 32 record IDs and reports read omissions. It never loads raw prompt bytes or replays a graph prefix. Earlier executions without a packet receipt have no trace. Other runner types currently have a packet and no Codex transport proof.

## Reproduction and observations

Run from the project environment with the installed local Codex CLI. The E2E tests use a loopback model and disposable repositories.

```sh
uv run pytest --run-e2e -n 0 --timeout=300 -q tests/e2e/test_codex_server_task_units.py::test_a1_a_failed_verdict_is_fixed_in_place_and_the_next_step_waits --tb=short tests/e2e/test_codex_server_task_units.py::test_a17_typed_repair_reaches_both_codex_turns
uv run pytest --run-e2e -n 0 --timeout=300 -q tests/e2e/test_codex_server_task_units.py::test_a1_a_failed_verdict_is_fixed_in_place_and_the_next_step_waits --tb=short --show-capture=no
uv run pytest -q --run-slow -n 2 --tb=short tests/integration/test_artifact_api.py tests/integration/test_graph_history_api.py tests/integration/test_codex_dynamic_tool_receipts.py tests/unit/test_codex_server_agent.py tests/integration/test_graph_runner_identity_durability.py
```

- [A1 and A17](../../../tests/e2e/test_codex_server_task_units.py) passed together in 80.11 seconds. A17 found the typed acceptance rule, F reason and authored citations for both the revised worker and the next verifier through the API. The two identified turn IDs and callback hashes matched independent transport observations. The scripted planner returned unavailable delivery.
- A1 first returned 404 after the initial restart. The stronger rerun passed in 28.81 seconds. After the authenticated run completed six Codex conversations, a newly spawned interpreter served the disposable history without a model. The test truncated only the disposable summary view, verified `graph_step_summary_available=false` and empty steps, and obtained identical 200 results on consecutive trace requests from IDs selected across over 100 graph events. The response linked the prior reason, rule, bindings, canonical citations, changed `greeting.txt`, command exit 0 and `unit_closed`. The test separately read the private content, compared the turn byte-for-byte against the loopback model input and checked the submit request and successful response. Wrong revision, wrong unit and public packet lookup each returned 404.
- [The no-acknowledgement test](../../../tests/integration/test_artifact_api.py) exposed a validation failure at 56 input bindings. The repaired API preserves a bounded list of 50 IDs and records omissions. The protected references survived collection for another run. The sent turn remained unacknowledged. The focused suite passed all 85 cases in 25.25 seconds. Scoped Ruff and Pyright were clean.

### Redacted sample from the A1 cold restart

Run `e14a5750-dfbb-4d5c-9037-a38425f75c0d`, unit `78ce62dc-1de3-5a19-a3cf-87a323ef891d`, revision 2, execution `exec-268ccadb24794a658aa5af824c3c051d`, turn `01a267cf-4219-7c81-8e24-580dba617176`.

| Observed value | SHA-256 |
| --- | --- |
| Pre-adapter packet | `595c478450acb4a88fac6b096fe583622ed0f9644a27c857f3691dd4bf38059e` |
| Sent turn text | `694e18a373fde1caf40e233f29f1e2d2b6f5c24b648f5e45715f58da41781b82` |
| Command output | `0520f85b16f1baa6ca41878981bf1848bcce551fc2c7f1e6d2297fc6ed0389ea` |
| Submit request | `1675bba2d7c8effc0ca24a8788a5e3ec20b9985bdf3f80c1ca695e94a38e96e6` |
| Submit response | `d1176ca4af33330e96cfff22701c7fa3e12e268839444c811fb17c0a95304bc0` |

These identifiers belong to the disposable test only. The [recorder](../../../src/orchestrator/graph_runtime/runner_evidence.py) digest was `cde2dc2d949efa669603c929f013f5a3f7a1d24d5265bf1374e6f7685ff49318` and the [reader](../../../src/orchestrator/graph_runtime/execution_trace.py) digest was `e063e9b35093d03cbdbd77ab2cf97c8f8108c2256d356210fbed0a2915463dd6`. These tests establish deterministic transport and readback behavior. Launch policy, receiver rejection, budget refusal, production model reliability and whole-release status require separate evidence.
