# Submission builder pass 2

Ordinary fresh Builder using the full implementation prompt and criteria-v7, SHA-256 `a12ebf5299bbdd6140fc53823c43e308d00ea370775502b87cb0fe7e921108b1`. All original findings and ledger scope remain authoritative. This is not final Astra review.

## G13 R10 result

Exact red command: `PYTHONPATH=. uv run python docs/reviews/architecture-recovery-implementation/verifier-transport-pass2-evidence/identity.py`. Executed before changes, exit1 with `adapter rejection receipts must independently reproduce their rejected status`. Public replay validated authorization/source/context but could not reproduce compiler rejection for a valid answer rejected at execution admission. Original independently retained red receipt remains in verifier evidence.

The same exact command after repair exits0. `submission-builder-pass2-evidence/identity-green.log` and `identity-green.json` retain actual production leased GraphDispatchExecutor → CodexServerAgent → injected ScriptedJsonRpcTransport dynamic-tool ingress, durable rejected receipt, fresh-controller equality and public isolated replay. Wrong-execution case emits no staged/finalized/accepted graph effect; replay returns original_status rejected, rejection_phase execution_admission. Green receipt: `sha256:fb543e344cd57d4eefc70d278d5c11dd07013121590421b0350fbb0b0aa50aad`. Canonically expired lease separately rejects adapter submission and fresh readback remains equal; no authorized receipt is claimed for that case. No model call, live database, journal mutation, auth access or server was used.

Owning repair: a typed SubmissionExecutionIdentityError and shared pure validate_submission_execution_identity predicate replace the untyped mismatch ValueError at decision ingress. Rejection capture records explicit execution_admission with full trusted SubmissionInvocation. Public replay verifies its authored request, answer-attempt and cryptographic delivery identity against the sealed receipt and durable owner, then independently evaluates the same admission predicate against bound execution identity. Phase labels or response wording alone cannot establish rejection; a matching-identity receipt is rejected even when labeled execution_admission. Compiler acceptance remains independently evaluated for existing accepted/candidate-check cases. Dispatch ownership and admission event writers are unchanged.

## Regression and compatibility

`uv run pytest -n 0 tests/integration/test_decision_answer_replay.py -q`:9 passed in7.32s. Includes accepted/compiler rejection, source/checksum/authorization ownership and2 new execution admission cases with otherwise valid answers, arbitrary display wording, and falsely claimed rejection with matching identity.

`uv run pyright src/orchestrator/graph_runtime/rejection_evidence.py src/orchestrator/graph_runtime/decision_submission.py src/orchestrator/graph_runtime/errors.py tests/integration/test_decision_answer_replay.py`:0 errors/warnings. Matching `uv run ruff check` passes; changed files formatted.

Existing version1 receipts lacking invocation keep their original seal computation: the optional absent extension is omitted from integrity hashing. Existing supported answer-validation and candidate-check semantics are retained. Historical mislabeled admission receipts lacking transport invocation facts cannot be upgraded into reproducible rejection by trusting message text; the original G13 receipt remains honest unsupported evidence, subject also to exact source identity. New receipts explicitly retain the missing facts. Source hashes are in `submission-builder-pass2-evidence/source.json`. Root owns global required gates; broader accepted/candidate-check/old rejection combined source regressions and independent G13 rerun are pending before closure.

## R07/R10 coverage limits

R07 typed collaboration ownership is unchanged by this repair; independent pass2 exercised real admission/staging, duplicate/corrupt receipt, cancellation drainage, crash/recovery and replay. Its98-case and195-case source-bound component runs are detailed in verifier-transport-pass2.md and remain component evidence pending frozen global gates.

CLI and Codex proof includes actual adapter ingress, nondefault scoped TCP MCP and real owned root lifecycle. OpenHands local installed SDK transport independently reached exact scoped URL, and actual adapter cancellation joined injected real-thread ControlledConversation before registry release. These establish deterministic injected transport/cancellation guarantees, not an installed model conversation or complete adapter-payload-to-durable acceptance. Docker graph execution is explicitly unsupported; supported container/conversation lifecycle remains unproven. `docker image inspect orchestrator/agent-server:patched --format '{{.Id}}'` exits1, No such image. No paid execution, image installation or unsupported graph compatibility change was attempted. Broader arbitrary detached descendants remain outside the documented owned root/registered task contract.

Independent ordinary verification and final combined source gates remain required. This report does not close R10 or the full task by itself.
