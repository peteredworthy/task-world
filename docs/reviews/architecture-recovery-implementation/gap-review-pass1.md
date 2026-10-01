# Ordinary gap review pass 1 (ongoing)

Full implementation specification remains authoritative. Criteria v4 acknowledged at SHA256 7ea89c1a7f9625f3fc43436012f4b0c14c323bc18ae07c08ee5e60c56ae6fa87; v5 acknowledged at SHA256 21c29bdfd492b69bce9ddbdd649dc1116fc6a95d68ee6eb179360d44fac119b9. This ordinary review does not substitute the mandated fresh final Astra Medium review and makes no full completion claim.

## G10 concrete direct-writer defect and correction

Exact runnable probe: gap-r01-probe.py (copied from /private/tmp). Command: PYTHONPATH=. UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync python /private/tmp/gap-r01-probe.py, from implementation worktree. Real disposable Git/SQLite, compiled duplicate step-local tasks, production GraphController schedule_tick max_grants1.

Initial observed result 2026-09-30T18:48:22Z: S02 node planned, node leases=[], supplied execution fabricated-not-an-execution; request_graph_clarification accepted and committed. Canonical position19→20; read_graph_clarifications returned request_id fabricated-request, node worker-s-02-t-01, task T-01, step S-02, execution fabricated-not-an-execution, attempt1, pending answer. Initial terminal tool result retained in conversation; no before-source digest was taken, so no falsely exact initial source binding is claimed. Builder independently reproduced red-r01-no-lease.log.

After builder guard, independent same script returns accepted=false, ClarificationConflictError: execution ownership does not match active lease. Final output gap-r01-green.json; measured source SHA256 clarifications.py b09c13d5557881a78cf797098fee30f7dbe4b561c2f4b2a36f828e71d60d85e9 and projections.py 5f36f168eb9fd0ec18ed800c2d80365233586f1ed4a1310a15470a3be1774b73. Independent repeated green also measures canonical position19→19 and scoped pending count0: no clarification event persisted. Expired-lease and legitimate leased retry/verifier paths remain required for full G10 acceptance.

Reachability limit: normal dispatcher already wraps writer in run_agent_mutation_with_admission. This proves a production writer admission defect, not normal-adapter unauthorized execution. Historical strict replay's optional lease condition must be preserved separately from new producer admission. Existing compound browser fixture previously seeded S02 without lease and proves readback/UI only, not both authorized execution requests.

## R02 pagination/position interaction (required proof / source-supported risk)

Current useTask gets run and only one topology page, then calls unanchored node details. Topology API default limit100 supports next_cursor and expected_position; useTask ignores next_cursor and event_count. Its partial flag labels truncation but cannot retrieve later task nodes. Independent disposable80-task real API probe returns200, first nodes69/truncated=true/next_cursor69; next page nodes13. This establishes actual page boundary, not yet a full browser failure. Current owner-field response gap is already known and being repaired; do not count it as new. After owner repair, test a task whose execution is in a later topology page and concurrent topology/node update, then either paginate coherently or use supported owner-filtered/node-ID lookup. Must not show absent first-page data as absent canonical execution.

## Existing open work, not newly demonstrated defects

R03 historical deletion policy remains owner-blocked; full62GB corpus result and newer byte-bounded stream re-run remain required. Resource proof must capture max RSS/temp SQLite space, unknown/malformed/no-event preservation, exact position/aggregate dedup and audit. Do not infer byte bounds from64 rows.

R04 budget restart operator-readback gap already G09. Remaining retries/revision/environment/invalid-test/exhaustion representative actual API/UI proof is still required; no new defect asserted here.

R05 current resume service stages all skips and resume together through commit_with_event_outbox, but actual request duplicates, cancel race, restart re-delivery and resumed runner skipped notice need joined proof. Existing API test only asserts decisions include skipped; it does not prove actual runner saw notice. No closure claimed.

R07 typed adapter removes executor/private wrapper as intended. Full lock/crash/interruption/cleanup acceptance still requires independently bound combined suite; four core cases alone insufficient.

R10 installed Codex initialization and OpenHands SDK transport are useful bounded component proof, not complete supported execution/quiescence proof. Docker graph incapable rejection is a real unsupported topology disposition; do not claim container URL reachability from capability flag. Whole selectable-runner completion matrix must remain explicit, with unavailable environments unproven.
