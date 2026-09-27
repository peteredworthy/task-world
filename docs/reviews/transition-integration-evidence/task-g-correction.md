# Task G correction builder evidence

Status: implemented-unproven pending fresh verifier review. This evidence applies
only to Task G; it does not claim Tasks R/F or the full completion review.

## Exact identity and physical continuation

- Clarification PAUSE lifecycle edges now record their accepted lifecycle
  obligation identity. Clarification RESUME edges record both the request ID and
  pause-obligation ID. All fields are optional for historical event replay.
- `read_graph_continuation_facts` joins the latest paused edge to the exact
  accepted obligation and applied receipt, then joins an automatic resume only
  when both stable identities match. Repeated equal reason strings grant no
  authority.
- Active/resuming state alone no longer authorizes rearm. Automatic duplicate
  delivery requires pause acceptance/edge/receipt plus resume
  acceptance/edge/receipt for the same request and pause obligation. Existing
  physical ownership returns `noop`; missing ownership returns
  `rearm_physical`; incomplete or changed identity rejects.
- The consumer supplies its actual graph-driver ownership observation before
  preparation, after preparation, and at accepted application. Pending stop,
  operator-only failed reopen, runner selection, quiescence, and accepted-tree
  finalization paths remain owned by their existing boundaries.

## Required scripted refactor

`task_g_identity_refactor.py` is the durable, idempotent scoped script used for
the mechanical model/signature/payload/call-site refactor. Invocation:

```text
UV_CACHE_DIR=/tmp/transition-g-uv-cache uv run --no-sync python docs/reviews/transition-integration-evidence/task_g_identity_refactor.py
```

It changed or verified exactly:

- `src/orchestrator/graph/command_models.py`
- `src/orchestrator/graph/models.py`
- `src/orchestrator/graph/commands/lifecycle.py`
- `src/orchestrator/workflow/graph_driver.py`
- `src/orchestrator/workflow/signals/consumer.py`
- `src/orchestrator/workflow/service.py`

The semantic policy, evidence query, tests, and this evidence record were
edited separately. Matches and the resulting diff were inspected after the
script ran.

## Mechanical evidence

- Pre-correction focused run: 281 passed, 1 failed. The duplicate-active test
  demonstrated the unsafe state-only rearm assumption.
- Exact identity tests plus real SQLite/controller lifecycle evidence: 290
  passed, 0 skipped. The repeated-same-reason case creates two clarification
  pauses and proves the older request cannot bind to the newer pause.
- `make test-graph-qualification`: collection audit passed; 8 projection timing
  tests passed, then 49 remaining graph-qualification tests passed, 0 skipped.
  The new tests are marked and selected by the repository command.
- Durable product probe (`PYTHONPATH=.`): `before paused manual_pause`,
  `queued False`, `after paused manual_pause`.
- Focused graph lifecycle/start/readback, clarification, arming, command and
  signal-consumer suites: 354 passed, 0 skipped.
- Pyright: 0 errors, 0 warnings. Ruff `--no-cache`: passed. Signal routing,
  graph projection boundary, and transition ownership checks: passed. `git diff
  --check`: passed.

Fresh independent verification must still rerun the correction contract,
including consumer-level physical ownership/restart observations, before Task G
is marked validated.

## Correction-2 builder pass

This pass closes two gaps found by independent validation without expanding
Task G into legacy Task M:

- `retry_finalization` is now a distinct consumer result. An identified
  operator retry invokes only `GraphRunFinalizer.ensure_receipt`, returns
  without arming a graph driver, and does not emit another lifecycle edge.
  Automatic clarification delivery in completed state remains an explicit
  rejection and cannot fall through to this path.
- `read_graph_continuation_facts.finalization_receipt` now requires the latest
  `graph_run_finalization` receipt to contain a nonempty `accepted_tree_sha`,
  matching the established finalization owner and lifecycle view. A historical
  receipt without accepted-tree evidence no longer suppresses an authorized
  retry.
- A stale clarification resume rejected before or after preparation is
  acknowledged as a resolved no-op. It no longer becomes a blocked lifecycle
  obligation that masks the newer canonical operator pause or stop.

