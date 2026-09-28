"""SQLAlchemy ORM models for persistent storage."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.db.orm.base import Base


class ReliablePlanQualificationModel(Base):
    """Opaque, single-use authorization derived from server-run qualification."""

    __tablename__ = "reliable_plan_qualifications"

    reference: Mapped[str] = mapped_column(String, primary_key=True)
    facts: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    consumed_by_run_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)


class RunModel(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    repo_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String, nullable=False, index=True)
    pause_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    execution_mode: Mapped[str] = mapped_column(String, nullable=False, default="graph")

    # Routine reference
    routine_id: Mapped[str | None] = mapped_column(String, nullable=True)
    routine_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    routine_source: Mapped[str | None] = mapped_column(String, nullable=True)
    routine_embedded: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Routine traceability (for project routines)
    routine_path: Mapped[str | None] = mapped_column(String, nullable=True)
    routine_commit: Mapped[str | None] = mapped_column(String, nullable=True)

    # Oversight parent/child orchestration
    parent_run_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("runs.id"), nullable=True, index=True
    )
    parent_task_id: Mapped[str | None] = mapped_column(String, nullable=True)
    parent_slice_id: Mapped[str | None] = mapped_column(String, nullable=True)
    oversight_state: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    # Runner configuration
    runner_type: Mapped[str | None] = mapped_column(String, nullable=True)
    runner_config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    verifier_model: Mapped[str | None] = mapped_column(String, nullable=True)

    # Worktree
    worktree_enabled: Mapped[bool] = mapped_column(Integer, default=1)  # SQLite has no bool
    worktree_path: Mapped[str | None] = mapped_column(String, nullable=True)
    delete_worktree_on_completion: Mapped[bool] = mapped_column(Integer, default=0)
    source_branch: Mapped[str | None] = mapped_column(String, nullable=True)
    source_branch_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    intended_seed_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    merge_strategy: Mapped[str | None] = mapped_column(String, nullable=True)

    # Config passed to routine
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    # Environment files
    env_file_specs: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    env_source_dir: Mapped[str | None] = mapped_column(String, nullable=True)

    # Runtime state
    current_step_index: Mapped[int] = mapped_column(Integer, default=0)
    transition_tracker: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, default=None
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    runner_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scheduled_resume_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Aggregate metrics
    total_duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    total_num_actions: Mapped[int] = mapped_column(Integer, default=0)

    # Per-model token usage breakdown (JSON array of ModelTokenUsage dicts)
    token_usage_by_model: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True, default=None
    )

    # Relationships
    steps: Mapped[list["StepModel"]] = relationship(
        "StepModel",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="StepModel.order_index",
    )


class GraphConflictResolutionJobModel(Base):
    """Durable auxiliary runner job for a paused graph run's merge conflicts."""

    __tablename__ = "graph_conflict_resolution_jobs"
    __table_args__ = (Index("idx_graph_conflict_jobs_status", "status", "created_at"),)

    job_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # SQLite permits multiple NULLs in a unique column. Clearing this on a
    # terminal result makes admission of a later job atomic across requests.
    active_run_id: Mapped[str | None] = mapped_column(String, unique=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    runner_type: Mapped[str] = mapped_column(String, nullable=False)
    runner_config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    conflict_files: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    runner_runtime_mode: Mapped[str | None] = mapped_column(String)
    runner_process_identity: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class StepModel(Base):
    __tablename__ = "steps"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    config_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False, default="")
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    completed: Mapped[bool] = mapped_column(Integer, default=0)

    # Human approval (stored as JSON)
    human_approval: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Conditional step fields
    skipped: Mapped[bool] = mapped_column(Integer, default=0)
    skip_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    condition: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Relationships
    run: Mapped["RunModel"] = relationship("RunModel", back_populates="steps")
    tasks: Mapped[list["TaskModel"]] = relationship(
        "TaskModel",
        back_populates="step",
        cascade="all, delete-orphan",
        order_by="TaskModel.order_index",
    )


class TaskModel(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    step_id: Mapped[str] = mapped_column(
        String, ForeignKey("steps.id", ondelete="CASCADE"), nullable=False
    )
    config_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False, default="")
    complexity: Mapped[str] = mapped_column(String, nullable=False, default="standard")
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", index=True)
    checklist: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    current_attempt: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    has_verification: Mapped[bool] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )

    # Pending action tracking
    pending_action_type: Mapped[str | None] = mapped_column(String, nullable=True)
    pending_clarification_id: Mapped[str | None] = mapped_column(String, nullable=True)

    # Fan-out fields
    parent_task_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("tasks.id"), nullable=True, default=None
    )
    fan_out_index: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    fan_out_input: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    fan_out_output: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    child_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)

    # Optimistic locking — incremented by SQLAlchemy on every UPDATE
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")

    __mapper_args__ = {"version_id_col": version}

    # Relationships
    step: Mapped["StepModel"] = relationship("StepModel", back_populates="tasks")
    attempts: Mapped[list["AttemptModel"]] = relationship(
        "AttemptModel",
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="AttemptModel.attempt_num",
    )


