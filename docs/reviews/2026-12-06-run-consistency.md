# Run consistency investigation

## Current state (2026-12-07)

The recovery branch was fast-forwarded into `main` at `1654073e0`. Task World
restarted from that code. The backend health check and frontend returned HTTP
200. The final host graph qualification passed 1,144 cases. The growing-graph
implementation and its verification are recorded in the
[hardening plan](../plans/2026-12-04-growing-graph-revision-hardening.md).

The original Slice 1 run `10636e72-cf1f-469d-8f29-89c3c8a8f88a` was
cancelled after the restart. Task World reports it as `cancelled` with no
lifecycle actions. Its history and worktree `worktrees/r248` retain checkpoint
`4183aca14` for reference. Start follow-on work in fresh runs from `main`.

## Original incident

Before cancellation, the run was paused at **Implement the Change**. The last
two worker attempts timed out while running a
pre-agent submission gate. In both cases, process-group cleanup raised
`PermissionError: [Errno 1] Operation not permitted`; the resulting task error
was dropped and later appeared in graph readback as a missing execution.
The corresponding tracebacks are in `.orchestrator/logs/dev/latest/backend.log`
at approximately lines 866–1027 and 1137–1299.

Earlier completed baseline audits ran two file checks followed by the project
test command, `uv run pytest tests/unit tests/integration --tb=no -q
--ignore=tests/integration/test_full_persistence.py`, whose configured default
timeout was 600 seconds. The interrupted command and its process identity were
not recorded, so that command is a likely cause of the timeout rather than a
proven attribution. There was no Codex process receipt for either failed
attempt. An earlier, separate failure reported denied `sandbox-exec` access.

The read-only inspection found no matching test process or open file under
`r248`. The historical record lacks an exact gate process identity and exit
receipt. The separate isolated run
`01fd8f52-dc53-428b-afb8-899bd2f922a7` was deliberately paused during overlapping
tests and is not evidence of the same failure.

## Reproduced consistency failures

- A real SQLite writer held through retry exhaustion prevented managed recovery
  from being persisted; fallback lease revocation could leave unaccepted worker
  files in the run worktree. Repeated cancellation also released ownership early
  in several error handlers.
- A gate could report success after its shell exited while another process in
  its group, with inherited output closed, continued to run. A restarted server
  could also reconcile a baseline or submission gate while that child remained
  alive.
- An ordinary graph check likewise returned success and removed its snapshot
  while an output-closed child in the same process group was still alive.
- A granted worker could enter the shared checkout and read unaccepted files
  while an earlier worker's durable recovery was still pending. The same
  handoff was reproduced during restart reconciliation.
- A semantic attempt could finalize while its disposable checkout's Git
  removal was still in flight. In a real-process restart probe, a successor
  started while that exact Git child was stopped and alive. Semantic checkout
  ownership is now recorded separately from gate ownership and checked before
  recovery, lifecycle effects, finalization, and startup worktree cleanup.
- An isolated Task World review exposed a separate gate hang under the server's
  `uvloop`: the supervisor inherited duplicate output sockets, so the server
  waited for output EOF while the supervisor waited for the server's cleanup.
  The run was cancelled through its API and the identified supervisor exited.
- A closed task unit with distinct logical and record candidate IDs could fail
  to bind its accepted evidence into a later final audit.
- A failed run-wide final audit could leave no final blocker and permit the run
  to complete before correction.
- Node-detail readback could label a revoked or released historical lease as
  `active_lease`.
- A real `post-checkout` hook changed a tracked file in a disposable gate or
  check workspace. Both commands reported success against the original Git
  tree while consuming the changed file. A reversible checkout filter also
  changed the physical bytes while Git reported a clean diff.
- A final audit could start after waiting for checkout ownership even though a
  different region had accepted a newer snapshot with identical tree bytes.
  A real Git and SQLite regression reproduced the stale audit; dispatch and
  scheduling now use the same latest-snapshot identity query, and the stale
  lease is settled without starting the auditor.
- A generic planner could submit final obligations with the accepted batch
  order reversed. That could make the final check select an earlier tree and
  leave the later audit blocked. The accepted-patch boundary now checks order
  for both generic and sealed planners, including later attached batch edges.
  The final-check scheduler also rechecks current plan authority, so a check
  created before plan selection cannot lease an earlier batch from stale
  evidence. Ambiguous plan orders are refused.

