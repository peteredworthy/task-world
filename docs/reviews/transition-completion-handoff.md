# Transition completion: integrated starting point and bounded tasks

Continue in `/Users/peter/.codex/worktrees/transition-completion/task-world`, branch `codex/transition-completion`. This checkout contains checkpoint `603619991`, its original uncommitted safety work, and a selective integration from `codex/transition-ownership-completion`. Everything remains uncommitted. The donor worktree remains unchanged and available as a reference; do not merge it wholesale.

This handoff completes the requested setup. It does **not** certify the original implementation specification complete. Use [the original R1–R8 specification](centralize-transition-decisions-prompt.md), [completion F1–F8 specification](centralize-transition-decisions-completion-prompt.md), and [requirements ledger](centralize-transition-decisions-ledger.md) for implementation acceptance. The integration-only [I1–I7 checklist](transition-integration-criteria.md) is narrower and must not replace them. Give each builder and verifier the same task contract below plus the original specifications and protected invariants. Do not require a task implementer to redesign unrelated owners.

## What was combined

- Kept the intended branch's writer-reserve/reload contract; Git/auto-verification result revalidation; fan-out and executor safeguards; approval pause-diagnostic guards; durable terminal effect identity, recovery episodes and restart handling; graph-owned clarification admission.
- Ported accepted repeat expansion, explicit forward destination, exact backward reset facts, mechanical event projections, pure condition evaluation and asynchronous artifact observation. The mutable condition evaluator was removed; other old adapters are deliberately assigned to task O below.
- Ported legacy clarification source checks before preparation and again after guarded reload, retaining the target's approval continuation checks.
- Ported focused progression/replay and clarification race tests, and registered the new progression event types in the existing ownership checker. The donor's wider runtime/service rewrite, terminal ordinal identity and blanket checker replacement were not ported.
- Kept reproducible comparison and current-observation scripts in [the evidence directory](transition-integration-evidence/README.md). [Historical comparison](transition-worktree-comparison.md) describes the pre-integration states; its results are not current defects unless explicitly retained below.

## Stable boundaries for every bounded task

| Boundary | Caller supplies | Owner returns | Do not take ownership of |
|---|---|---|---|
| Legacy guarded application | Semantic action and current facts loaded after the writer reservation; explicit source/attempt identity | Accepted facts or rejection/no-op | Database coordination via shared process memory; replacing safe reload with stale caller snapshots |
| Step progression | Pinned routine, fresh run/task evidence, clock, asynchronously observed artifact facts | Exact step/repeat/jump/reset facts | Filesystem I/O inside pure policy; rerunning conditions in projectors |
| Continuation | Why work may continue, the pause/attempt/obligation it belongs to, explicit operator authorization if required | Apply/no-op/reject plus physical rearm intent | Inferring lifecycle legality from executor presence or a route status table |
| Terminal effects | Accepted success/failure episode through existing service coordinator | Durable identity and snapshot/receipt for that operation | Replacing identity with event counts, deleting old snapshots, or coupling it to unrelated signals |
| Graph lifecycle | Canonical graph state and identified command/obligation | Kernel decision and canonical event batch | Legacy row status granting graph work or changing public-view composition |
| Replay | Accepted serialized facts, including optional historical fields | Mechanical reconstructed state | Current policy, live artifact files or fabricated old receipts |

When a task needs a change outside its owned functions, specify the required input/output change to the adjacent owner first. Keep edits within named functions in large shared files; avoid whole-file transplants. Use scripts for refactors spanning four or more locations.

## Work order and coordination

Tasks P, M and G address reproduced behavior gaps. P and M share progression contracts and should integrate sequentially; G can be reasoned about independently. They both touch narrow service/consumer regions: integrate their patches sequentially in this checkout. Task O follows the stabilized progression/continuation interfaces. Task A follows M's manual-skip prerequisites and can otherwise proceed independently. Task V is the final full-spec verification pass. Each task must add a failing behavioral counterexample, implement, then receive independent verification with the identical acceptance text.

## Bounded implementer seams

### P: conditional-transition accounting (first progression task)

Own: `workflow/engine/transitions.py:decide_transition_conditions` and `_apply_configured_transition`; accepted `RunStepAdvanced`/`RunStepBackward` and, if needed, next-step completion payloads in `workflow/events/types.py`; mechanical event application in `db/projections/run_state.py` and `workflow/commands/run_lifecycle.py`. Do not change guarded loading, gate legality, terminal effect identities, or graph policy.

