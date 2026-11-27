# Runtime limits and ownership — Builder pass 1

Implementation checkout: `worktrees/graph-only-cutover`, branch
`codex/real-model-qualification`. The implementation uses no model transport and
does not access live application persistence. This report covers Q1 and Q2;
the frozen five-case public evaluation proof is recorded separately.

## Resulting contract

`config.GraphExecutionBudget` is the shared strict Pydantic boundary for API,
storage and runtime policy. Existing `{max_runner_starts: N}` objects remain
valid. Complete evaluation policy additionally bounds received rejected answers
per run (32), rejected answers per execution (2), whole execution wall time (180
seconds), whole run wall time (2,880 seconds), and starts per node (1). Values can
lower these ceilings. The sealed evaluation authority fixes all reviewed values
and five single-use sibling runs, with an earlier absolute four-hour batch
deadline and aggregate start/rejection ceilings of 80/160.

The runtime counts canonical baseline reservations and distinct accepted
rejection events. A baseline is charged conservatively even if a crash prevents
the first physical model start. A restarted dispatcher cannot construct another
runner for that same reservation; recovery and new leases cannot buy another
start for the same node. Codex checks admission before `turn/start`; CLI checks
it before both initial process creation and a repair subprocess. A single
execution cannot acquire another model start. Baseline counts therefore bound
physical model starts; they are not a claim that every charged reservation
made a paid request.

GraphController rechecks admission inside the canonical write transaction before
start/resume, scheduling, baseline, rejection, staging, completion witness,
finalization and final completion. Effective baseline duration is normalized
before pure identity validation, preserving exact redelivery. Two charged
rejections forbid a third answer even when that answer would be valid. Identical
rejected delivery readback does not spend another allowance. Staged close time
can only shorten the remaining whole-turn deadline; a sub-second remaining
window refuses a new stage rather than extending it.

Execution and run deadlines derive from durable first-baseline timestamps;
restart never resets them. The current owner watches the earliest execution,
run and batch deadline, including submit checks and staged close. At expiry it
closes callback ingress, starts the exact cancel hook and cancels the owner
before trying to persist telemetry. Reported roots stop concurrently with a
blocked cancel hook. The owner joins adapter, cancel hook, exact root stops,
heartbeat and durable error evidence before release. Unknown root identity or
unconfirmed shutdown refuses reuse. Intentionally detached descendants remain
outside the supported runner contract, as required by the September 25 policy.

Registry ownership is fenced during `prepare_run_quiescence`, before the signal
consumer joins a cancelled driver. The production done callback cannot remove
that owner while a cancel hook is pending or failed. Repeated quiescence calls
reuse the same cancellation future, including after timeout. Runner post-exit
submission remains legitimate work while `execute()` is active.

Public effort accounting now includes the complete configured policy, remaining
rejected-answer allowance and durable budget-stop cause. Canonical graph failure
remains the lifecycle diagnostic owner; obsolete mutable row markers cannot
replace it or authorize execution.

Bounded host-process observations are admission prerequisites, rather than
advisory telemetry. CLI propagates a mandatory observer refusal and kills/joins
the just-spawned child before feeding the prompt. Cancellation during a blocked
observer takes the same joined cleanup path, even for a TERM-resistant child.
Ordinary optional CLI observers keep their previous best-effort behavior.

HTTP qualification uses durable resource evidence rather than the executor's
process-local registry. A second final `exited` or `non_process_exited` observation
carries a strict versioned `resource_settlement` payload only after physical
workspace cleanup. It lists every exact reported root, or an explicit supported
non-process declaration. Historical observations without this payload remain
valid readback but cannot qualify the frozen evaluation.

`inspect_execution_resource_settlement` reads those canonical receipts through a
new session, matches the exact execution/node/lease/generation, requires no active
or suspended lease, and independently observes every reported root off the event
loop. An empty registry is irrelevant. Missing evidence, a surviving or unknown
root, a later uncertain observation, or a receipt preceding the exact finalized
event refuses closure. Safely stopped unfinalized/recovered executions can still
be resource-settled so the batch can record their failed verdicts.

`inspect_execution_settlement_limits` separately checks the sealed per-case,
per-node and per-execution counts and the final post-cleanup receipt timestamps
against execution, run and batch deadlines. Late cleanup cannot qualify a bounded
case, even when its resources are safely closed. Runtime also latches a late stop
before releasing its worktree owner. External cancellation preserves the trusted
receipt from its joined cleanup path without converting cancellation into success.

Exact process observation now returns `UNKNOWN` when PID and birth still match
but `execv` changed the command hash. Only actual exit or a different birth
identity establishes `GONE`; signalling still requires the exact original
identity. A real execv counterexample proved the prior false-positive exit.

## Red evidence and product-path proof

- Real `GraphRunDriver` initially accepted completion when a runner advanced the
  injected clock 181 seconds before submission, and when it submitted timely but
  advanced 181 seconds before terminal return. Both cases now refuse accepted
  finalization and dispatch no next runner.
- The independent registry probe originally reported `wrapper_done=true`,
  `cancel_hook_done=false`, and `registry_reports_owned=false`. The unchanged
  probe now reports ownership retained. Its follow-up uses a real TERM-resistant
  writer, quiescence timeout and repeated cancellation; all eight ownership and
  no-late-write observations pass.
