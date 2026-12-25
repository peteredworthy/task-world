# C2–C6 · Evidence on the named coding preset

The runs recorded on this page came from end-to-end coding controls. Most of their cases are now unit tests on the same graph code, and one [joined run](../../../tests/integration/test_coding_program.py) still covers launch, repair, audit and commit. [`observe.py`](../../../scripts/backend_recovery/observe.py) lists the tests behind each of C2–C6.

In the recorded runs, the directory containing each version of the routine is a new Git repository. The fixture commits the YAML before discovery. Every launch obtains a coding-v1 reference over HTTP and requires 201 on both qualification and run creation, 202 on start, then reads the applied state. The production signal consumer, dispatcher, snapshot checkouts, check processes, review callbacks, and branch finalization run against disposable Git and SQLite state. Only the agents are scripted. These controls do not establish an autonomous model's ability to solve the feature.

```sh
uv run pytest --run-slow -n 4 --dist=load -rP -q --tb=short \
  tests/unit/test_program_delivery.py tests/unit/test_graph_decisions.py \
  tests/unit/test_decision_unit_delivery.py tests/unit/test_verification_evidence_context.py \
  tests/integration/test_coding_evidence.py tests/integration/test_coding_program.py \
  tests/integration/test_coding_fault_readback.py \
  tests/integration/test_graph_decision_unit_product_path.py \
  tests/integration/test_graph_revision_evidence_readback.py
```

## C2–C4 · Dependent repair and proof integrity

The [fixed preset](../../../routines/feature-delivery-fixed/routine.yaml) variant adds two distinct approved checks to the dependent unit and a separately named duty with the same text. The scripts grade in reverse order. The first draft fails one grade and the second command. The next draft earns all A grades but still fails that command. The third passes both checks and the independent review. The original [first-unit repair](../../../tests/integration/test_coding_program.py) remains a control.

Run `2b94a39c-031a-4068-96a8-17f49895752b` exposed a double invocation. The worker submission gate ran the same commands as downstream check nodes, so two failures never became candidate receipts. The first two dependent drafts were retried as builder checkpoints. The final audit could not trace the handoff. The [compiler](../../../src/orchestrator/graph/compiler.py) now emits the preset's required checks only as candidate evaluators. The independent checked-in project gates and older routine semantics are unchanged. Run `7c18ad89-f26f-48a0-8f03-6e182d082cd0` then completed but the second reviewer never received the previous failed command ID. The [prompt renderer](../../../src/orchestrator/graph_runtime/prompts.py) now includes check-only history for reviewers bound to mechanical results.

In the corrected run `590677b7-9c9f-49be-8faa-f66d1173dca7`, the auditor received all three dependent candidates. The two revision openings were at positions 216 and 300. Both the builder and reviewer received the first failed command ID `check-exec-51b427540526462f9d84063cfe3d8f74` and the failed grade, then only the second failed command ID `check-exec-b6ead213d9b3487f9c5befa6e2f4f0bd`. The third candidate's tree was `2b3cbff02fd271529be95a9a602e6cf80da66145`. The public result matched replay. Substitution of the first check for the second retained the second port name. Both [review binding](../../../src/orchestrator/graph/program.py) and [whole-product proof](../../../src/orchestrator/graph/delivery.py) identified `check_result_1` and refused the evidence. Each altered lease or revision base over identical bytes and a removed intermediate file state also failed replay.

The expected-B threshold and failed acceptance with an independently passing same-text rubric use the [typed decision controls](audit/README.md). The named preset uses requirement IDs with critical priority. The substituted port was tested by replaying the accepted events in memory. The separate [missing-judgment test](../../../tests/integration/test_graph_revision_evidence_readback.py) persists the fault and reads the exact blocked condition via the pending-actions API. These controls do not demonstrate a persisted block from the substituted port itself.

## C5–C6 · Exact candidate and changed invocation

The [growing preset](../../../routines/feature-delivery/routine.yaml) variants supply the full 6,332-byte specification to a narrowly scoped quota-file probe. They do not claim implementation of the entire specification. A separate checkout contains corrected bytes. The verifier matches the digest of the file it actually reads to the runtime's exact-candidate receipt, rejects the negative quota at byte offset 5,001 and requires that finding to reach the repair. Another launch, `093b0da3-3fd5-4645-8e5e-ecf656d57fcb`, refused an unrenderable mandatory section of 39,650 characters at a 36,000-character limit. Neither the runner nor any runtime-start acknowledgement appeared.

The operator pre-approves two bindings whose argument vectors differ only at the last argument. The routine selects a binding by name. The check prints its argument, which lets the test compare compiled operations, execution, the reviewer's current receipts, the auditor's input, public result and replay. A changed argument on an old receipt fails even when the command text is unchanged. The separate authored duty control duplicates the text of one obligation under another ID. It must add exactly one grade to each review of the amendment.

| Run | Selected binding | Final stdout | Amendment grades | Final check receipt |
|---|---|---|---:|---|
| `20bf7ab7-5f78-4221-9ff2-ec4e76ba3b23` | old-check | first | 3 | `check-exec-b801441141f24e2490c88eb1ec1705da` |
| `09afc6dd-eb90-4d9b-b787-12dd944aefe2` | new-check | second | 3 | `check-exec-20b67b26bd994b3092b082ab5e431d43` |
| `cb8bcf0a-18bc-490d-9234-d4bbe238e8e2` | new-check | second | 4 | `check-exec-1813444fccb44a259402db13f950cf5b` |

The four integration cases passed in 72.32 seconds. The final rerun also reproduced the dependent repair in `6a610543-ab2d-4a1e-913c-1602c7a83e83` and the refusal in `5f8ca231-c5bc-42a3-a60d-c95f60286e9d`. The small target repositories emitted an expected packaging warning during worktree setup because they contain no Python project manifest. All selected check commands ran using the explicitly approved executable.

## Additional acceptance checks

The final C3 control adds `style` to `expected` in the routine declaration. Its frozen minimum is B. The initial review returns B on style, A on the independently named same-text duty and F on the dependent duty, in reverse order. Run `f8bec3e0-5841-44b2-8652-4bcc08a48265` completed after the all-A check-only revision and a final review that included a passing B. Neither recipient was asked to repair the B. The same frozen thresholds now govern outcome, callback acceptance and revision findings. The typed decision controls still cover distinct acceptance and rubric fields.

The [C4 cold readback](coding-fault-readback.md) extends the earlier in-memory substitution. The named program paused before another reviewer start, exposed the exact broken port after restart and refused a result.
