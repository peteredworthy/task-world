"""Immutable evidence from one complete native amendment lifecycle qualification."""

from pydantic import BaseModel, ConfigDict


class DeliveredPhaseItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    event_id: str
    kind: str
    attempts: int


class OwnedPhaseProof(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    node_id: str
    execution_id: str
    graph_position: int
    seconds: float
    delivered: tuple[DeliveredPhaseItem, ...]
    undelivered_rows: int


class CommittedOutputProof(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str
    content: bytes
    git_blob: str


class OrdinaryNativeAmendmentProof(BaseModel):
    """Completed, drained and replayed evidence; no live resources or mutable state."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    evidence_id: str
    run_state: str
    commit_sha: str
    outputs: tuple[CommittedOutputProof, ...]
    phases: tuple[OwnedPhaseProof, ...]
    file_state_count: int
    corrective_inspected_paths: tuple[str, ...]
    candidate_repository_removed: bool
    corrective_replay_statuses: tuple[str, ...]