- The validator's exact baseline retry initially produced `execution baseline
  conflicts` because the stored 180-second duration was compared with a default
  7,200-second request. The real controller transaction now returns no events for
  that exact retry, while a replacement dispatcher refuses a second runner.
- A real held `BEGIN IMMEDIATE` initially delayed the deadline's cancel hook and
  left a reported subprocess alive. After the stop-order fix, the unchanged
  independent probe observes `cancel_hook_started=true` and
  `reported_process_alive=false` while the SQLite writer is still held, followed
  by a non-completed outcome with the durable deadline cause.
- The strengthened graph-driver acceptance case additionally blocks the cancel
  hook itself. Its exact reported TERM-resistant root exits before either the
  hook or SQLite writer is released. Registry ownership remains present until
  both finish; no accepted finalization or active lease remains.
- A real two-rejection scenario records exactly two events despite redelivery,
  refuses the runner's valid third answer, and retains spent allowance through a
  new database session. A two-start exact-limit scenario still completes its
  graph and finalization successfully.
- A real CLI observer-refusal probe originally returned success and submitted
  after logging the identity error. The unchanged independent probe now reports
  `observer_refusal_propagated=true`, `submitted=0`, `start_admissions=1`. The
  adapter regression also confirms the owned child has exited. A second red
  counterexample cancelled CLI during a blocked identity observer and found its
  TERM-resistant child still alive; bounded cleanup now joins that exact child
  before propagating cancellation.
- A genuine completed run supplies canonical post-cleanup receipts to a fresh
  reader with no registry. A deliberately incorrect typed receipt naming a real
  surviving root is refused; killing/joining that exact root then permits closure.
  A fresh real event-store replay placing a matching receipt before finalization
  is refused. A safe late final receipt remains resource-closed but fails the
  separate deadline check. A real driver cancellation followed by the production
  recovery-effect drainer records closure without any accepted output.
- A real child used execv without changing PID or birth time. The prior observer
  falsely returned `GONE`; it now returns `UNKNOWN`, refuses exact signalling,
  and reports `GONE` only after the child is actually killed and joined.

The independent probe sources are
`/private/tmp/qualification-independent-process-probe.py` and
`/private/tmp/qualification-independent-deadline-lock-probe.py`; their validation
report is maintained by the independent Validator.

## Checks

Focused seven-case runtime qualification: **7 passed in 17.90 seconds**. This
includes deadline before submit, deadline after timely staging, held-writer and
blocked-hook process stop, duplicate rejection accounting, exact start-cap
completion, restart reservation refusal and production done-callback fencing.

The broader six-file runtime regression selection passed **117 tests in 139.08
seconds** after the deadline/registry corrections. After the mandatory CLI
observer correction, the CLI adapter, budget, ownership and real post-exit
selection passed **92 tests in 10.21 seconds**, including both new subprocess
cases. These overlapping selections must not be added together.

The final frozen six-file runtime selection passed **122 tests / 0 skips in
192.51 seconds**, including durable settlement, external cancellation, mandatory
metadata and execv cases:

```bash
PATH="/private/tmp/task-world-qualification-venv/bin:$PATH" \
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --no-sync pytest \
  --run-slow --run-e2e -m 'not external_model' -n 4 --timeout=180 -q \
  --tb=short --show-capture=no \
  tests/unit/test_graph_driver_logic.py tests/unit/test_graph_execution_budget.py \
  tests/unit/test_graph_process_ownership.py \
  tests/integration/test_graph_post_exit_process_ownership.py \
  tests/integration/test_graph_execution_process_authority_regressions.py \
  tests/integration/test_graph_run_driver.py
```

The final resource helper, ownership predicate and strict workflow settlement
payload source bytes were Ruff-formatted before fingerprint freeze. Targeted
strict Pyright passed with the explicit disposable venv interpreter. No test
selection invoked model transport or the live application's persistence.

Targeted Ruff and strict Pyright passed (zero errors/warnings); root's initial
whole-tree static and architecture checks passed before the final mandatory CLI
observer correction. Root owns the final whole-tree static and required gate
checks on the complete frozen source. Runtime source is frozen except for fixes
required by those checks or independent validation.

The first broad run identified an introduced unconditional database read in the
pure driver interface; it was corrected to the opt-in budget path. Its pure
driver file then passed all 35 tests. Two previously unexercised assertions were
updated to current authority: invalid persisted creation policy is rejected
before any run/event is written, and a historical reopen row marker preserves
the canonical `forced_for_test` failure diagnostic. Failed status, no dispatch,
and explicit operator resume assertions remain intact. These are behavioral
corrections, not suppressed failures.

The required full gate then exposed six failures in the existing output-dispatch
unit file: the explicit unmanaged direct-execution override had started querying
the deliberately schema-free real session for durable budgets. The production
boundary now honors that existing override before budget admission, baseline
redelivery accounting, watchdog setup and settlement persistence. The default
and explicitly managed paths retain every durable budget and receipt check.
No schema fallback or database exception suppression was added. The unchanged
output-dispatch file passes **124 tests in 5.30 seconds**. Scoped Ruff, format
checking and strict Pyright all pass; the protected oracle source bytes were
not changed. The managed driver-logic, budget and full graph-run-driver
regression selection then passed **105 tests / 0 skips in 122.87 seconds**.

The next full gate passed the default suite but exposed the storage-start
qualification test's ten-second completion guard under parallel load. The
captured failure shows continuing worker/verifier completion, lease release and
snapshot cleanup when the guard cancels the owned driver; it shows no blocked
ownership handoff. The unchanged case passes alone in **3.93 seconds**. This
functional test proves API start, the applied lifecycle obligation, completed
readback and missing-history refusal. Its wall-clock guard is independent of
the execution-limit contract proved with injected clocks. The guard now uses
the same bounded **30 seconds** as equivalent scripted lifecycle completion
tests, allowing both managed phases and their joined cleanup. All functional
assertions and final consumer cleanup are preserved. The entire storage-readback
file passes **9 tests in 9.15 seconds** (the start case takes **3.96 seconds**),
and scoped Ruff/format checks pass. Root owns the repeat full qualification-load
gate; no production code or protected fingerprint source bytes changed here.