Observed failure: a conditional `s -> last` jump with `max_iterations: 1` reaches persisted index 2 and emits `run_step_advanced`, but persisted `transition_tracker.counts` is `{}`. The pure condition decision increments a copied tracker; the forward event does not carry that accepted change. After returning to the source step, the budget may be reused. This was found by the fresh Astra Medium setup review after the original transfer probes passed. Immediate-next conditional targets and unconditional backward targets are adjacent cases requiring proof, not independently confirmed defects yet.

Inputs: the before-decision tracker, pure condition decision (selected target and accepted counter change), current/target indices, accepted step/reset facts. Output: exact serialized accounting facts applied once with the accepted progression, or rejection/no-op with no tracker change. Preserve compatibility with historical events lacking new fields; do not rerun conditions during replay or fabricate historical accounting.

Protect: conditional and unconditional transitions stay distinct; duplicate delivery cannot double-increment; max-iteration rejection must not consume another count; reset task/attempt facts remain exact; fixture-only mutation helpers do not become production writers. Do not infer “one transition happened” from every backward event when the pure owner recorded no conditional count.

Dependencies: integrated I2 progression facts are the starting point. Settle the accepted accounting payload before M adds new progression entry paths. O can migrate adapter tests after P's API is stable.

Acceptance: use real service completion with conditional immediate-next, forward jump, backward/self-loop and an unconditional `on_complete` control. Assert persisted tracker equals the pure accepted decision, fresh SQLite replay equals live state, and redelivery does not increment twice. Return to the conditional source and prove `max_iterations: 1` actually blocks a second use. Change live artifact files before replay and prove accounting is unchanged. Keep six transferred progression acceptance cases passing. Start from `uv run python docs/reviews/transition-integration-evidence/forward_tracker_probe.py`.

### M: manual-gate progression and physical continuation (highest priority)

Own: `workflow/commands/status_mutations.py:handle_skip_manual_gate`, `workflow/legacy_policy.py` manual-skip decision/result, `api/routers/runs.py:skip_step`; narrowly scoped service/signal semantic continuation helper if needed. Do not own general resume, terminal effect identities, or unrelated API routes.

Inputs: refreshed current legacy run/step/routine, selected runner, explicit actor/time, current gate and pending-action facts, observed artifacts. Outputs: exact accepted skip/progression events plus a typed continuation disposition (terminal resolution, no continuation because another manual gate paused, or physical rearm intent).

Protect: reserve-before-load evidence; events/projectors mechanically reproduce result; selected runner remains user-selected; terminal effects use target `_reserve_terminal_effect_id` and receipts; no REST direct process spawn as lifecycle policy; do not acknowledge/duplicate physical continuation on stale delivery; another manual gate stays paused.

Dependencies: integrated repeat/forward/backward facts (I2), target existing signal delivery/rearm contract. Agree on one narrow continuation result before changing route and service.

Acceptance: actual REST skip of final manual gate becomes completed with one completion/effect; skip followed by an ordinary task durably causes consumer rearm; empty repeat then repeated manual gates persists each skip and ends completed; consecutive manual gates pause correctly; false-condition cascade; duplicate/stale skip is rejected/no-op according to owner with no double progression; missing runner action readback and acceptance agree; operator pause after queued rearm is preserved. Add a two-session same-status gate/config/step race. Use service/consumer/projectors and disposable SQLite, not successful-response UI stubs.

### G: graph automatic clarification continuation (highest priority, independent of M)

Own: graph kernel lifecycle policy/context/public export; `workflow/service.py:enqueue_clarification_resume` graph branch; `workflow/signals/consumer.py` graph resume preparation/acceptance; narrow graph-runtime canonical evidence query if necessary. Do not alter legacy continuation logic or canonical public-view composition.

Inputs: canonical graph state, canonical pause reason/diagnostic or identified pause obligation, continuation source/identity, operator authorization, pending lifecycle intent, physical ownership observations. Output: typed request/delivery decision distinguishing reject, apply canonical resume, and already-applied physical rearm/finalization retry.

Protect: graph kernel remains sole graph edge authority; stale legacy row grants nothing; pending-stop and identified obligation/outbox acknowledgement atomicity; failed reopen requires explicit operator identity; resume runner configuration; retained worktree and writer quiescence; accepted-tree finalization; pause after enqueue and pause during preparation both win over stale automatic continuation.

Dependencies: none on M or adapter cleanup. Canonical pause evidence and source semantics must be settled before service/consumer use. Do not simply add a second reason table in the consumer.

Acceptance: `docs/reviews/transition-integration-evidence/graph_continuation_probe.py` must retain paused/manual_pause; legitimate clarification answer resumes its own pause; fast response queued behind its unconsumed clarification PAUSE still works; newer operator pause before and during preparation survives; failed graph cannot be reopened by automatic answer; operator resume still works; duplicate/restart rearm has no second lifecycle event; bounded mixed/stale-row/pending-obligation/finalization tests remain passing. New deterministic graph tests carry graph_qualification.