### Product-path evidence

The executable graph integration tests use disposable SQLite, the real
`SignalConsumer`, `GraphController`, lifecycle obligations/receipts and public
lifecycle view. The clarification happy path additionally uses the real
`GraphRunDriver` with scripted agents.

- Operator pause committed before preparation and during preparation: the two
  tests in `test_clarification_continuation_acceptance.py` passed individually;
  both retain `paused/manual_pause`, emit no clarification-owned RESUME edge,
  and retain applied obligation receipts.
- Clarification answer through driver/consumer, failed automatic reopen,
  pending-stop retryability, and restart/pending-pause ownership controls: four
  selected product tests passed individually with `--run-slow`.
- Historical receipt without tree, valid accepted-tree control, and operator
  finalization retry: five selected product tests passed. Retry produced a new
  accepted-tree receipt, one terminal edge total, and no physical driver owner.
- The combined Task G focused suite passed: `347 passed, 0 skipped` across
  graph commands, signal consumer, lifecycle acceptance, clarification races,
  lifecycle product readback, and graph activity stream.

### Supporting regression and gates

- Pure policy continuation/finalization selection: `18 passed`; these are
  explicitly supporting policy tests, not product-path proof.
- `make test-graph-qualification`: collection audit passed, projection timing
  `8 passed`, remaining selected qualification tests `54 passed`, 0 skipped.
- Durable manual-pause probe: `before paused manual_pause`, `queued False`,
  `after paused manual_pause`.
- The scoped identity script reran idempotently and verified exactly its six
  recorded paths. Focused Ruff `--no-cache`, focused Pyright, signal routing,
  graph projection boundaries, transition ownership, and `git diff --check`
  passed.

Task G remains `implemented-unproven` until the fresh verifier reruns this
identical correction-2 contract. Counts above describe only commands executed
in this builder pass.

## Correction-3 proof ledger

This pass narrows the evidence claims to named, executable graph product tests.
The identical numbered contract below is the builder/verifier checklist; a row
is not considered proven merely because the pure continuation policy has a unit
test.

| Criterion | Executed graph product test and observable assertions | Status |
|---|---|---|
| 1. Exact clarification continuation, restart rearm, and owned redelivery no-op | `test_exact_clarification_redelivery_rearms_missing_owner_then_owned_delivery_noops` uses the real consumer/controller/held `GraphRunDriver`, asserts exact pause/resume edge and receipt identity, one missing-owner rearm, owned redelivery no-op, unchanged lifecycle-edge count, public active state, and preserved CLI runner/config. | Implemented; verifier rerun required |
| 2. Fast answer behind the exact unconsumed PAUSE | `test_fast_answer_behind_unconsumed_clarification_pause_resumes_exact_pause` queues PAUSE then the identified answer before consumption, runs both through the real consumer and `GraphRunDriver`, and asserts the exact PAUSE obligation plus pause/resume receipts, active lifecycle view, and one physical owner. | Implemented; verifier rerun required |
| 3. Pending STOP defeats clarification continuation | `test_pending_stop_wins_over_exact_clarification_continuation` accepts an identified CANCEL while the exact clarification resume is queued, delivers through the real consumer with a real `GraphRunDriver`, and asserts cancelled state, applied STOP receipt, no resume edge, and no physical owner/dispatch. | Implemented; verifier rerun required |
| 4. Failed automatic delivery versus explicit operator resume | `test_failed_graph_rejects_automatic_clarification_but_operator_resume_rearms_driver` uses disposable SQLite, the real consumer and graph controller state. It asserts no automatic resume edge or owner, failed public state, then one operator-owned dispatch with the preserved `cli_subprocess` runner and exact config. | Implemented; verifier rerun required |
| 5. Completed automatic delivery versus finalization retry | `test_completed_graph_rejects_automatic_clarification_without_reopen_or_rearm` completes through the real scripted `GraphRunDriver`, delivers the automatic signal through the real consumer, and asserts unchanged terminal lifecycle-edge count, no continuation edge, no owner, and no dispatch. `test_operator_resume_retries_only_missing_accepted_tree_finalization_receipt` separately proves the operator finalization retry and is not conflated with automatic delivery. | Implemented; verifier rerun required |
| 6. Qualification selection | Both correction-3 product tests carry `graph_qualification`; the focused command below selected both with zero skips. | Implemented; broader qualification rerun pending root |

