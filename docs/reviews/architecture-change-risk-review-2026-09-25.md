Architecture review, 25 September 2026

The largest opportunity is to reduce the number of places that interpret the same facts. The graph command kernel already provides a useful foundation: immutable projections, explicit commands, execution admission, optimistic concurrency, and an outbox committed with events. The surrounding workflow and runtime layers still carry overlapping lifecycle decisions, local summaries of durable facts, and transaction boundaries that require callers to know implementation details.

This review covers the current checkout, primarily backend execution, persistence, recovery, and submission. It includes limited UI status readback inspection. It is an architectural assessment, not a complete bug audit or a claim that the recommended changes already exist. No application source or live state was changed. Historical review ledgers supplied context; the findings below come from current source inspection. Line counts include comments and blank lines and measure size, not complexity by themselves.

The user clarified that the workflow lifecycle belongs to the legacy mechanism and the graph lifecycle belongs to an independent new mechanism. The current implementation does not maintain that separation. Graph runs bypass the legacy `RunWorkflow` execution loop, but still use `WorkflowService` lifecycle mutations and consult the workflow row to decide whether graph execution may continue. The target below therefore means removing workflow-row lifecycle authority from graph execution. Shared metadata or a common UI response may remain, but a graph status exposed there must be derived and must not control the graph through the legacy lifecycle.

1. **Give each lifecycle fact one owner and make the product status a projection. Highest priority.**

   A graph run currently has a workflow `RunStatus` and a graph `RunLifecycleState`, in separate event aggregates. The latter includes `queued`, `pausing`, `resuming`, and `cancelling`; the former includes `stopping`. This can be a valid separation, but the implementation contains a substantial protocol for making them agree.

   The clearest example is operator reopening. `WorkflowService.apply_resume_run()` changes the workflow row to ACTIVE and stores `GRAPH_OPERATOR_REOPEN_PAUSE_REASON` in `pause_reason`. The driver reads that marker, resumes the failed graph, and clears the marker. Recovery first parking the workflow row in PAUSED needs another distinction. The source comments document the failure cases this protocol prevents.

   Sources: [resume and marker creation](/Users/peter/code/task-world/src/orchestrator/workflow/service.py:1365), [driver consumption](/Users/peter/code/task-world/src/orchestrator/workflow/graph_driver.py:700), [separate event aggregates](/Users/peter/code/task-world/src/orchestrator/graph_runtime/store.py:1999), [graph transition table](/Users/peter/code/task-world/src/orchestrator/graph/commands/lifecycle.py:32).

   This coupling is operational: the driver's `_still_active()` reads workflow-row status and supplies the drive loop's continuation predicate. The start handler applies the workflow transition before branching on execution mode. Pause/cancel handlers apply both graph and workflow transitions. Sources: [continuation predicate](/Users/peter/code/task-world/src/orchestrator/workflow/graph_driver.py:802), [start routing](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py:1166), [pause/cancel routing](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py:1314). The integration test explicitly observes workflow ACTIVE while the graph remains failed between resume and driver execution: [reopen test](/Users/peter/code/task-world/tests/integration/test_graph_run_driver.py:1882).

   There is also a legitimate distinction to preserve: graph computation can finish before the final worktree commit succeeds. `finalize_graph_run_completion()` already requires a durable commit receipt before reporting product completion. Collapsing those facts into one enum value would lose information.

   Recommended ownership: the graph kernel owns applied graph lifecycle; the signal stream owns requested operator actions; an explicit finalization obligation owns the remaining Git work. Derive the workflow/API status from those facts. For example, completed graph work with an outstanding commit obligation is finalizing, and a failed finalization carries a typed blockage. Record a typed, identified reopen request instead of encoding an instruction in a reason string. A compatibility status can retain today's public enum while the detailed status exposes the distinction.

   Start with the reopen path. Preserve the existing behavior tests while moving intent consumption into the lifecycle command transaction. Then remove the marker writer, reader, and clearing operation together. The acceptance criterion is that operator resume, crash recovery, and clarification resume remain distinguishable after a restart without inspecting diagnostic text.