The SQLite reproductions establish separate real defects; they do not identify
the owner of the writer lock in the earlier qualification failures, and do not
prove that SQLite caused the live run's gate timeout.

## Recovered checkpoint

Before cancellation, the live API reported `graph_blocked` with no active
leases. The implementation worker had no candidate for its required checks
and verifier. An infrastructure failure recorded the missing execution
callback on lease generation 9, and the recovery plan required evidence for
a retry from the saved checkpoint. The standard Resume action retained that
blocker.

The resumed qualification covered the later owner-marker and restart changes
from the recovery checkout based on `213b33007`. The broad sandbox test run
identified a stale fixture which attempted to remove an empty gate directory
after the checkout had gained its durable marker. The corrected fixture
validates the owner before deleting its own test workspace and passed on
rerun. The sandbox also prevented loopback connections, process inspection,
and application of the gate's macOS sandbox profile. The unchanged host graph
qualification passed all 1,138 cases (8 serial timing cases and 1,130 parallel
cases). The ten-file projection closure passed all 1,102 tests.

## Validation and limits

After the Task World review exposed the submission-gate path fixture failure
and the equal-tree audit handoff race, the corrected candidate passed the full
`make test` gate: 7,614 main Python tests, 1,112 graph qualification tests, and
527 UI tests. Five main-suite tests were skipped. The separate immutable graph
projection closure passed 1,102 tests. The affected semantic-checkout fixture
also passed under a temporary parent named like the real submission gate.

The combined SQLite and gate-recovery tests passed independently: 21 tests
covered real SQLite writer contention, repeated cancellation, gate restarts,
missing receipts and retained checkout-hook processes. A separate graph review
passed 204 focused cases, including the real Git/SQLite driver recovery path.
The gate supervisor now closes inherited descriptors other than standard
streams and its explicit ownership pipes. A real `uvloop` baseline gate that
previously timed out after its command exited now completes, and four `uvloop`
cases cover normal completion, timeout, cancellation and denied cleanup. The
focused gate, restart and workspace suite passed 63 tests.
The ordinary-check supervisor uses the same process-group cleanup. A real
file-backed SQLite driver/API test observed the exact active lease, checkout,
and child during a denied signal; after the child exited, the check result was
accepted and the lease was released. The combined gate/check/dispatch suite
passed 179 tests. Independent real-SQLite red/green probes also observed queued
workers reading unaccepted data before the recovery handoff fix and restored
data only after recovery with the fix.
Disposable gate and bound-check preparation now suppresses Git hooks and
filesystem monitors for the checkout. An isolated index identifies ordinary
untracked files, while raw tracked bytes and modes are compared with accepted
Git objects before commands run; verification itself does not run clean
filters. Gate setup is checked again after environment preparation, and checks
reverify after dependency provisioning while allowing explicitly generated
`node_modules` directories. Real-Git cases cover the hook counterexample at
both boundaries, a reversible clean/smudge filter, npm lifecycle modification,
and missing or inconsistent check identities. An uncertain owned-gate
preparation retains its durable owner; failed semantic preparation retains its
checkout, reports its path, and raises a settlement error through the driver.
Check cleanup now verifies that Git removed the worktree registration; a failed
removal keeps the checkout and reports a settlement error instead of success.
The same settlement behavior applies when semantic cleanup fails after its
runner has finalized; an independent driver test observed the retained owner
and a queued sibling blocked behind it. Invalid UTF-8 from a Git checkout
filter is also fenced as an uncertain preparation instead of escaping as a
decoding error.
Semantic workspace receipts now identify each physical checkout independently,
including after its lease ends. Recovery joins a known runner before cleaning a
ready checkout and refuses to reuse a workspace whose Git preparation or
removal was interrupted without proof of settlement. The dashboard reports
unresolved owners and makes incomplete history explicit.
The run-detail notice passed five independent rendering cases; a real SQLite
and ASGI check returned an explicit error for unavailable graph history. A
real gate subprocess and ASGI probe showed a cleanup denial while its child
was alive and showed the notice clear after cleanup. With 10,000 unrelated-run
and 10,000 same-run historical events, the new polled endpoint used a bounded
canonical tail and reported partial data when it could not establish the state.

