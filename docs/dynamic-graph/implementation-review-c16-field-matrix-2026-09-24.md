# C16 compact replay reference audit

This matrix compares every canonical event payload field ending in `_id` or
`_ids` with the event's projection retention set. It distinguishes relationships
to earlier graph facts from forward, external, audit, and envelope identifiers.
Only prior graph relationships can be rejected at single-event append time.

| Event and fields | Target and ordering | Compact projection behavior | Validation |
| --- | --- | --- | --- |
| `agent_died.node_id` | Earlier graph node | Retained | Strict replay rejects unknown node. |
| `node_created.predecessor_node_ids`; `plan_region_marked_suspect.node_ids`, `region_node_ids` | Earlier graph nodes | Retained in projection and summary | Strict replay rejects unknown nodes. |
| `node_state_changed.completion_decision_record_id`, `join_result_record_id`; `runtime_retry_scheduled.health_evidence_record_id` | Earlier accepted records | Retained in projection and summary | Strict replay rejects unknown records. |
| `requirement_revision_recorded.previous_version_id` | Earlier requirement revision | Retained in projection and summary | Strict replay rejects an unknown version. `proposal_id` and `patch_id` are also retained as origin metadata. |
| `edge_created.patch_id`; `node_authority_changed.base_snapshot_candidate_id` | Patch origin and candidate snapshot selection | Retained; full and compact projection state agree | The patch is optional on seeded edges. A candidate snapshot may live outside `RecordStore`, so neither is treated as a prior record. |
| `file_state_accepted` and `output_record_accepted` file-state lineage: `cleanup_id` | Earlier `cleanup_requested` | Retained in projection and summary | Strict replay and real SQLite append reject an unknown cleanup request. A valid request followed by acceptance succeeds. |
| `cleanup_requested.file_state_record_id`; `cleanup_applied.file_state_record_id`, `superseding_record_id` | Earlier file-state records | Retained in projection and summary | Strict replay rejects missing IDs and IDs of other record kinds. |
| `file_state_accepted`, `file_state_rejected`, and `output_record_accepted`: `cleanup_applied_event_id`, `superseded_by_record_id` | A cleanup event and a later superseding record | Retained in projection and summary | No prior-record assertion: these can be added to the older record by `cleanup_applied` after it was accepted, and `superseded_by_record_id` points forward. Cleanup application itself checks its request and superseding record. |
| Same three file-state event types: `patch_bundle_id`, `tree_snapshot_id` | External patch bundle and snapshot identities | Retained in projection and summary | Canonical payload models validate their shape; no graph node or record target exists to check. |
| `cleanup_applied.new_snapshot_id` | Snapshot produced by cleanup | Retained in projection and summary | When supplied with `superseding_record_id`, strict replay requires it to equal that file-state record's snapshot ID. |
| `command_rejected.patch_id`, `proposed_by_node_id`; `run_lifecycle_changed.patch_id` | Rejected caller input or lifecycle cause | Omitted from projection; full event remains authoritative | A rejected command may contain an invalid proposer or patch ID, so requiring an earlier graph target would hide the rejection. |
| `plan_region_marked_suspect.region_id` | Free-form region label | Omitted from projection; node lists above are retained | No `region_id` registry establishes a prior target. |
| `gatekeeper_cost_recorded.model_id` | External model identifier | Omitted from projection | No graph target. |
| Payload `run_id` on appeal, decision, record, revision, and support events | Event envelope `run_id` | Omitted from projection | Envelope supplies the canonical run identity. |

Regression evidence: full/projection/summary replay parity for the retained
reference families; red-to-green dangling-reference reducer tests; real SQLite
`GraphEventStore.append_events` rejection without head advancement for an unknown
file-state cleanup request. The baseline four-file slice had 147 passing tests.
Checkpoint schema remains 22 because this pass changes retained event fields and
validation, not the serialized `GraphProjection` shape. The checkpoint source
fingerprint covers `projections.py` and `payload_registry.py`, invalidating old
disposable checkpoints after these changes.