2. **Make transaction ownership explicit and describe long operations as durable protocols. Highest priority.**

   `_dispatch_event_signal()` says that handler effects and `SignalProcessed` commit atomically. It awaits the handler and then appends the processed event. However, `_handle_run_start()` calls `apply_start_run()`, which commits internally before returning. Pause and resume service methods also commit. Graph lifecycle helpers use their own controller sessions.

   Consequently, the actual behavior includes committed intermediate states before signal acknowledgement. Existing redelivery and reconciliation may recover them, but a reader cannot rely on the advertised transaction boundary. An outer rollback cannot undo an inner commit.

   Sources: [consumer transaction claim and acknowledgement](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py:1055), [start handler](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py:1166), [service commit](/Users/peter/code/task-world/src/orchestrator/workflow/service.py:696), [graph pause coordination](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py:1314).

   Use one transaction owner for accepting a command, appending its events, recording required effects, and acknowledging that acceptance. Internal append functions should not commit. Standalone entry points can wrap them in a transaction. Physical work such as runner shutdown and Git changes happens afterward, with identified requests and receipts. Acknowledging a signal then means its durable obligation was accepted, not that the physical effect finished.

   Do not hold SQLite's write transaction while waiting for a runner to stop. Keep the controller's existing short write transaction and its rechecks of pending stop signals and required effects. These are concrete protections already present in [GraphController](/Users/peter/code/task-world/src/orchestrator/graph_runtime/controller.py:442).

   Extend the same receipt discipline to completion hooks. `apply_complete_run()` commits terminal state before environment hooks and optional worktree cleanup; re-entry returns immediately for an already completed run. This creates an architectural gap for replaying those effects after interruption. Decide which hooks are required versus best effort, and persist required obligations. The graph finalization commit receipt is an existing pattern to reuse. Sources: [completion service](/Users/peter/code/task-world/src/orchestrator/workflow/service.py:801), [cleanup effect](/Users/peter/code/task-world/src/orchestrator/workflow/completion.py:11).

3. **Replace generic status setting with owned semantic transitions. High priority.**

   Event sourcing centralizes persistence, but it does not itself centralize decisions. `UpdateRunStatusCommand` accepts old and new statuses, and its handler writes a `RunStatusChanged` event without checking a transition policy or current state. Callers supply that policy. The projector applies the event to the row.

   Decision sites include the legacy engine, service, runner monitor, and the manual-step-skip API route. The route constructs a PAUSED-to-ACTIVE event and evaluates subsequent step progression itself. The monitor can also emit a pause directly. Thus the documented signal-consumer ownership has exceptions beyond the documented CLI compatibility path.

   Sources: [generic mutation command](/Users/peter/code/task-world/src/orchestrator/workflow/commands/status_mutations.py:20), [projector](/Users/peter/code/task-world/src/orchestrator/db/projections/run_state.py:303), [manual gate skip](/Users/peter/code/task-world/src/orchestrator/api/routers/runs.py:1550), [runner monitor](/Users/peter/code/task-world/src/orchestrator/runners/runtime/monitor.py:126), [legacy engine](/Users/peter/code/task-world/src/orchestrator/workflow/engine/engine.py:114).

   Define operations such as `SkipManualGate`, `RunnerLost`, and `RequestResume`. Route them through the owning policy at the transactional boundary. Keep replay reducers mechanical: they apply accepted facts rather than silently becoming another current-policy engine. The graph already distinguishes command admission from event relationship validation; preserve that distinction.

   The current signal-routing script bans three retired registry names. It does not prove that lifecycle events only originate from authorized owners. Add an architectural check for transition producers, with explicit compatibility exceptions, and narrow the exported write API. This would prevent future additions from recreating the distributed policy. Source: [current routing check](/Users/peter/code/task-world/scripts/check_signal_routing.py:17).