Focused correction-3 command:

```text
uv run pytest --run-slow -n 0 -q -p no:cacheprovider tests/integration/test_graph_lifecycle_product_readback.py -k 'failed_graph_rejects_automatic or completed_graph_rejects_automatic'
```

Observed correction-3 focused runs: criteria 1-3 `5 passed` (three new product
tests plus the two existing pause-race controls), and criteria 4-5 `2 passed`,
all with zero skips. No production source changed in this proof-only pass. Task
G remains implemented-unproven until an independent verifier reruns the exact
contract.

## Correction-4 product-proof closure

This pass replaces the remaining assertion stand-ins with durable product-path
evidence. Criterion 1 now enqueues PAUSE and both identified RESUMEs through the
durable queue and delivers them through `_process_run`; it asserts exact
acceptance payloads, applied receipts, edge identity/count, physical ownership,
owned redelivery no-op, and preserved runner/config. Criterion 2 asserts exact
PAUSE/RESUME acceptance ordering, payloads, receipts, lifecycle counts, active
state, and owner. Criterion 3 asserts the clarification RESUME and STOP receipt
identities, one cancelled edge, no RESUME edge, cancelled state, no owner, and
preserved runner/config. Criterion 4 asserts one automatic and one operator
acceptance/receipt, one failed edge and one reopen edge, ownership only for the
operator delivery, and preserved runner/config. Criterion 5 removes the
callback recorder and wires the consumer directly to the actual completed
`GraphRunDriver`; it asserts the automatic obligation/receipt, unchanged edge
count, completed state, no reopen/rearm/owner, while keeping operator
finalization retry separate.

The held-start restart regression now wires the real driver's required worker
and verifier agents; its unchanged completion assertion passes instead of
leaving the graph active after an `agent_dispatch` lookup failure.

Observed correction-4 evidence:

- Individual held-start regression: `1 passed`.
- Clarification continuation product file: `5 passed`.
- Failed/completed terminal pair: `2 passed`.
- Full Task G focused suite: `352 passed`, zero failures/skips.
- `make test-graph-qualification`: projection timing `8 passed`; remaining
  qualification set `59 passed`, zero skips (one sandbox cache warning only).
- Focused Ruff `--no-cache`, focused Pyright, signal-routing, projection
  boundary, transition-ownership, and `git diff --check`: passed.
- The durable identity script reran successfully and reported the same six
  scoped paths, demonstrating idempotence.

The criterion mapping is now one-to-one with executable assertions. Task G
remains `implemented-unproven` until the fresh verifier reruns this identical
contract.

## Correction-5 literal product proof

This pass used the same five criteria for Builder and Verifier. The assertions
now establish only the following claims:

1. `test_exact_clarification_redelivery_rearms_missing_owner_then_owned_delivery_noops`
   first applies the identified clarification RESUME through the durable queue
   and public consumer, waits for that physical runner task to finish, and
   asserts ownership is absent. A new consumer then receives the same identity,
   restores one held real-driver arm, and receives one more delivery while that
   owner exists. The test asserts one PAUSE edge, one identified RESUME edge,
   exact acceptance payloads for all three RESUME obligations, exact applied
   receipts, receipt positions tied to continuation facts, one restoration
   invocation, no second RESUME edge, and preserved runner/config.
2. `test_fast_answer_behind_unconsumed_clarification_pause_resumes_exact_pause`
   asserts the exact PAUSE and RESUME acceptance payloads and order, exact
   applied receipts and positions, one PAUSE and one matching RESUME edge, a
   physical owner, and the selected runner/config.
