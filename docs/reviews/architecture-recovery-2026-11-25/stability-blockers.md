# Cleanup history, evaluation results and actionable input

All three requirements were verified on November 25, 2026. The earlier installed-Codex check covers blocker 4. [Original findings](README.md#findings) · [Codex CLI proof](codex-cli-graph.md)

Before implementation, eight existing tests covering intervention history, evaluation protocol, fleet actions and the digest passed. The original paired observations capture the gaps those checks left open. [Baseline observations](observations.json)

| Requirement and status | What changed | Independently observed |
| --- | --- | --- |
| 1. Identify who requested cleanup retries · Verified | The history reducer counts a retry when the event identifies a human actor. Startup still records the original delivery error and cause. Schema-28 checkpoints rebuild the count from canonical events. | Automatic redelivery completed. Run history contained the system retry, the manual count stayed at 0, and the case passed. Adding a human retry to an identical copy produced two history entries, a manual count of 1 and a failed verdict. |
| 2. Record and display one verdict · Verified | Recording owns the protected evaluation and writes a receipt. Reads return its saved verdict. The case reader, batch reader and predecessor admission validate the same receipt. | Before recording, GET returned 409. Two concurrent POSTs returned identical receipts. Case GET and batch GET matched that receipt after restart and expiry. When graph or runner evidence changed, another write returned 422 and GET still returned the saved verdict. |
| 3. Share actionable approvals and clarifications · Verified | Needs Input, run detail, pending actions and the digest use the same action reader. Run History displays individual identities, a total, and pages of up to 100. | On one run the four API views agreed on two actions. Deferring the approval kept both. Answering the question left one. Approving the gate left zero. Chromium displayed the approval, the clarification request ID, and separate messages for a confirmed empty list and unavailable evidence. |

## Verification details

The five-case evaluation used the production graph driver, protected checks, disposable Git worktrees and database, with scripted runner responses and zero model calls. All five cases passed. The retry comparison reused the same accepted tree from run `b820d7a6-4183-4c0b-a5f3-4dbf48aabf2c` in two separate copies. The automatic case recorded at graph position 320 and the human case at 321. Startup recovery and redelivery used the production dispatcher. The human case supplied a canonical human-authored retry event to the production event store. [Repeatable automatic-cleanup probe](probe_evaluation.py) · [Actor and replay coverage](../../../tests/unit/test_verification_lifecycle_history.py) · [Startup and redelivery coverage](../../../tests/integration/test_graph_managed_snapshot_cleanup.py)

Additional REST checks used the completed fixture to introduce an unsettled runner observation. Recording failed the case and stopped the batch. A later observation prevented an overwrite. A coherent receipt from an older oracle remained readable. Both case and batch readers rejected receipts with inconsistent case or tree identities. Historical receipts retain their serialized shape. A write can reuse an older receipt when the stored evidence proves it is unchanged. [Ownership and historical readback](../../../tests/integration/evaluation_missing_ownership_proof.py) · [Receipt integrity](../../../tests/integration/test_evaluation_receipt_integrity.py)

Replaying older run history corrects its manual retry count. A verdict saved under the earlier rules continues to show the decision actually recorded at that time.

In a separate copy with a mismatched case inside a predecessor receipt, case and batch reads initially returned 422 while recording the successor still returned 200. After the correction, all three operations returned 422 and no successor receipt was written. Restoring the original predecessor let the successor record successfully with 200. [Predecessor acceptance case](../../../tests/integration/test_evaluation_receipt_integrity.py#L182)

The browser check opened Needs Input and `/runs/{id}/history` against a disposable running API. The digest displayed approval `publication-approval` and clarification `audience-question`. A future gate contributed zero. For incomplete decision evidence the pending-actions endpoint returned 503, the digest returned a null count, and the browser said that pending action information was unavailable. Targeted API checks also verified that a paused question remained answerable after lease release, while cancelled or superseded questions disappeared and rejected answers. A pagination check exercised 101 supplied actions through the digest endpoint. [Approval and fleet coverage](../../../tests/integration/test_graph_decisions_api.py) · [Clarification lifecycle](../../../tests/integration/test_graph_api.py) · [Digest pagination](../../../tests/integration/test_run_evidence_digest_api.py) · [Browser component](../../../ui/src/components/dashboard/RunEvidenceDigest.tsx)

To reproduce the automatic-cleanup and receipt comparison in a fresh disposable workspace, run `uv run python docs/reviews/architecture-recovery-2026-11-25/probe_evaluation.py`.

## Final checks

After the last receipt correction, `make test` passed 6,945 default backend tests with five skips, all 543 graph qualification cases (eight serial and 535 parallel), and all 518 UI tests. UI lint and type checking, Ruff, Pyright, and the projection, lifecycle, transition, import and signal boundary checks passed.