4. **Make execution states carry the evidence they require. High priority.**

   `ExecutionAttemptValue` has 81 fields, 55 of which allow `None`. Its state enum has six values, but staged, witnessed, finalized, and recovery evidence occupy the same flat object. State validity therefore depends heavily on command and reducer code remembering the relationships between fields.

   An isolated representation check confirmed that `GraphProjection.model_validate()` accepts a minimal `finalized` attempt with identity fields but no payload reference or final snapshot. This does not show that production commands can create it: command admission and event relationship validation add protections. It shows that the type alone cannot explain the state invariant.

   Source: [execution attempt representation](/Users/peter/code/task-world/src/orchestrator/graph/projection_models.py:719).

   Group common facts into immutable values such as execution identity, snapshot evidence, staged submission, close obligation, and recovery evidence. Use a discriminated union or validated state-specific constructors for lifecycle variants. A staged variant should require its submission receipt and close obligation; a finalized variant should carry the evidence establishing its accepted outcome. Recovery must retain the previous evidence it needs rather than copying a separate set of nullable fields into each variant.

   Adopt this incrementally at transition constructors and public queries. Preserve historical event decoding through explicit compatibility adapters; historical absence of evidence must not become fabricated proof. Checkpoint formats are disposable, while accepted events remain authoritative.

   Adding a Pydantic validator alone is insufficient: reducers use `model_copy(update=...)`, which does not validate the update. Preserve immutable sharing, but make transition helpers construct validated state variants. Replay, checkpoint, immutability, and performance checks must accompany this change.

5. **Separate local resource ownership from durable outcome policy. High priority.**

   `_AgentExecutionSession` holds callback registrations and draft grades, which belong locally. It also tracks `submitted_callback`, patch acceptance, successor acceptance, finalization acceptance, rejection exhaustion, and close delivery. `ExecutionSubmissionCoordinator._require_planner_patch()` consults session flags before reading the canonical completion contract. `GraphDispatchExecutor._handle_agent_result()` uses local submission and rejection facts to choose recovery versus witnessing.

   Sources: [session fields](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1199), [submission decision](/Users/peter/code/task-world/src/orchestrator/graph_runtime/general_submission.py:635), [return decision](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:3486).

   Keep draft input, callbacks, tasks, locks, and transport handles local. For managed execution, derive accepted submission and patch state from the durable attempt and receipts. Convert runner return, rejection, timeout, and process observations into typed facts, then use one pure disposition function for normal return and restart recovery. Reuse the graph's existing admission, retry, and recovery policy functions rather than introducing another workflow framework. The legacy callback contract can remain a separate adapter.

   Runtime ownership also spans the executor's running-task dictionary, active-call set, cleanup-task dictionary, and shared process registry. Some distinctions are necessary: a runner call may have exited while its owner task is still cleaning up. Represent those relationships in one execution handle owned by the process registry, with operations such as request stop, join, and obtain quiescence evidence. Keep the run-driver handle separate because it owns a different resource.

   Recovery and completion should consume that narrow ownership contract instead of consulting several containers. Avoid broadening the owned-resource guarantee while refactoring. The current scope covers runner-owned resources; it is not a guarantee about arbitrary detached processes. Sources: [executor ownership](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:2309), [process registry](/Users/peter/code/task-world/src/orchestrator/graph_runtime/process_ownership.py:161).