### Ordinary check ownership after executor replacement

Graph dispatch records `graph_check_workspace_observed` against the exact run,
node, execution, lease and generation. A snapshot-bound check records its owner
and marked checkout before Git adds the worktree. An unbound check records the
run checkout and never removes it. Dependency installation and the check
command record separate intents with the invocation digest, working directory
and timeout. The supervisor records its process identity before receiving the
start byte. Normal completion settles the process and checkout before
publishing the result.

The production driver's startup path calls `recover(..., defer_agent_dispatch=True)`
and `reconcile_runtime`. The workspace preflight fences pending Git effects
while a previous owner is unresolved. A recorded group is observed without
signalling it. A launch without a recorded identity and Git preparation or
removal without a settlement receipt retain an explicit reservation. When the
group is gone and checkout ownership can be validated, recovery removes the
exact disposable checkout and writes its settlement receipt. The exact
interrupted lease then follows the existing `agent_died` recovery policy,
which records `runtime_death_recovery_required` with retryable evidence for
an interrupted check within its retry budget. Recovery does not replay the
old dispatch or infer a check result from process exit.

The counterexample in `tests/integration/test_graph_check_restart_ownership.py`
uses a real Git snapshot, file-backed SQLite and a benign child started by the
production outbox executor. It kills the original executor process and runs
startup reconciliation with a replacement. Before the change, the test failed
after the group exited: `reconcile_runtime` still reported
`execution exec-4 has an ambiguous prior dispatch and no durable managed ownership evidence`.
The node-detail API had shown the same active lease while the child lived,
and the replacement had no ownership evidence to settle it afterward.

After the change the focused command passed all five cases:

```sh
uv run pytest --run-slow -q -n 0 --timeout=180 tests/integration/test_graph_check_restart_ownership.py
```

The ASGI node-detail reader showed the same active lease through the live
check and npm installer cases, then no active lease after exact cleanup.
Canonical event readback matched the checkout, lease generation and supervisor
identity to the observed process, and showed a retryable blocker after
settlement. Separate cases interrupted a Git checkout filter during preparation
and stopped at the Git removal invocation. Repeated recovery observed the same
lease and workspace reservation. The healthy case published a passing result
and settled the owner. The adjacent check process, artifact publication,
snapshot integrity, startup, semantic workspace, gate restart and dispatch
suites passed 183 cases. Group absence
is a point-in-time observation of the recorded group. It gives no evidence
about detached descendants or Git operations whose settlement was never
recorded.

Task World run `26c502ae-29c5-4b23-bb0a-c3df86af3160` built this change from
`6628b96f8` using the selected Codex Server runner. The project test command
passed during baseline capture and again in the submission gate. The new
regression file was absent at baseline, then passed in the submission gate.
The independent verifier reran all five cases in 10.98 seconds, reproduced
the live-group fence and later settlement through `GraphRunDriver`, and graded
all three requirements A. Both runner attempts finalized, the graph run
completed, and `run_worktree_commit_completed` recorded
`7700b4414b233b53c4418abe9003656fa044d356`. The resulting tree matches the
candidate snapshot reviewed by the verifier.

### SQLite write ownership during deadline cancellation

The host qualification after integration timed out in
`test_evaluation_timely_submit_cannot_finalize_after_turn_expiry`. The test's
journal reached runner exit and stopped before recovery. A process sample
showed SQLite waiting on its busy handler. A traced repeat reproduced three
stalls in disposable driver runs. Each showed `BEGIN IMMEDIATE` succeeding
before cancellation interrupted a statement on that connection. SQLAlchemy
invalidated it, so session cleanup tried to roll back without the original
connection. Both the deadline diagnostic and recovery then hit the write lock.

The file-backed SQLite engine now keeps the live connection attached when a
statement is cancelled inside a transaction. Cleanup rolls back on that same
connection after the queued SQLite operation. The deterministic regression in
`tests/integration/test_database.py` holds a real SQLite read inside a write
transaction and attempts recovery while handling the cancellation. The
replacement `BEGIN IMMEDIATE` failed with `database is locked` before the fix
and succeeded afterward. All 32 traced deadline cases and 14 focused database
and deadline tests passed after the correction. The traces recorded rollback
on the cancelled connection before recovery acquired the writer.
The unchanged graph qualification gate then passed 1,144 cases, including
8 serial timing cases and 1,136 parallel cases.