class AttemptModel(Base):
    __tablename__ = "attempts"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    task_id: Mapped[str] = mapped_column(
        String, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    attempt_num: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    builder_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    verifier_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    verifier_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    num_actions: Mapped[int] = mapped_column(Integer, default=0)
    grade_snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    auto_verify_results: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)

    # Runner snapshot
    runner_type: Mapped[str | None] = mapped_column(String, nullable=True)
    agent_model: Mapped[str | None] = mapped_column(String, nullable=True)
    agent_settings: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Agent output capture
    agent_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Git tracking - commit SHAs for builder/verifier handoff
    start_commit: Mapped[str | None] = mapped_column(String, nullable=True)
    end_commit: Mapped[str | None] = mapped_column(String, nullable=True)

    # Per-model token usage breakdown (JSON array of ModelTokenUsage dicts)
    token_usage_by_model: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True, default=None
    )

    # Structured action log (tool calls, text, metrics)
    action_log_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Relationships
    task: Mapped["TaskModel"] = relationship("TaskModel", back_populates="attempts")


class CostRecordModel(Base):
    __tablename__ = "cost_records"
    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "task_id",
            "attempt_num",
            "agent_runner_type",
            "phase",
            name="uq_cost_records_execution",
        ),
        Index("idx_cost_records_run", "run_id"),
        Index("idx_cost_records_mode", "agent_runner_type", "mode_tag"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[str] = mapped_column(
        String, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    attempt_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("attempts.id", ondelete="SET NULL"), nullable=True
    )
    attempt_num: Mapped[int] = mapped_column(Integer, nullable=False)
    agent_runner_type: Mapped[str] = mapped_column(String, nullable=False)
    phase: Mapped[str] = mapped_column(String, nullable=False)
    mode_tag: Mapped[str] = mapped_column(String, nullable=False, default="default")
    model_name: Mapped[str] = mapped_column(String, nullable=False, default="unknown")
    gen_ai_usage_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gen_ai_usage_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gen_ai_usage_cache_read_input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    gen_ai_usage_cache_creation_input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    wall_time_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    token_usage_by_model: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class InteractionLogArtifactModel(Base):
    __tablename__ = "interaction_log_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "task_id",
            "attempt_num",
            "agent_runner_type",
            "phase",
            name="uq_interaction_log_artifacts_execution",
        ),
        Index("idx_interaction_log_artifacts_run", "run_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    cost_record_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("cost_records.id", ondelete="SET NULL"), nullable=True
    )
    run_id: Mapped[str] = mapped_column(
        String, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[str] = mapped_column(
        String, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    attempt_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("attempts.id", ondelete="SET NULL"), nullable=True
    )
    attempt_num: Mapped[int] = mapped_column(Integer, nullable=False)
    agent_runner_type: Mapped[str] = mapped_column(String, nullable=False)
    phase: Mapped[str] = mapped_column(String, nullable=False)
    artifact_kind: Mapped[str] = mapped_column(
        String, nullable=False, default="agent_interaction_log"
    )
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    output_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    action_log_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class EventV2Model(Base):
    """Authoritative append-only workflow event row.

    ``position`` is the durable global ordering key. ``version`` is the
    per-aggregate event sequence, not a SQLAlchemy optimistic-lock column. The
    proof path uses ``(aggregate_id, version)`` as its stable retry/import
    duplicate-detection identity.
    """

    __tablename__ = "events_v2"
    __table_args__ = (
        UniqueConstraint("aggregate_id", "version", name="uq_events_v2_aggregate_version"),
        Index("idx_events_v2_aggregate", "aggregate_id", "position"),
        Index("idx_events_v2_type", "event_type", "position"),
    )

    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    aggregate_id: Mapped[str] = mapped_column(String, nullable=False)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)  # JSON string
    timestamp: Mapped[str] = mapped_column(String, nullable=False)  # ISO 8601
    version: Mapped[int] = mapped_column(Integer, nullable=False)