6. **Split large classes along decision and resource boundaries.**

   The following inventory distinguishes policy concentration from schema or forwarding volume. Counts are AST class spans and directly declared methods.

   | Class | Lines / methods | What contributes to its size | Useful boundary |
   | --- | ---: | --- | --- |
   | `WorkflowService` | 4,959 / 112 | Lifecycle, task progression, submission, fan-out, clarification, human approval, recovery, Git operations, persistence | Separate owned use cases and a thin compatibility facade; remove graph dependence on legacy task mutation |
   | `GraphDispatchExecutor` | 2,586 / 65 | Launch, process ownership, callbacks, health, filesystem boundaries, close, completion, recovery, command retries | Execution handle, workspace operations, submission coordinator, pure return/recovery policy |
   | `AgentRunnerExecutor` | 1,894 / 38 | Legacy setup, task selection, fan-out, verification, recovery, monitoring | Keep behind the legacy execution adapter; extract fan-out and workspace preparation by contract |
   | `GraphEventStore` | 1,698 / 59 | Event append, checkpoints, maintained views, evidence queries, rebuild and maintenance | Canonical event repository, checkpoint store, read repositories, explicit maintenance |
   | `SignalConsumer` | 1,524 / 33 | Queue delivery, lifecycle application, driver ownership, liveness observation, retry and quiescence | Durable signal pump and injected run supervision; shared lifecycle policy |
   | `GraphRunDriver` | 909 / 20 | Validation, seeding, restart, scheduling, lifecycle bridging, finalization | Prepare a validated execution context, then a small drive loop |
   | `_GeneralSubmissionRuntimeAdapter` | 253 / 31 | Mostly forwarding, with some close-obligation logic | Move actual ownership with the operation; inject a few coherent services |

   Sources: [WorkflowService](/Users/peter/code/task-world/src/orchestrator/workflow/service.py:327), [dispatch](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:2269), [legacy executor](/Users/peter/code/task-world/src/orchestrator/runners/executor.py:168), [store](/Users/peter/code/task-world/src/orchestrator/graph_runtime/store.py:2353), [consumer](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py:189), [driver](/Users/peter/code/task-world/src/orchestrator/workflow/graph_driver.py:487), [adapter](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1851).

   Existing submission, completion, recovery, and snapshot collaborators are useful seams. Continue transferring ownership into them. Extracting a method while leaving the parent as the provider of dozens of callbacks reduces file size but preserves the same dependency structure. A collaborator should own its invariant and the dependencies needed to enforce it. Avoid replacing the constructor with a general service locator.

   Two large files deserve different treatment. `graph/models.py` is largely schema definition and should not be ranked by size alone. `graph/projections.py` is 6,856 lines and combines event validation, reduction, derived scheduling/task state, outcome queries, and presentation helpers. Move applicable query and presentation work into existing owners while preserving the permanent physical-storage boundary. Keep reduction deterministic and test replay equivalence; do not distribute projection mutation across arbitrary modules.

7. **Use Pydantic to remove structural conversion, while keeping policy explicit.**

   A concrete removable round trip appears in `RunnerRecoveryEffect.dispatch()`: it validates a `RunnerRecoveryRequestedPayload`, dumps it back to a dictionary, then checks strings, generation, paths, and recovery scope again. Retaining the typed model would make those fields directly usable. Keep checks that compare the request with current authority or filesystem reality. Source: [recovery payload conversion](/Users/peter/code/task-world/src/orchestrator/graph_runtime/runner_recovery.py:99).

   `run_model_to_domain()` manually assembles nested attempts, checklist items, steps, and run fields. Pydantic aliases, nested validation, and `from_attributes` can handle exact field mappings. Normalizing historical runner names, loading deferred ORM relationships, aggregating token usage, normalizing dates, and tolerating malformed historical telemetry are separate decisions. Keep those policies in explicit adapters. Do not blindly call `model_validate()` on an async ORM object and trigger lazy I/O. Source: [ORM conversion](/Users/peter/code/task-world/src/orchestrator/db/access/repositories.py:159).

   The store module also contains extensive byte-budget, pagination, truncation, and serialization code before `GraphEventStore`. It already uses Pydantic field metadata. Pydantic cannot decide which evidence to retain, how to paginate, or which omissions are safe. Isolate that read-presentation machinery from canonical append and checkpoint logic, and preserve existing bounded-read contracts. Prefer explicit paged query results for future endpoints over adding more recursive generic packing behavior. Source: [read contracts](/Users/peter/code/task-world/src/orchestrator/graph_runtime/store.py:252).

   Preserve distinct command, event, storage, and response models when they enforce different trust boundaries. Remove redundant representation changes within a boundary, not those deliberate distinctions. Carry typed objects internally and serialize at transport or persistence boundaries.

