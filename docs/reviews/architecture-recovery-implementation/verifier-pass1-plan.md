# Independent verifier pass 1 plan

Acknowledged criteria v1 SHA-256 d8829dd198d1eec9d958023dfa7287781c5123e53f3268438317638757ac4d97. Full implementation prompt, all 21 findings, current AGENTS/architecture/methodology, and owner decisions remain authoritative. No criteria or shared ledger edits. Final implementation validation waits for builder-ready; current reproductions are bound to file digests and are not final-source proof.

Every row needs an independent command/procedure, expected/observed result, source digest, evidence and limitation. Regression cases supplement downstream proof. Read-only source inspection alone does not close behavior.

| Row | Independent mechanical procedure and expected observations |
| --- | --- |
| R01 | Compile S-01/T-01 plus S-02/T-01 in real SQLite; stage both requests, answer through actual ASGI route with exact UI body, inspect events/pending/history and runner prompt carry-forward to retry/verifier; ambiguous bare history is explicit; replay retains independent answers. Open each UI badge/navigation. |
| R02 | Capture retained UI request serializers and send exact URLs/bodies to real app with injected real stores; open detail, inspector, prompt and files via browser/disposable server; loading/unavailable/error visible. Removed routes never requested. |
| R03 | Copy active plus archive journals into disposable directory (never live DB); bootstrap fresh real SQLite with final policy; probe retained/deleted/retired list/detail/start/resume; repeated bootstrap and populated startup stable. Historical deletion policy pending owner; absence of tombstone must not be guessed. |
| R04 | Seed production events for active/revision/environment/invalid-test/retry-exhausted states; compare real API response to rendered UI attempts/blockers/actions. Display must support operator action. |
| R05 | Real resume preflight/UI cancellation then confirmation; unanswered clarification needs explicit confirm, accepted skip produces durable notice in scripted runner prompt, unchanged block warning; startup shutdown auto-resume retains signal identity. |
| R06 | Real backend unavailable and available responses with rendered UI recover; stopping continues activity requests until terminal and displays last event. |
| R07 | Drive real coordinator acceptance/rejection/duplicate/lost-ack/cancellation/crash recovery using disposable worktree and SQLite; inspect lock release/draining, artifact receipts/events, typed collaborators ownership. |
| R08 | Fresh-process import sys.modules plus AST cycle comparison; normal API/CLI startup avoids qualification/scenario eager imports; explicit public qualification still runs. |
| R09 | Real create-run route qualification references for each typed cause; valid once/duplicate consumed/invalid/skeleton mismatch; status independent of wording and receipt persists. |
| R10 | Nondefault-port scoped real MCP endpoint; request exact configured URL from local CLI/Codex/OpenHands contexts; unauthorized tool rejection; real adapter payload→durable receipt→replay including wrong identity and duplicate ack. Real subprocess completion/quiescence with detached descendant coverage. Docker daemon absent so Docker context remains unproven until available. SDK presence alone proves nothing. |
| R11 | Real authority command on completed/failed/cancelled, plus permitted nonmutating callback; compare event count/types and replay. Completed guard is safeguard unless reachable violation reproduced. |
| R12 | Repository/exports/registration inventory plus fresh real detector/API discovery and prompt rendering; supported external contract uncertainty explicit. |
| R13 | Exact API bodies and stored config at 0/1/16/17; durable budget count restart, rejected start does not increment or construct runner. |
| A01 | Map indirect projection query reads; replay and immutable-state focused commands for any narrowing; whole value retention needs concrete contract explanation. |
| A02 | Enumerate equal literal terminal sets by semantic purpose; production scheduler/callback/prompt/cleanup probes cover consumer meanings; consolidate only equivalent sets. |
| A03 | Construct valid/invalid attempt states at command/event/checkpoint/replay; production acceptance rejects impossible states; compare durable finalization identity across restart. |
| A04 | Disposable historical graph_operator_reopen records plus modern accepted reopen; real lifecycle readback and replay prove retention policy. |

Run required gates against final combined tree; root's baseline logs are supporting context. Preserve all unsupported context limitations. No paid calls, mocks, live data writes, or production/test source changes by verifier.

Criteria update acknowledged: v2 SHA-256 8935e9902a773e9f69b3da91c086d9a9177dcc53482da909f9971b32ed913a08. Revalidate A03/G02 finalized generation -1 and missing phase evidence; include valid six-phase and legacy checkpoint round-trips, admission and every-split replay. R01 explicitly contradictory node/step identity probe is a new full-identity admission gap, separate from historical omitted step derivation.

Criteria v3 acknowledged: SHA-256 a600d9ff725ec8e657105b4fa883ff7f605b9fa6d9758dbd5e2c0bd0e0f9f05a. Revalidate R01/G03 rejecting explicitly contradictory canonical node/task/step/execution identity; preserve historical omitted identity compatibility and distinguish direct writer proof from runner reachability.
