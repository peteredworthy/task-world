# S2 — instruction retention and deliberate compact reads

Completed in `/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world`, preserving the earlier uncommitted work. No commit, live database, migration, model transport, or shared documentation/export edits were performed.

## Owning boundary and change

`graph/payload_registry.py` owns compact event-field retention. The reliable-plan compiler already emitted `node_created.implementation_notes`, canonical SQLite events already stored it, and the worker contract renderer already consumed it. Projection retention omitted it. The projection and node-detail modes now keep that field; light and summary explicitly discard it because those modes do not construct execution contracts.

Every one of the 62 canonical event specs declares a disjoint, exhaustive keep/discard disposition for every serialized payload field in each of the four modes. Validation rejects unknown discarded fields, overlapping decisions, and undecided fields. Optional-field additions can no longer silently inherit an exclusion. Former dynamically added required-neutral/replay-reference keep fields are written as literal keep decisions, retaining their prior behavior. Existing exclusions are literal reviewed snapshots, never a runtime `model_fields - retained` complement. The narrow codemod preserved each existing effective keep set and added only instruction retention in projection and node-detail.

Intentional omissions remain: 113 projection, 336 light, 241 summary and 380 node-detail event/field occurrences. The projection count fell from 114 to 113 because of the repaired instruction field; it is not a defect count. Compact callback bodies and prior results remain excluded from light/node-detail, and those outbox modes remain empty. Large unrelated payloads were not retained wholesale.

The existing checkpoint source fingerprint already hashes `payload_registry.py`. No checkpoint schema bump is necessary: an old registry fingerprint makes its disposable checkpoint unavailable, and the real event store reconstructs it from canonical events.

## Product-path acceptance proof

`tests/integration/test_graph_implementation_notes_retention.py` is marked `graph_qualification`. Its one joined scenario uses real disposable file-backed SQLite, the existing ordered accepted decision-plan fixture, the production `compile_batch_decision`, and `GraphController.handle_command("submit_patch")` with the complete compiler-generated macro. The result contains `graph_patch_accepted`; this fixes the earlier analysis probe's limitation, where an incomplete single-node proposal lacked its accepted plan artifact.

The scenario proves the exact text `Use the existing parser; preserve its escaped delimiters.` in:

1. The compiler-created effectful worker and controller-accepted canonical SQLite `node_created` event.
2. The controller-produced checkpoint consumed in a fresh session.
3. A cold projection rebuild after deleting only the disposable checkpoint in the temporary test database.
4. A rebuild from an otherwise codec-valid old checkpoint that omits the instructions and carries a stale source fingerprint. The test validates the old checkpoint before making its fingerprint stale, so failure is specifically source invalidation rather than malformed cache state.
5. The repaired checkpoint reloaded in another fresh session, with no replay tail.
6. Production `render_graph_node_prompt` for each read path, exactly once.
7. A real scheduler-produced worker `agent_dispatch` outbox item, `assemble_graph_dispatch_context` reading durable lease/node/Agent facts, and `GraphDispatchExecutor`'s final runner execution prompt, exactly once.

The existing decision fixture omits cache authority on three non-compiled test nodes. The scenario supplies their existing root authority hash so its checkpoints satisfy the production all-node carrier invariant; production policy is unchanged. Factory Agent records are seeded in the disposable database for the final real dispatch assembly. No runner or model is executed. This proves deterministic admission, persistence, checkpoint recovery and the actual prompt the executor would hand to a runner; it does not claim paid-model execution reliability.

## Red/green and checks

All commands ran with the shared worktree as explicit `workdir`, `UV_CACHE_DIR=/private/tmp/task-world-uv-cache`, and `PYTHONPATH=$PWD/src:$PWD`. Python/tool commands used `uv run --no-sync --offline`. Tests remained foreground commands. No mocks or monkeypatching were used.

Baseline before production edits:

```bash
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline pytest -n 0 tests/unit/test_graph_payload_field_allowlists.py tests/unit/test_graph_projection_codec.py tests/integration/test_graph_event_store.py
```

Result: **63 passed** in 2.35 seconds. Pytest emitted an environment-only cache-write warning in the attached worktree; subsequent commands disable its optional result cache.

Corrected-behavior regressions before production edits:

```bash
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline pytest -p no:cacheprovider -n 0 tests/unit/test_graph_payload_retention_disposition.py tests/integration/test_graph_implementation_notes_retention.py
```

The three initial optional-field regressions each failed because adding the optional instruction field did **not** raise an undecided-field error. After fixing the test fixture's unrelated extra-envelope setup, the integration regression failed at `payload.get("implementation_notes") == notes`: the real accepted persisted worker returned `None`. The last dedicated red integration command reported **1 failed** in 0.78 seconds. Its earlier fixture iterations exposed and corrected the repository ban on parameterized integration tests and an extra `run_id` passed to a strict input-binding payload; those are not asserted as product defects. The final joined test checks its cold/cache recovery phases sequentially.

After implementation, the optional-field regression expanded across all four modes for three representative event types, plus disjoint/exhaustive and stale/overlap checks. Focused result: **34 passed** in 5.52 seconds. Final broader command after adding real worker prompt assembly:

```bash
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline pytest -p no:cacheprovider -n 0 tests/unit/test_graph_payload_field_allowlists.py tests/unit/test_graph_payload_retention_disposition.py tests/unit/test_graph_projection_codec.py tests/unit/test_graph_decisions.py tests/integration/test_graph_event_store.py tests/integration/test_graph_implementation_notes_retention.py
```

Result: **211 passed** in 7.49 seconds.

```bash
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline ruff check --no-cache src/orchestrator/graph/payload_registry.py tests/unit/test_graph_payload_retention_disposition.py tests/integration/test_graph_implementation_notes_retention.py
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline pyright src/orchestrator/graph/payload_registry.py tests/unit/test_graph_payload_retention_disposition.py tests/integration/test_graph_implementation_notes_retention.py
```

Results: **All checks passed**; **0 errors, 0 warnings, 0 informations**. Ruff's initial optional cache write was denied by the filesystem sandbox; rerunning with its supported `--no-cache` option performed the complete lint check successfully. Files were formatted with Ruff. Root owns the full default/qualification gates and independent acceptance validation.

## Files

- `src/orchestrator/graph/payload_registry.py`
- `tests/unit/test_graph_payload_retention_disposition.py`
- `tests/integration/test_graph_implementation_notes_retention.py`
- This evidence note.

No remaining S2 implementation gap identified. Full combined gates and fresh independent validation remain owned by the root task.