class GraphEventSummaryModel(Base):
    """Disposable bounded graph event row derived losslessly from events_v2.

    ``payload`` carries its graph-read-contract revision and truncation digest;
    those format facts deliberately require no additional schema columns.
    """

    __tablename__ = "graph_event_summaries"
    __table_args__ = (
        Index("idx_graph_event_summaries_run_position", "run_id", "position"),
        Index("idx_graph_event_summaries_run_type", "run_id", "event_type", "position"),
    )

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String, nullable=False)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    timestamp: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class GraphArtifactReferenceModel(Base):
    """Durable authorization facts for graph-owned CAS artifacts.

    Graph events remain the canonical provenance record, but serving an
    artifact range must not inspect their JSON payloads.  This narrow index is
    written in the same transaction as accepted output records and keeps the
    exact reference needed to resolve one ``(run_id, content_hash)`` request.
    """

    __tablename__ = "graph_artifact_references"
    __table_args__ = (Index("idx_graph_artifact_references_run_hash", "run_id", "content_hash"),)

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    content_hash: Mapped[str] = mapped_column(String, primary_key=True)
    artifact_id: Mapped[str] = mapped_column(String, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    media_type: Mapped[str] = mapped_column(String, nullable=False)
    encoding: Mapped[str | None] = mapped_column(String, nullable=True)
    storage_uri: Mapped[str] = mapped_column(String, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class GraphProjectionSnapshotModel(Base):
    """Disposable bounded latest graph projection snapshot derived from events_v2.

    Collection page metadata and the JSON format revision live in ``decisions``.
    """

    __tablename__ = "graph_projection_snapshots"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    run_state: Mapped[str | None] = mapped_column(String, nullable=True)
    node_states: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    task_states: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    leases: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    ready_nodes: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    scheduler: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    lease_view: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    decisions: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class GraphProjectionCheckpointModel(Base):
    """Disposable complete runtime projection checkpoint derived from events_v2.

    This owner is intentionally separate from the bounded public projection
    snapshot and from the generic projector registry checkpoint.  The complete
    codec envelope is never response-packed; duplicated metadata lets readers
    reject stale or internally inconsistent cache rows before using them.
    """

    __tablename__ = "graph_projection_checkpoints"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    projection_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    terminal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    envelope: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class GraphArchivalViewCheckpointModel(Base):
    """Position through which every archival graph view has been materialized."""

    __tablename__ = "graph_archival_view_checkpoints"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    target_position: Mapped[int | None] = mapped_column(Integer, nullable=True)


class GraphTopologyViewEntryModel(Base):
    """One exact, page-addressable topology entry derived from the graph projection."""

    __tablename__ = "graph_topology_view_entries"
    __table_args__ = (Index("idx_graph_topology_view_entries_run_sequence", "run_id", "sequence"),)

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry_kind: Mapped[str] = mapped_column(String, nullable=False)
    entry_id: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    payload_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class GraphFinalBlockerViewEntryModel(Base):
    """One exact final-invariant blocker derived from the graph projection."""

    __tablename__ = "graph_final_blocker_view_entries"
    __table_args__ = (
        Index("idx_graph_final_blocker_view_entries_run_sequence", "run_id", "sequence"),
        Index(
            "idx_graph_final_blocker_view_entries_run_region_sequence",
            "run_id",
            "task_region_id",
            "sequence",
        ),
    )

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_region_id: Mapped[str | None] = mapped_column(String, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    payload_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class GraphRegionViewEntryModel(Base):
    """One exact task-region view row derived from the graph projection."""

    __tablename__ = "graph_region_view_entries"
    __table_args__ = (
        Index("idx_graph_region_view_entries_run_sequence", "run_id", "sequence"),
        Index("idx_graph_region_view_entries_run_region", "run_id", "task_region_id"),
    )

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_region_id: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    payload_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class GraphNodeDetailSummaryModel(Base):
    """Disposable bounded graph node-detail row derived from events_v2.

    Per-list totals and revision metadata live in reserved ``prompt_summary`` JSON.
    """

    # This read model is disposable and rebuilt from ``events_v2``.  Keep the
    # pre-semantic-contract table inert: ``init_db`` deliberately does not
    # alter existing SQLite tables, so reusing its name would leave current
    # ORM reads pointed at a row shape that lacks the fields below.
    __tablename__ = "graph_node_detail_summaries_v2"
    __table_args__ = (
        Index("idx_graph_node_detail_summaries_v2_run", "run_id"),
        Index("idx_graph_node_detail_summaries_v2_run_position", "run_id", "position"),
    )

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    node_id: Mapped[str] = mapped_column(String, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str | None] = mapped_column(String, nullable=True)
    role: Mapped[str | None] = mapped_column(String, nullable=True)
    state: Mapped[str | None] = mapped_column(String, nullable=True)
    task_region_id: Mapped[str | None] = mapped_column(String, nullable=True)
    semantic_contract: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    readiness_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    usage_summary: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    snapshot_authority: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    input_ports: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    output_records: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    file_state_records: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    leases: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    active_lease: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    callback_history: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    events: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    prompt_summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class GraphNodeDetailSummaryCheckpointModel(Base):
    """Disposable node-detail summary rebuild checkpoint derived from events_v2."""

    __tablename__ = "graph_node_detail_summary_checkpoints_v2"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class GraphNodeDetailCollectionFactModel(Base):
    """Normalized durable fact backing compact node-detail collections.

    Summary rows retain only their public prefix. These keyed, individually
    bounded facts support scalar counts and capped keyset prefix reads without
    trusting a previously trimmed summary row.
    """

    __tablename__ = "graph_node_detail_collection_facts"
    __table_args__ = (
        Index(
            "idx_graph_node_detail_collection_facts_keyset",
            "run_id",
            "node_id",
            "collection_name",
            "item_key",
        ),
        Index(
            "idx_graph_node_detail_collection_facts_lookup",
            "run_id",
            "collection_name",
            "item_key",
        ),
    )

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    node_id: Mapped[str] = mapped_column(String, primary_key=True)
    collection_name: Mapped[str] = mapped_column(String, primary_key=True)
    item_key: Mapped[str] = mapped_column(String, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    payload_bytes: Mapped[int] = mapped_column(Integer, nullable=False)


class GraphOutboxModel(Base):
    """Transactional side-effect intent emitted from accepted graph events."""

    __tablename__ = "graph_outbox"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_graph_outbox_event_id"),
        Index("idx_graph_outbox_status_id", "status", "outbox_id"),
        Index("idx_graph_outbox_status_next_attempt_id", "status", "next_attempt_at", "outbox_id"),
        Index("idx_graph_outbox_run", "run_id", "outbox_id"),
    )

    outbox_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String, nullable=False)
    run_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class GraphRuntimeSupervisionModel(Base):
    """Durable graph-driver liveness observation owned by reconciliation."""

    __tablename__ = "graph_runtime_supervision"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    observed_position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    progress_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    last_progress_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_reconciled_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    no_progress_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    driver_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    driver_state: Mapped[str] = mapped_column(String, nullable=False, default="absent")
    last_action: Mapped[str] = mapped_column(String, nullable=False, default="observed")
    stalled_execution_id: Mapped[str | None] = mapped_column(String, nullable=True)
    stall_deadline_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    staged_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    witnessed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    finalized_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_lease_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expired_lease_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    disposition_counts: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False, default=dict)
    root_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class GraphSubmissionGateAuditModel(Base):
    """Immutable, bounded gate provenance for baseline and submission attempts."""

    __tablename__ = "graph_submission_gate_audits"
    __table_args__ = (
        Index(
            "idx_graph_submission_gate_audits_execution_id",
            "run_id",
            "execution_id",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(String, nullable=False)
    node_id: Mapped[str] = mapped_column(String, nullable=False)
    execution_id: Mapped[str] = mapped_column(String, nullable=False)
    phase: Mapped[str] = mapped_column(String, nullable=False)
    base_snapshot_id: Mapped[str] = mapped_column(String, nullable=False)
    base_tree_sha: Mapped[str] = mapped_column(String, nullable=False)
    candidate_tree_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    failure_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    report: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ProjectionCheckpointModel(Base):
    __tablename__ = "projection_checkpoints"

    projector_name: Mapped[str] = mapped_column(String, primary_key=True)
    last_position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)  # ISO 8601


class ClarificationRequestModel(Base):
    __tablename__ = "clarification_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    attempt_num: Mapped[int] = mapped_column(Integer, nullable=False)
    questions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Relationships
    run: Mapped["RunModel"] = relationship("RunModel")
    response: Mapped["ClarificationResponseModel | None"] = relationship(
        "ClarificationResponseModel",
        back_populates="request",
        uselist=False,
    )


class AgentRunnerModelProfileDefaultModel(Base):
    __tablename__ = "agent_runner_model_profile_defaults"
    __table_args__ = (
        UniqueConstraint("runner_type", "profile", name="uq_agent_runner_model_profile"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    runner_type: Mapped[str] = mapped_column(String, nullable=False)
    profile: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)


class RoutineMetaModel(Base):
    """Stores user-managed metadata for routines (e.g. archive status).

    Routines are discovered from YAML files and have no primary DB record.
    This table stores supplementary metadata keyed by (routine_id, source).
    """

    __tablename__ = "routine_meta"
    __table_args__ = (UniqueConstraint("routine_id", "source", name="uq_routine_meta_id_source"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    routine_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String, nullable=False)
    is_archived: Mapped[bool] = mapped_column(Integer, default=0, nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ClarificationResponseModel(Base):
    __tablename__ = "clarification_responses"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    request_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("clarification_requests.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    answers: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    responded_by: Mapped[str] = mapped_column(String, nullable=False)
    responded_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    # Relationships
    request: Mapped["ClarificationRequestModel"] = relationship(
        "ClarificationRequestModel", back_populates="response"
    )