Substantive limits remain:

1. A real gate command launched a child that called `setsid()` and closed its
   inherited pipes; the gate reported success while that child remained alive.
   The process-group checks for gates and ordinary checks do not prove exit of
   detached descendants. Checkout hooks are now suppressed at the disposable
   gate and check boundaries, but Git filters and commands can still start
   detached children. Interrupted gate checkout preparation or cleanup remains
   reserved when such children cannot be ruled out. Ordinary checks also
   retain an interrupted launch without a recorded supervisor identity. A stuck
   filesystem read can retain an owner indefinitely while cancellation waits
   for the verification thread; uncertain preparation remains fenced. A
   contained execution backend with a verifiable process-tree contract remains
   necessary.
2. A real driver test observed a final auditor running in a dirty shared
   checkout whose HEAD tree differed from the accepted candidate's leased
   tree. Accepted candidate content can normally be present as dirty changes,
   so that observation alone does not prove that the tracked file contents
   differed. A stronger disposable driver probe then deliberately changed a
   tracked file after final-check acceptance and before audit dispatch: the
   auditor read the changed bytes, a passing report was accepted, and the run
   completed. The new pre-dispatch comparison rejects that observed drift and
   accepts a matching dirty checkout. It does not make the checkout immutable:
   later writes, ignored and cache paths, and Git filter normalization remain
   outside its proof. Accepted snapshots containing submodules are refused.
   Disposable gate and check workspaces receive an additional raw tracked-file
   check, but it is also only a point-in-time observation: ignored/cache paths,
   later writes and detached filter children remain outside its proof. Git
   checkout transformations that change tracked bytes are rejected, including
   reversible filters and line-ending conversion.
3. Unsupported generic or missing final-acceptance inputs now defer before an
   audit lease, and typed decisions resolve the exact cited candidate record.
   Some canonical non-decision audits can still lack the report or task-unit
   evidence needed to clear a later failure. An audit whose `run_baseline`
   cannot be determined also remains a conservative pending blocker.
4. Manual review mutations and ordinary agent execution do not yet share the
   same admission lock. The restart fence does not establish that those manual
   operations are safe to run concurrently with an agent or unresolved Git
   cleanup; they need a shared ownership boundary.

OpenHands local also declares its agent loop non-process-owning, but its
installed terminal tool can start external and background processes. Changing
that declaration to `unsupported` alone made an ordinary scripted driver run
fail during finalization, so that experiment was not retained. Its capability
and normal-completion policy need a coordinated repair; the selected Codex
Server path was tested separately.

Startup now defers agent dispatch until the production driver's reconciliation
has checked durable ownership. Previously claimed checks without durable
ownership receipts remain blocked. The final startup
identity reread is not an atomic admission transaction against unrelated
concurrent graph writers; low-level non-driver callers of `recover()` must
order reconciliation themselves. A stuck Git or filesystem call can retain an
owner indefinitely while its worker thread is drained.

The broader runtime-health endpoint also retains an on-demand historical query
cost described in [runtime-health-query-cost.md](runtime-health-query-cost.md);
the new dashboard notice polls a separate bounded endpoint.

## Follow-on work

Run these changes in separate Task World worktrees from the same `main`
revision. Review each candidate before integrating it.

### Operator recovery for a lost execution

Add an operator path for future `runtime_death_recovery_required` failures.
Tie any retry to the exact failure, revoked lease and retained snapshot.
Require evidence that the previous execution and its workspaces have settled,
and authorize at most one retry for that failure within the existing budget.
Exercise the supported operator path with disposable Git and SQLite state.
Cover stale identities and incomplete ownership evidence as refusal cases.

### Shared ownership for manual review writes

Use the existing worktree ownership boundary for manual review operations that
write to the run checkout. Start with file revert and prune apply. Verify that
an active runner or unsettled checkout owner prevents a review mutation and
that an idle run can still complete the operation. Prove both outcomes through
the review API using disposable Git worktrees.