8. **Make the correctness argument executable.**

   Several state machines are appropriate here when their responsibilities are defined narrowly:

   | State or fact | Authority | Permitted relationship |
   | --- | --- | --- |
   | Operator intent | Durable signal/request record | Requests a transition; does not assert applied completion |
   | Applied run lifecycle | Lifecycle policy for the selected execution mode | Admits or withdraws work |
   | Node progress | Graph command kernel | Records dependency and output progress |
   | Lease | Graph kernel | Identifies the current execution's authority and generation |
   | Execution attempt | Graph kernel | Tracks submission, evidence, finalization, recovery |
   | Process/task ownership | Runtime execution handle | Supplies observations and enforces physical exclusivity |
   | Effect delivery | Outbox | Records delivery attempts; does not establish semantic success |
   | Product status and available actions | Read projection | Explains the above facts; grants no authority |

   The cross-owner contracts should be short enough to review directly. For example: a staged attempt cannot author new mutations; an exact receipt retry is read-only; successful finalization requires matching staged content and a completion witness; workspace transfer requires the previous owner to have stopped; a stop request prevents new admission; outbox delivery alone cannot complete an attempt; changing telemetry cannot change permissions or extend a completion deadline.

   Express these as pure predicates and command tests, then exercise their interactions with generated command sequences and deterministic crash barriers. Explore reachable states rather than the full Cartesian product of enum values. Include the normal completion path, rejection followed by retry, pause during staging, duplicate close delivery, restart between each durable commit, and finalization failure. Run the same disposition policy against equivalent normal-return and restart facts and require the same durable outcome.

   Preserve the existing strengths: immutable grouped projections, generation fencing, relationship validation at event acceptance, receipt identity, the transactional graph outbox, bounded reads, and real Git/SQLite/process qualification. UI request tests should continue to use the exact serialized body against the backend. Large test counts cannot substitute for a named invariant and its owning boundary.

An incremental order with observable completion criteria follows. Each slice should delete an old decision or representation path as it adopts the replacement.

| Order | Slice | Completion criterion |
| --- | --- | --- |
| 1 | Inventory lifecycle producers and specify signal acceptance versus physical completion | One owner per transition; current commit boundaries documented and crash cases named |
| 2 | Repair transaction ownership for one lifecycle path, then extend it | Durable acceptance and required effects commit together; restart finishes or blocks explicitly |
| 3 | Replace reopen marker and consolidate graph/product lifecycle readback | Reopen survives restart without diagnostic-string control; existing reopen/clarification cases pass |
| 4 | Introduce typed execution evidence and shared disposition policy | Required evidence is represented by the type; equivalent live/restart inputs choose the same outcome |
| 5 | Consolidate execution resource ownership and shrink dispatch | Completion and recovery use one ownership interface; cancellation and delayed-writer proofs pass |
| 6 | Extract legacy use cases and persistence/read responsibilities | Extracted collaborators own invariants; old mutation entry points and forwarding glue are removed |
| 7 | Remove redundant conversion and retire proven-unused compatibility paths | Wire compatibility, replay, bounded reads, and performance remain verified |

This sequence preserves the graph and legacy execution modes. A wholesale conversion of existing routines would combine a semantic migration with the architecture work and make regressions harder to localize. Shared infrastructure can be reused through explicit ports while each mode retains its domain policy.

Validation performed for this review:

- AST inventory of backend class sizes and methods; targeted source tracing of lifecycle, transactions, submission, recovery, process ownership, reducers, schemas, and ORM/read-model conversion.
- In-memory representation probes: a minimally populated finalized attempt validates, and `UpdateRunStatusCommand` accepts a DRAFT-to-COMPLETED pair. These establish limits of the representations, not end-to-end acceptance defects.
- `UV_CACHE_DIR=/private/tmp/task-world-architecture-uv uv run --no-sync pytest -n 0 tests/unit/test_graph_runner_boundary_commands.py tests/unit/test_graph_commands.py tests/unit/test_general_submission_coordinator.py -q --tb=short`: **356 passed**.
- Five selected real integration cases in `tests/integration/test_graph_run_driver.py`, with `--run-slow -n 0`: operator reopen, stranded-active recovery, marker consumption, recover-then-resume, and clarification isolation: **5 passed, 29 deselected**.

The passing reopen cases confirm that the existing bridge handles those scenarios. The recommendation addresses the amount of coordinated state required to maintain that behavior. No full test gate, live server run, or paid model execution was performed for this read-only architecture assessment.