### O: retired adapters and ownership gate (after progression port settles)

Own: retired wrapper sections of `workflow/engine/transitions.py`, public exports in engine/workflow `__init__.py`, test fixture adapter/codemod, `scripts/check_transition_ownership_boundaries.py` and representative checker tests. Do not replace target policy action enums, guarded service, graph contexts or runtime policy wholesale.

Inputs: actual production call inventory and target decision APIs. Outputs: no obsolete mutable public wrapper; migrated tests with unchanged behavioral assertions; gate detects known displaced caller decisions and unauthorized event constructors.

Protect: target semantic differences (fanout facts, recovery guards, script/auto-verify result evidence), no hidden production compatibility caller removed, no weakened tests, no new large module allowlists, new StepRepeated/RunStepAdvanced/backward payload owners admitted narrowly. Keep checker an honest architecture guard, not an unlimited SQL analyzer.

Dependencies: stable I2 event/condition names; route continuation cleanup may add violations, so coordinate M ownership first. Use one scoped script for repetitive test/export changes and inspect matches/diff.

Acceptance: no production usage of retired names; pure input immutability tests; target backward/repeat/task/human/recovery suites; representative new-route gate check, monitor status filter, caller StepCompleted/StepRepeated/RunStepAdvanced, generic write violations fail; valid projection/query/physical-resource controls pass; production scan, public import check, Ruff/Pyright pass.

### A: action availability and paired UI/backend evidence (lower priority)

Own: typed request availability result/readback in `legacy_policy.py`, API RunResponse serialization, graph readback's resource-input composition, UI Run types/ResumeDialog/request builder plus paired tests. Keep lifecycle legality in each existing owner; do not rewrite run-card behavior or general service resume.

Inputs: owner action initiation decision and required request inputs, user-selected replacement runner/config, pinned request schema. Output: one stable readback contract (e.g. action input requirements) consumed by UI, plus exact serialized request fixture accepted by backend.

Protect: no automatic runner selection; existing target retired resume works; absent replacement rejects; config-only resume preserves selected runner; graph pending intent and failed reopen authorization remain enforced; manual skip cannot advertise an unusable action; start currently has no replacement payload so do not invent one silently.

Dependencies: M's manual skip prerequisite/result contract; otherwise can follow integration independently. Port donor test/fixture ideas selectively because `agent_runner` versus `agent_runner_type` input names differ.

Acceptance: UI opens Resume from real RunCard/readback and selects explicit replacement; recorded payload fixture validated by actual REST + SignalConsumer for legacy and graph; GET availability, 202 acceptance, pending readback, final runner/config, absent replacement rejection and duplicate pending graph request; config-only path; manual skip without runner; no new UI lifecycle status table.

### V: final original completion proof and record (last)

Own: ownership inventory, architecture, R/F ledger, final independent evidence/report; tests only where acceptance gaps remain. Inputs: stable implementation and completed P/M/G/O/A results; output: exact revision, complete removed-path/retained-exception inventory and gates. Must preserve the intended terminal-effect/guarded-loading counterexamples and state that donor ordinal identity was intentionally not ported.

Dependencies: all required original rows genuinely closed. Run focused product probes, 21 target safety cases, affected slow tests, make test, lint/format/Pyright, architecture checks and normal required hooks. No commits in this setup pass; future normal commit must run the required hooks. Fresh Astra Medium full-target review is required if available, otherwise report capacity restriction; reused validator is not fresh.


## Evidence and preservation

The pre-integration snapshots are `/tmp/transition-integration-backup-20260926T195438Z`: each branch has a binary HEAD diff, a changed-file archive, status listing, and SHA-256 manifest. The donor is retained unchanged. No commit, reset, discard or archive was performed during setup.

Current integration evidence and any remaining gate failures are recorded in the evidence README and the leading integration-status section of the ledger. Do not inherit earlier broad “validated” claims without checking those current records.

Initial fresh-agent attempts hit the thread limit, so the builder and first independent verifier were reused agents using the identical I1–I7 checklist. A **fresh Astra Medium setup review subsequently ran**, reproduced the accounting gap, and independently accepted the task P handoff correction. See [its report](transition-integration-evidence/astra-review.md). This setup review does not certify original-spec completion. After tasks P/M/G/O/A/V, a fresh Astra Medium reviewer must assess the full R1–R8/F1–F8 target; any gap starts another augmented builder/verifier round.
