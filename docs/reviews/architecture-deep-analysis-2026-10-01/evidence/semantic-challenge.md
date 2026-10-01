# Semantic batch policy challenge

## Findings

**OBSERVED:** `accepted_declared_batch_ids` scans every projected accepted `SemanticArtifactRecord` with inline `content`, reads a top-level `batches` sequence, and collects strings or mapping values under `batch_id`/`id`. It does not bind the meaning of `batches` to a semantic role or schema identity. `semantic_final_gate_blockers` independently scans accepted inline artifacts, also without role/schema scope, but recognizes only `batch_id`. Both functions ignore `artifact_validation.validated_json` when an accepted record uses `artifact_ref` and has `content is None`.

**OBSERVED:** The validation boundary requires a declared schema and matching semantic role, then validates inline content or controller-resolved referenced content against the schema. Declaration roles are unconstrained nonempty strings and schemas can define a `batches` property. Thus schema validation does not prevent another declared role from carrying that field. The dispatch-generated authored output path stores validated content inline; the controller callback path supports and validates referenced semantic artifacts.

**DERIVED:** The first scan is called during reliable-plan semantic patch validation, so a different accepted role can make an unrelated ordinary write fail as an invalid declared-batch write. Its referenced artifact equivalent passes callback acceptance but is invisible to the scan, changing the patch decision. This is a real runtime/controller path, while the probe does not establish HTTP transport, managed runner behavior, or a full routine completion.

## Independent probe execution

Command, from the supplied worktree:

```text
uv run python docs/reviews/architecture-deep-analysis-2026-10-01/evidence/semantic_policy_probe.py
```

Exit code: `0`.

The execution used disposable SQLite databases, a real filesystem artifact store, `GraphController` callback acceptance, a fresh controller for projection readback, classification through `classify_write_worker_semantics`, and patch admission through `submit_patch`.

Observed cases:

- `plan-inline`: callback accepted; scan returned `batch-1`; unrelated write classified `invalid_declared_batch_write`; patch rejected with “implementation against a declared batch plan must use effectful_batch semantics”.
- `unrelated-artifact` (`benchmark_observations`): same callback acceptance and patch rejection for the same batch content. The before/after classification changed from `general_write` to `invalid_declared_batch_write`.
- `unrelated-control` (`benchmark_observations`, no `batches`): scan remained empty and the unrelated patch was accepted.
- `plan-reference`: callback accepted and controller validation evidence was present, but scan returned no batch IDs; the unrelated patch was accepted.
- `id-alias`: the applicability scan collected `batch-1` from an `id` key and rejected the unrelated patch.

## Probe limits and counterevidence

The probe manually extends the compiled worker output declaration before seeding and supplies a callback payload; it does not exercise a model, managed runner, HTTP route, or full end-to-end completion. It proves the policy behavior after real controller acceptance, not that every current routine emits such records. The current dispatch-authored semantic output path is inline. No final-gate counterexample is included in this probe; the separate final-gate scan is established by source inspection only here. The `id` case proves the applicability scan's alias behavior, not the final-gate scan's alias behavior.

Plan replacement records can carry `supersedes_record_id` while remaining accepted. The scans ignore that lineage field, but available replacement constructors and tests preserve existing batch entries. This evidence does not establish that supersession is meant to remove an earlier batch ID or justify calling that behavior a defect.

## Source anchors

- `src/orchestrator/graph/semantic_applicability.py:144` — global inline batch scan.
- `src/orchestrator/graph/commands/final_gate_policy.py:27` — duplicate global scan with `batch_id` only.
- `src/orchestrator/graph/semantic_artifacts.py:31` — role/schema validation and referenced validated JSON handling.
- `src/orchestrator/graph/models.py:734` — declaration semantic role is any nonempty string.
- `src/orchestrator/graph_runtime/controller.py:540` — controller resolves referenced semantic artifact JSON.
- `src/orchestrator/graph_runtime/dispatch.py:816` — authored inline semantic artifact is emitted as accepted after schema validation.
- `src/orchestrator/graph/patch_validator.py:541` — reliable-plan semantic-stage validation call site.
- `src/orchestrator/graph/commands/records.py:131` — final-gate blocker call site.