3. `test_pending_stop_wins_over_exact_clarification_continuation` enqueues the
   terminal stop via `SignalQueue` as `WorkflowSignal.CANCEL`, then enqueues the
   clarification RESUME and processes both through `_process_run`. The graph
   signal protocol has no separate `STOP` enum: `GRAPH_STOP_SIGNAL_TYPES` is
   exactly `{"pause", "cancel"}`, and terminal stop is the accepted `cancel`
   obligation. The test asserts exact CANCEL/RESUME acceptance payloads and
   ordering, exact applied receipts with null errors, one cancelled edge, no
   matching RESUME edge, public cancelled state, no owner, and preserved
   runner/config.
4. `test_failed_graph_rejects_automatic_clarification_but_operator_resume_rearms_driver`
   asserts the exact automatic and operator RESUME identities and payloads,
   one applied receipt for each in order, one failed edge, one operator reopen
   edge, physical ownership only after the operator delivery, and preserved
   operator runner/config.
5. `test_completed_graph_rejects_automatic_clarification_without_reopen_or_rearm`
   injects an observation wrapper around the actual completed `GraphRunDriver`
   entrypoint and asserts its invocation list remains empty. It also asserts
   the exact automatic acceptance payload, applied receipt and position order,
   unchanged terminal lifecycle count, no matching RESUME edge, completed
   public state, and no owner. Operator finalization retry remains a separate
   test.

The literal restart counterexample initially failed: after accepting the
redelivery, `read_graph_continuation_facts` selected that newest acceptance
instead of the accepted obligation named by the already-applied RESUME edge.
The production correction now reads the edge trigger first and binds the
canonical accepted RESUME and receipt to that exact obligation. No other
production policy changed.

Observed correction-5 evidence:

- Exact five product tests: `5 passed`, zero skipped.
- Full Task G focused suite: `352 passed`, zero skipped.
- Graph qualification: projection timing `8 passed`; remaining qualification
  set `59 passed`, zero skipped (cache-write warnings only).
- Durable continuation probe: `before paused manual_pause`, `queued False`,
  `after paused manual_pause`.
- Focused Ruff and Pyright passed. Signal-routing, graph-projection-boundary,
  transition-ownership-boundary, and `git diff --check` all passed.

Task G remains `implemented-unproven` until the fresh independent verifier
reruns this exact correction-5 contract.

## Correction-6 pre-position race proof

Status: implemented-unproven pending fresh verifier review. Builder and verifier
received the same contract for this pass.

The continuation evidence query now returns the graph position observed while
loading the canonical projection. Clarification delivery uses that position as
the optimistic command precondition; it never refreshes position independently
after deciding that older evidence authorizes a resume. Every stale-position
retry reloads the exact request identity, pause obligation, canonical lifecycle
state, pending STOP evidence, and its matching graph position before attempting
the command again. Operator resumes retain their existing current-position path.

`test_graph_clarification_resume_does_not_borrow_newer_position_for_stale_evidence`
adds the deterministic counterexample. A real SQLite `AsyncSession` establishes
the scheduling barrier after the continuation facts are read and immediately
before command position selection. A competing actual `GraphController` applies
resume followed by an identified `manual_pause`. The stale clarification command
must conflict at its older position; the retry must reject the now-manual pause.
The test asserts final `paused/manual_pause`, no clarification RESUME edge, no
driver invocation, and no blocked lifecycle obligation. Existing before-
preparation, during-preparation, post-position retry, fast-answer, restart/
redelivery, pending-cancel, failed-reopen, and finalization cases remain in the
focused/qualification selections.

Builder evidence recorded so far:

- Clarification continuation product file: `7 passed`.
- Focused graph policy, product continuation, and graph driver suite:
  `294 passed`, `33 deselected`.
- Durable continuation probe: `before paused manual_pause`, `queued False`,
  `after paused manual_pause`.
- Focused Ruff and Pyright passed; `git diff --check` passed.
- Graph qualification passed: projection timing `8 passed`; remaining
  qualification set `61 passed`, zero skips (sandbox cache warnings only).
- Signal-routing, graph-projection-boundary, and transition-ownership-boundary
  architecture checks passed.

This row must not be marked validated until the fresh verifier reruns the
identical contract.
