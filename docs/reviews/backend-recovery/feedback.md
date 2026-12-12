# Revision feedback and start accounting

On December 11, 2026, two disposable HTTP launches exercised the driver, real Git, SQLite and scripted runners. Both returned 201 on creation and 202 on start. Both intentionally ended with an applied pause. The GET run response identified the missing delivery in `last_error`. The failed execution had a dispatch request, a matching non-retryable `invalid_execution_contract` record and no baseline or start acknowledgement. Replaying the graph found zero active leases.

| Run | Evidence from dispatch and readback |
|---|---|
| Report only · `2dca0fbc-c2d8-40a6-9b75-96c4bad3d695` | 108 events. The first builder, first verifier and repair builder started. The repair prompt carried the full 16,000-character requirement and the A17 reason. Its SHA-256 matched the acknowledged prompt summary, with zero omitted grades or findings. The second verifier could not fit the required revision packet. Its execution `exec-abed53eb7282460287c563b9c22f03fc` spent zero starts. |
| Typed decision · `a5a33039-d4ad-44e5-84ce-3fd9e3c48d94` | 269 events, six starts through the first core review. A 12,000-character reason plus its source information exceeded the 12,000-character findings budget. The repair builder's execution `exec-aef67ce047f1408dba2ed18e204f2d18` spent zero starts. |

The count compares all `runner_baseline_recorded` identities with both factory construction and actual execution. These observations measure local reservations and calls. They give no provider billing information. The 50 and 16,000 character requirement matrix for both protocols is a separate prompt and receipt check. [A17](audit/README.md) covers a complete successful typed repair.

The first report-only launch `5dc2b34a-5dec-4fd8-b241-34f66ea68b3b` could not activate because four copies of the requirement generated a 65,186-byte node event. With the node compacted, `3648c573-7cf1-438e-8c3c-53a4f4447d9c` then hit a 32,954-byte accepted record. The [compiler](../../../src/orchestrator/graph/compiler.py) now keeps large requirement text once per event in the typed record and uses a reference in the compatibility payload. The 32,768-byte event limit is unchanged. Ordinary small records retain their original shape. The 16,000-character case uses ASCII. Arbitrarily large or multibyte values can still exceed that limit.

## Reproduction

The integration pair passed, along with 69 focused unit checks. Scoped Ruff and Pyright passed.

```sh
uv run pytest -n 0 -q --run-slow -m graph_qualification -s --tb=short tests/integration/test_backend_recovery_feedback.py
uv run pytest -n 0 -q --tb=short tests/unit/test_graph_compiler.py tests/unit/test_graph_task_unit_prompts.py tests/unit/test_graph_decisions.py::test_typed_revision_receipt_matches_the_reason_offered_to_the_verifier tests/unit/test_verification_evidence_context.py::test_long_candidate_ids_remain_literal_selectors_in_packet_and_receipt
```
