"""Durable frozen-case authority and batch admission, independent of runner output.

Tagged evaluation facts reuse the opaque-grant table; they are never regular
reliable-plan qualifications. The five single-use case grants compose the
reviewed batch ceilings, and canonical events provide aggregate readback.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
import io
import json
from pathlib import Path
import secrets
from hashlib import sha256
import subprocess
from typing import Any, Literal, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_serializer,
    model_validator,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import (
    EventV2Model,
    ReliablePlanQualificationModel,
    ReliablePlanQualificationRepository,
    RunModel,
    ReliablePlanQualificationReferenceError,
)
from orchestrator.git import git_command
from orchestrator.graph import (
    ReliablePlanQualificationAuthorityFacts,
    canonical_decision_v1_model_evaluation_manifest,
    canonical_decision_v1_reliable_plan_scenario_manifest,
)
from orchestrator.config import (
    DEFAULT_BUILDER_AGENT_ID,
    DEFAULT_PLANNER_AGENT_ID,
    DEFAULT_VERIFIER_AGENT_ID,
)
from orchestrator.runners import AgentNotFoundError, AgentService
from orchestrator.graph_runtime.evaluation_fixtures import (
    EvaluationCaseId,
    evaluation_case_config,
    evaluation_hash,
    evaluation_oracle_sha256,
    frozen_evaluation_card,
    frozen_evaluation_fixture,
)
from orchestrator.graph_runtime.evaluation_oracle import EvaluationOracleVerdict


EVALUATION_AUTHORIZATION_KEY = "_reliable_plan_evaluation"


class EvaluationAdmissionError(ValueError):
    """A frozen evaluation cannot safely be admitted or reported."""

    def __init__(self, message: str, *, cause: str = "evaluation_binding_invalid") -> None:
        super().__init__(message)
        self.cause = cause


class EvaluationCaseSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    case_id: EvaluationCaseId
    repo_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    branch: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}$")

    @model_validator(mode="after")
    def _safe_branch(self) -> Self:
        if ".." in self.branch or "//" in self.branch or self.branch.endswith(("/", ".lock")):
            raise ValueError("branch must be a safe Git reference")
        return self


class EvaluationCaseAuthority(EvaluationCaseSource):
    reference: str = Field(pattern=r"^rpe_case_[A-Za-z0-9_-]{32,128}$")
    repository_path: str
    source_tree: str = Field(pattern=r"^[0-9a-f]{40,64}$")
    fixture_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    routine_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    config_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class EvaluationBatchAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["model-evaluation-batch-v2"] = "model-evaluation-batch-v2"
    reference: str = Field(pattern=r"^rpe_batch_[A-Za-z0-9_-]{32,128}$")
    issued_at: datetime
    deadline_at: datetime
    card_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    oracle_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    agent_instruction_sha256: dict[str, str]
    cases: tuple[EvaluationCaseAuthority, ...]

    @model_validator(mode="after")
    def _fixed_batch(self) -> Self:
        if set(self.agent_instruction_sha256) != {
            DEFAULT_PLANNER_AGENT_ID,
            DEFAULT_BUILDER_AGENT_ID,
            DEFAULT_VERIFIER_AGENT_ID,
        }:
            raise ValueError(
                "evaluation batch must bind all three default Agent instruction identities"
            )
        expected = {
            "single-batch",
            "dependent-batches",
            "correction",
            "plan-amendment",
            "verifier-negative",
        }
        if len(self.cases) != 5 or {case.case_id for case in self.cases} != expected:
            raise ValueError("evaluation batch requires the fixed five distinct cases")
        if tuple(case.case_id for case in self.cases) != tuple(
            case.case_id for case in canonical_decision_v1_model_evaluation_manifest().cases
        ):
            raise ValueError("evaluation batch cases must retain the canonical card order")
        if len({case.reference for case in self.cases}) != 5:
            raise ValueError("evaluation case references must be distinct")
        if self.issued_at.tzinfo is None or self.deadline_at.tzinfo is None:
            raise ValueError("evaluation authority timestamps must include a timezone")
        if self.deadline_at - self.issued_at != timedelta(seconds=14400):
            raise ValueError("evaluation batch deadline must be exactly four hours after issue")
        return self


class EvaluationCaseGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["model-evaluation-case-v1"] = "model-evaluation-case-v1"
    batch_reference: str
    batch_sha256: str
    case: EvaluationCaseAuthority


class EvaluationRunBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reference: str
    batch_reference: str
    case_id: EvaluationCaseId
    authority_sha256: str


class EvaluationRunAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    batch_reference: str
    case_id: EvaluationCaseId
    batch_deadline_at: datetime
    batch_runner_starts: int = Field(ge=0)
    batch_rejected_answers: int = Field(ge=0)
    batch_run_ids: tuple[str, ...]


class EvaluationPreparedAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["model-evaluation-prepared-v1"] = "model-evaluation-prepared-v1"
    run_id: str
    worktree_path: str
    metadata_sha256: dict[str, str]


class EvaluationRecordedVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["model-evaluation-case-verdict-v1"] = "model-evaluation-case-verdict-v1"
    batch_reference: str
    batch_sha256: str
    case_reference: str
    run_id: str
    case_id: EvaluationCaseId
    graph_position: int = Field(ge=0)
    runtime_observation_position: int | None = Field(default=None, ge=0)
    accepted_tree_sha: str | None
    fixture_sha256: str
    card_sha256: str
    oracle_sha256: str
    recorded_at: datetime
    verdict: EvaluationOracleVerdict

    @model_validator(mode="after")
    def _validate_observation_boundary(self) -> Self:
        if (
            "runtime_observation_position" in self.model_fields_set
            and self.runtime_observation_position is None
        ):
            raise ValueError("runtime observation position cannot be null")
        return self

    @model_serializer(mode="wrap")
    def _serialize_receipt(self, handler: Any) -> dict[str, Any]:
        result = cast(dict[str, Any], handler(self))
        if "runtime_observation_position" not in self.model_fields_set:
            result.pop("runtime_observation_position", None)
        return result


class EvaluationBatchStop(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["model-evaluation-batch-stop-v1"] = "model-evaluation-batch-stop-v1"
    batch_reference: str
    case_reference: str
    run_id: str
    verdict_sha256: str
    reason: str
    stopped_at: datetime


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _agent_instruction_hashes(session: AsyncSession) -> dict[str, str]:
    service = AgentService(session)
    hashes: dict[str, str] = {}
    for agent_id in (DEFAULT_PLANNER_AGENT_ID, DEFAULT_BUILDER_AGENT_ID, DEFAULT_VERIFIER_AGENT_ID):
        try:
            agent = await service.get_agent(agent_id)
        except AgentNotFoundError as exc:
            raise EvaluationAdmissionError(
                "frozen evaluation Agent instructions are missing: " + agent_id
            ) from exc
        hashes[agent_id] = evaluation_hash(
            {
                "agent_id": agent_id,
                "system_prompt": agent.system_prompt,
                "model_profile": agent.model_profile.value,
            }
        )
    return hashes


def _git(path: Path, *args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(
        git_command(path, *args), input=stdin, capture_output=True, close_fds=False, check=False
    )
    if result.returncode:
        raise EvaluationAdmissionError(
            "cannot inspect evaluation Git input: "
            + result.stderr.decode(errors="replace").strip(),
            cause="evaluation_source_invalid",
        )
    return result.stdout


def _read_git_objects(repository: Path, names: Sequence[str]) -> list[tuple[str, bytes] | None]:
    """Read each named object's ID and content in one Git process; None if it is missing."""
    replies = io.BytesIO(
        _git(repository, "cat-file", "--batch", stdin="".join(f"{n}\n" for n in names).encode())
    )
    objects: list[tuple[str, bytes] | None] = []
    for _ in names:
        header = replies.readline().split()
        if len(header) != 3 or not header[2].isdigit():
            objects.append(None)
            continue
        objects.append((header[0].decode(), replies.read(int(header[2]))))
        replies.readline()
    return objects


def inspect_frozen_evaluation_source(
    repository: Path,
    case_id: EvaluationCaseId,
    branch: str,
) -> str:
    """Require an exact committed, clean source tree without candidate-controlled checks."""
    if repository.is_symlink() or not repository.is_dir() or (repository / ".git").is_symlink():
        raise EvaluationAdmissionError("evaluation repository must be a real directory")
    fixture = frozen_evaluation_fixture(case_id)
    expected = {file.path: file for file in fixture.files}
    root, *found = _read_git_objects(
        repository, [f"{branch}^{{tree}}", *(f"{branch}:{path}" for path in expected)]
    )
    if root is None:
        # Ask for the branch alone, so that the refusal carries Git's reason.
        _git(repository, "rev-parse", "--verify", f"{branch}^{{tree}}")
        raise EvaluationAdmissionError("evaluation source branch changed during its inspection")
    tree = root[0]
    blobs = dict(zip(expected, found, strict=True))
    entries = _git(repository, "ls-tree", "-rz", tree).split(b"\0")
    actual: dict[str, tuple[str, bytes | None]] = {}
    for entry in filter(None, entries):
        header, raw_path = entry.split(b"\t", 1)
        mode, kind, oid = header.decode().split()
        path = raw_path.decode()
        if kind != "blob" or mode != "100644":
            raise EvaluationAdmissionError(
                "evaluation source cannot contain symlinks or submodules"
            )
        blob = blobs.get(path)
        actual[path] = (mode, blob[1] if blob is not None and blob[0] == oid else None)
    if actual != {name: (file.mode, file.content.encode()) for name, file in expected.items()}:
        raise EvaluationAdmissionError("evaluation source files differ from the frozen case")
    _inspect_filesystem_inputs(repository, set(expected), allow_runtime_metadata=False)
    return tree


def prepare_frozen_evaluation_repository(repository: Path, case_id: EvaluationCaseId) -> str:
    """Prepare a new disposable case repository; refuse to overwrite any existing entry."""
    if repository.exists() or repository.is_symlink():
        raise EvaluationAdmissionError("evaluation preparation requires an absent repository path")
    repository.mkdir(parents=True)
    fixture = frozen_evaluation_fixture(case_id)
    for file in fixture.files:
        target = repository / file.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file.content, encoding="utf-8")
        target.chmod(0o644)
    _git(repository, "init", "-q", "-b", "main")
    _git(
        repository,
        "-c",
        "user.name=Frozen Evaluation",
        "-c",
        "user.email=eval@example.invalid",
        "add",
        "--",
        *(file.path for file in fixture.files),
    )
    _git(
        repository,
        "-c",
        "user.name=Frozen Evaluation",
        "-c",
        "user.email=eval@example.invalid",
        "commit",
        "-q",
        "-m",
        f"Freeze evaluation input {case_id}",
    )
    return inspect_frozen_evaluation_source(repository, case_id, "main")


async def issue_evaluation_batch(
    session: AsyncSession,
    *,
    sources: Sequence[EvaluationCaseSource],
    repos_root: Path,
    now: datetime,
    reference_factory: Callable[[], str] = lambda: secrets.token_urlsafe(32),
) -> EvaluationBatchAuthority:
    if len(sources) != 5 or len({source.case_id for source in sources}) != 5:
        raise EvaluationAdmissionError("preflight requires all five distinct evaluation cases")
    root = repos_root.resolve()
    cases: list[EvaluationCaseAuthority] = []
    by_id = {source.case_id: source for source in sources}
    ordered = [case.case_id for case in canonical_decision_v1_model_evaluation_manifest().cases]
    for source in (by_id[case_id] for case_id in ordered):
        repository = root / source.repo_name
        if repository.resolve().parent != root or repository.is_symlink():
            raise EvaluationAdmissionError(
                "evaluation repository escapes configured repository root"
            )
        tree = await asyncio.to_thread(
            inspect_frozen_evaluation_source,
            repository,
            source.case_id,
            source.branch,
        )
        fixture = frozen_evaluation_fixture(source.case_id)
        cases.append(
            EvaluationCaseAuthority(
                **source.model_dump(),
                reference="rpe_case_" + reference_factory(),
                repository_path=str(repository),
                source_tree=tree,
                fixture_sha256=fixture.fixture_sha256,
                routine_sha256=fixture.routine_sha256,
                config_sha256=evaluation_hash(evaluation_case_config(source.case_id)),
            )
        )
    batch = EvaluationBatchAuthority(
        reference="rpe_batch_" + reference_factory(),
        issued_at=_utc(now),
        deadline_at=_utc(now) + timedelta(seconds=14400),
        card_sha256=evaluation_hash(frozen_evaluation_card()),
        oracle_sha256=evaluation_oracle_sha256(),
        agent_instruction_sha256=await _agent_instruction_hashes(session),
        cases=tuple(cases),
    )
    repository = ReliablePlanQualificationRepository(session)
    await repository.issue(batch.reference, batch.model_dump(mode="json"))
    for case in batch.cases:
        grant = EvaluationCaseGrant(
            batch_reference=batch.reference,
            batch_sha256=evaluation_hash(batch.model_dump(mode="json")),
            case=case,
        )
        await repository.issue(case.reference, grant.model_dump(mode="json"))
    return batch


async def _read_batch(
    session: AsyncSession,
    reference: str,
    now: datetime,
    *,
    enforce_deadline: bool = True,
    enforce_current_identity: bool = True,
) -> EvaluationBatchAuthority:
    row = await session.get(ReliablePlanQualificationModel, reference)
    if row is None:
        raise EvaluationAdmissionError("unknown evaluation batch reference")
    batch = EvaluationBatchAuthority.model_validate(row.facts)
    if enforce_current_identity and (
        batch.oracle_sha256 != evaluation_oracle_sha256()
        or batch.card_sha256 != evaluation_hash(frozen_evaluation_card())
    ):
        raise EvaluationAdmissionError(
            "evaluation card or protected oracle changed after preflight"
        )
    if enforce_deadline and _utc(now) >= batch.deadline_at:
        raise EvaluationAdmissionError(
            "evaluation batch four-hour deadline exhausted",
            cause="evaluation_batch_budget_exhausted",
        )
    if enforce_deadline and batch.agent_instruction_sha256 != await _agent_instruction_hashes(
        session
    ):
        raise EvaluationAdmissionError(
            "frozen evaluation Agent prompt or model profile changed after preflight"
        )
    return batch


def _validate_request_binding(
    case: EvaluationCaseAuthority,
    *,
    repo_name: str,
    branch: str | None,
    routine: object,
    config: dict[str, Any],
    runner_type: str | None,
) -> None:
    fixture = frozen_evaluation_fixture(case.case_id)
    if repo_name != case.repo_name or branch != case.branch:
        raise EvaluationAdmissionError(
            "evaluation repository or source branch differs from preflight"
        )
    if runner_type != "codex_server":
        raise EvaluationAdmissionError(
            "evaluation requires the operator-selected frozen Codex Server arm"
        )
    if (
        evaluation_hash(routine) != case.routine_sha256
        or case.routine_sha256 != fixture.routine_sha256
    ):
        raise EvaluationAdmissionError("evaluation routine differs from frozen case")
    public = {
        key: value
        for key, value in config.items()
        if key not in {EVALUATION_AUTHORIZATION_KEY, "_reliable_plan_authorization"}
    }
    if evaluation_hash(public) != case.config_sha256 or public != evaluation_case_config(
        case.case_id
    ):
        raise EvaluationAdmissionError(
            "evaluation limits, assignments, commands or task inputs changed"
        )
    if case.fixture_sha256 != fixture.fixture_sha256:
        raise EvaluationAdmissionError("evaluation fixture identity changed")


async def _validate_regular_qualification(
    session: AsyncSession,
    run_id: str,
    config: dict[str, Any],
) -> None:
    marker = config.get("_reliable_plan_authorization")
    if not isinstance(marker, dict):
        raise EvaluationAdmissionError(
            "evaluation requires a separately bound reliable-plan qualification"
        )
    authorization = cast(dict[str, Any], marker)
    reference = authorization.get("reference")
    if not isinstance(reference, str):
        raise EvaluationAdmissionError(
            "evaluation requires a separately bound reliable-plan qualification"
        )
    raw = await ReliablePlanQualificationRepository(session).require_bound(reference, run_id)
    facts = ReliablePlanQualificationAuthorityFacts.model_validate(raw)
    if (
        facts.qualification.manifest != canonical_decision_v1_reliable_plan_scenario_manifest()
        or authorization.get("evidence_hash") != facts.receipt.evidence_hash
    ):
        raise EvaluationAdmissionError(
            "evaluation requires current decision-v1 qualification authority"
        )


async def consume_evaluation_case(
    session: AsyncSession,
    *,
    reference: str,
    run_id: str,
    repo_name: str,
    branch: str | None,
    routine: object,
    config: dict[str, Any],
    runner_type: str | None,
    now: datetime,
) -> dict[str, Any]:
    raw = await ReliablePlanQualificationRepository(session).consume(reference, "rpe-run:" + run_id)
    grant = EvaluationCaseGrant.model_validate(raw)
    batch = await _read_batch(session, grant.batch_reference, now)
    if (
        grant.batch_sha256 != evaluation_hash(batch.model_dump(mode="json"))
        or grant.case not in batch.cases
    ):
        raise EvaluationAdmissionError("evaluation case does not belong to frozen batch")
    _validate_request_binding(
        grant.case,
        repo_name=repo_name,
        branch=branch,
        routine=routine,
        config=config,
        runner_type=runner_type,
    )
    await _validate_regular_qualification(session, run_id, config)
    observed = await asyncio.to_thread(
        inspect_frozen_evaluation_source,
        Path(grant.case.repository_path),
        grant.case.case_id,
        grant.case.branch,
    )
    if observed != grant.case.source_tree:
        raise EvaluationAdmissionError("evaluation source tree changed after preflight")
    return EvaluationRunBinding(
        reference=reference,
        batch_reference=batch.reference,
        case_id=grant.case.case_id,
        authority_sha256=evaluation_hash(grant.model_dump(mode="json")),
    ).model_dump(mode="json")


async def _validate_bound_evaluation_run(
    session: AsyncSession,
    *,
    run_id: str,
    now: datetime,
    admission: bool = True,
) -> EvaluationRunAdmission | None:
    run = await session.get(RunModel, run_id)
    if run is None or EVALUATION_AUTHORIZATION_KEY not in run.config:
        return None
    binding = EvaluationRunBinding.model_validate(run.config[EVALUATION_AUTHORIZATION_KEY])
    raw = await ReliablePlanQualificationRepository(session).require_bound(
        binding.reference, "rpe-run:" + run_id
    )
    grant = EvaluationCaseGrant.model_validate(raw)
    batch = await _read_batch(session, binding.batch_reference, now, enforce_deadline=admission)
    if admission:
        await _require_batch_sequence(session, batch, binding.case_id)
    if (
        grant.batch_reference != batch.reference
        or grant.case.case_id != binding.case_id
        or binding.authority_sha256 != evaluation_hash(grant.model_dump(mode="json"))
        or grant.batch_sha256 != evaluation_hash(batch.model_dump(mode="json"))
        or grant.case not in batch.cases
    ):
        raise EvaluationAdmissionError("evaluation binding differs from durable case authority")
    _validate_request_binding(
        grant.case,
        repo_name=run.repo_name,
        branch=run.source_branch,
        routine=run.routine_embedded,
        config=run.config,
        runner_type=run.runner_type,
    )
    await _validate_regular_qualification(session, run_id, run.config)
    if not run.worktree_enabled or not run.source_branch or run.runner_config or run.env_file_specs:
        raise EvaluationAdmissionError(
            "evaluation requires a worktree and the frozen runner/environment configuration"
        )
    rows = (
        await session.scalars(
            select(ReliablePlanQualificationModel).where(
                ReliablePlanQualificationModel.reference.in_(case.reference for case in batch.cases)
            )
        )
    ).all()
    if len(rows) != 5:
        raise EvaluationAdmissionError("evaluation batch is missing a frozen case grant")
    expected = {case.reference: case for case in batch.cases}
    ids: list[str] = []
    for row in rows:
        child = EvaluationCaseGrant.model_validate(row.facts)
        if child.case != expected[row.reference] or child.batch_reference != batch.reference:
            raise EvaluationAdmissionError("evaluation sibling authority changed")
        if row.consumed_by_run_id is not None:
            if not row.consumed_by_run_id.startswith("rpe-run:"):
                raise EvaluationAdmissionError("evaluation case has an invalid owner namespace")
            ids.append(row.consumed_by_run_id.removeprefix("rpe-run:"))
    events = (
        await session.scalars(
            select(EventV2Model).where(
                EventV2Model.aggregate_id.in_("graph:" + sibling for sibling in ids),
                EventV2Model.event_type.in_(
                    ("runner_baseline_recorded", "decision_answer_rejected")
                ),
            )
        )
    ).all()
    starts: set[tuple[str, str]] = set()
    rejections: set[tuple[str, str, str]] = set()
    for event in events:
        envelope = cast(dict[str, Any], json.loads(event.payload))
        payload = cast(dict[str, Any], envelope.get("payload", envelope))
        execution_id = str(payload.get("execution_id", ""))
        if event.event_type == "runner_baseline_recorded":
            starts.add((event.aggregate_id, execution_id))
        else:
            invocation = payload.get(
                "answer_attempt_id", payload.get("submission_id", event.version)
            )
            rejections.add((event.aggregate_id, execution_id, str(invocation)))
    if admission and (len(starts) > 80 or len(rejections) > 160):
        raise EvaluationAdmissionError(
            "evaluation batch canonical usage exceeds approved limit",
            cause="evaluation_batch_budget_exhausted",
        )
    if admission and run.worktree_path:
        receipt = await _read_prepared_authority(session, run_id, Path(run.worktree_path))
        if receipt is None:
            raise EvaluationAdmissionError(
                "evaluation worktree lacks a trusted preparation receipt"
            )
        await asyncio.to_thread(
            _validate_worktree_inputs,
            Path(run.worktree_path),
            grant.case,
            any(aggregate == "graph:" + run_id for aggregate, _ in starts),
            receipt,
        )
    return EvaluationRunAdmission(
        batch_reference=batch.reference,
        case_id=binding.case_id,
        batch_deadline_at=batch.deadline_at,
        batch_runner_starts=len(starts),
        batch_rejected_answers=len(rejections),
        batch_run_ids=tuple(sorted(ids)),
    )


def _validate_worktree_inputs(
    path: Path,
    case: EvaluationCaseAuthority,
    already_started: bool,
    prepared: EvaluationPreparedAuthority | None,
) -> None:
    fixture = frozen_evaluation_fixture(case.case_id)
    if path.is_symlink() or not path.is_dir():
        raise EvaluationAdmissionError("evaluation worktree must be a real directory")
    for file in fixture.files:
        target = path / file.path
        if (
            target.is_symlink()
            or not target.is_file()
            or target.read_bytes() != file.content.encode()
            or bool(target.stat().st_mode & 0o111)
        ):
            raise EvaluationAdmissionError("frozen evaluation worktree inputs changed")
    allowed = {file.path for file in fixture.files}
    if prepared is not None:
        for name, expected_hash in prepared.metadata_sha256.items():
            target = path / name
            if (
                target.is_symlink()
                or not target.is_file()
                or sha256(target.read_bytes()).hexdigest() != expected_hash
            ):
                raise EvaluationAdmissionError(
                    "server-generated evaluation worktree metadata changed"
                )
        allowed.update(prepared.metadata_sha256)
    if already_started:
        allowed.update(batch.output.path for batch in fixture.batches)
    _inspect_filesystem_inputs(path, allowed, allow_runtime_metadata=False)
    if not already_started:
        tree = _git(path, "rev-parse", "HEAD^{tree}").decode().strip()
        if tree != case.source_tree:
            raise EvaluationAdmissionError("prepared evaluation worktree has the wrong source tree")


def _inspect_filesystem_inputs(
    root: Path,
    allowed_files: set[str],
    *,
    allow_runtime_metadata: bool,
) -> None:
    """Git ignore rules never authorize extra model-facing files or symlinks."""
    stack = [root]
    while stack:
        directory = stack.pop()
        for path in directory.iterdir():
            relative = path.relative_to(root).as_posix()
            if relative == ".git":
                if path.is_symlink():
                    raise EvaluationAdmissionError("evaluation Git metadata cannot be a symlink")
                continue
            if relative == ".orchestrator" and allow_runtime_metadata:
                if path.is_symlink() or not path.is_dir():
                    raise EvaluationAdmissionError("evaluation runtime metadata path is unsafe")
                continue
            if path.is_symlink():
                raise EvaluationAdmissionError(
                    "evaluation filesystem inputs cannot contain symlinks"
                )
            if path.is_dir():
                if not any(name.startswith(relative + "/") for name in allowed_files):
                    raise EvaluationAdmissionError(
                        "evaluation filesystem contains an unexpected directory"
                    )
                stack.append(path)
            elif relative not in allowed_files:
                raise EvaluationAdmissionError(
                    "evaluation filesystem contains an unexpected input file"
                )


async def validate_bound_evaluation_run(
    session: AsyncSession,
    *,
    run_id: str,
    now: datetime,
) -> EvaluationRunAdmission | None:
    """Normalize corrupt/unissued authority to deliberate admission refusal."""
    try:
        return await _validate_bound_evaluation_run(session, run_id=run_id, now=now)
    except (ValidationError, ReliablePlanQualificationReferenceError, OSError) as exc:
        raise EvaluationAdmissionError(
            "invalid or unavailable evaluation authority: " + str(exc)
        ) from exc


async def read_bound_evaluation_run(
    session: AsyncSession,
    *,
    run_id: str,
    now: datetime,
) -> EvaluationRunAdmission | None:
    """Read immutable binding and actual usage after expiry without admitting work."""
    try:
        return await _validate_bound_evaluation_run(
            session,
            run_id=run_id,
            now=now,
            admission=False,
        )
    except (ValidationError, ReliablePlanQualificationReferenceError, OSError) as exc:
        raise EvaluationAdmissionError(
            "invalid or unavailable evaluation authority: " + str(exc)
        ) from exc


async def _read_prepared_authority(
    session: AsyncSession,
    run_id: str,
    path: Path,
) -> EvaluationPreparedAuthority | None:
    row = await session.get(ReliablePlanQualificationModel, "rpe_prepared_" + run_id)
    if row is None:
        return None
    receipt = EvaluationPreparedAuthority.model_validate(row.facts)
    if receipt.run_id != run_id or receipt.worktree_path != str(path.resolve()):
        raise EvaluationAdmissionError(
            "evaluation prepared metadata belongs to a different checkout"
        )
    if set(receipt.metadata_sha256) != {".worktree-manifest.json", ".claude/settings.local.json"}:
        raise EvaluationAdmissionError("evaluation prepared metadata inventory changed")
    return receipt


async def record_bound_evaluation_preparation(
    session: AsyncSession,
    *,
    run_id: str,
    worktree_path: Path,
    now: datetime,
) -> None:
    """Record exact metadata immediately after trusted WorktreeManager creation.

    The worktree preparer owns this call and the enclosing commit. Reused
    checkouts must validate their existing receipt rather than minting one.
    """
    admission = await _validate_bound_evaluation_run(
        session, run_id=run_id, now=now, admission=False
    )
    if admission is None:
        return
    await _read_batch(session, admission.batch_reference, now)
    existing = await _read_prepared_authority(session, run_id, worktree_path)
    if existing is not None:
        return
    run = await session.get(RunModel, run_id)
    assert run is not None
    binding = EvaluationRunBinding.model_validate(run.config[EVALUATION_AUTHORIZATION_KEY])
    grant = EvaluationCaseGrant.model_validate(
        await ReliablePlanQualificationRepository(session).require_bound(
            binding.reference, "rpe-run:" + run_id
        )
    )
    paths = (".worktree-manifest.json", ".claude/settings.local.json")
    hashes: dict[str, str] = {}
    for name in paths:
        target = worktree_path / name
        if (
            target.is_symlink()
            or any(
                parent.is_symlink() for parent in target.parents if parent != worktree_path.parent
            )
            or not target.is_file()
        ):
            raise EvaluationAdmissionError("generated evaluation metadata is missing or unsafe")
        hashes[name] = sha256(target.read_bytes()).hexdigest()
    manifest = json.loads((worktree_path / paths[0]).read_text())
    if (
        manifest.get("is_worktree") is not True
        or manifest.get("run_id") != run_id
        or manifest.get("main_repo_path") != grant.case.repository_path
        or manifest.get("branch") != "orchestrator/run-" + run_id
    ):
        raise EvaluationAdmissionError(
            "generated worktree identity differs from evaluation authority"
        )
    receipt = EvaluationPreparedAuthority(
        run_id=run_id, worktree_path=str(worktree_path.resolve()), metadata_sha256=hashes
    )
    await ReliablePlanQualificationRepository(session).issue(
        "rpe_prepared_" + run_id, receipt.model_dump(mode="json")
    )


async def validate_bound_evaluation_worktree(
    session: AsyncSession,
    *,
    run_id: str,
    worktree_path: Path,
    now: datetime,
) -> EvaluationRunAdmission | None:
    run = await session.get(RunModel, run_id)
    if run is None or EVALUATION_AUTHORIZATION_KEY not in run.config:
        return None
    admission = await validate_bound_evaluation_run(session, run_id=run_id, now=now)
    try:
        binding = EvaluationRunBinding.model_validate(run.config[EVALUATION_AUTHORIZATION_KEY])
        raw = await ReliablePlanQualificationRepository(session).require_bound(
            binding.reference, "rpe-run:" + run_id
        )
        grant = EvaluationCaseGrant.model_validate(raw)
    except (ValidationError, ReliablePlanQualificationReferenceError) as exc:
        raise EvaluationAdmissionError(
            "invalid or unavailable evaluation authority: " + str(exc)
        ) from exc
    started = await session.scalar(
        select(EventV2Model.position)
        .where(
            EventV2Model.aggregate_id == "graph:" + run_id,
            EventV2Model.event_type == "runner_baseline_recorded",
        )
        .limit(1)
    )
    prepared = await _read_prepared_authority(session, run_id, worktree_path)
    if prepared is None:
        raise EvaluationAdmissionError("evaluation worktree lacks a trusted preparation receipt")
    await asyncio.to_thread(
        _validate_worktree_inputs,
        worktree_path,
        grant.case,
        started is not None,
        prepared,
    )
    return admission


async def _graph_position(session: AsyncSession, run_id: str) -> int:
    return int(
        await session.scalar(
            select(func.max(EventV2Model.version)).where(
                EventV2Model.aggregate_id == "graph:" + run_id,
            )
        )
        or 0
    )


async def _runtime_observation_position(session: AsyncSession, run_id: str) -> int:
    return int(
        await session.scalar(
            select(func.max(EventV2Model.position)).where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_runner_runtime_observed",
            )
        )
        or 0
    )


async def _receipt_evidence_matches(
    session: AsyncSession, receipt: EvaluationRecordedVerdict
) -> bool:
    if receipt.graph_position != await _graph_position(
        session, receipt.run_id
    ) or receipt.accepted_tree_sha != await _accepted_tree_sha(session, receipt.run_id):
        return False
    observation_position = await _runtime_observation_position(session, receipt.run_id)
    if receipt.runtime_observation_position is not None:
        return observation_position == receipt.runtime_observation_position
    # A historical receipt does not identify this head. Observations at or
    # before its graph head necessarily preceded the receipt; later ones have
    # an unknown ordering and cannot prove an unchanged boundary.
    graph_head = await session.scalar(
        select(func.max(EventV2Model.position)).where(
            EventV2Model.aggregate_id == "graph:" + receipt.run_id,
            EventV2Model.version <= receipt.graph_position,
        )
    )
    return observation_position <= (graph_head or 0)


async def _accepted_tree_sha(session: AsyncSession, run_id: str) -> str | None:
    value = await session.scalar(
        select(func.json_extract(EventV2Model.payload, "$.accepted_tree_sha"))
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "run_worktree_commit_completed",
            func.json_extract(EventV2Model.payload, "$.commit_type") == "graph_run_finalization",
        )
        .order_by(EventV2Model.position.desc())
        .limit(1)
    )
    return value if isinstance(value, str) else None


async def _read_case_verdict(
    session: AsyncSession,
    case: EvaluationCaseAuthority,
) -> EvaluationRecordedVerdict | None:
    row = await session.get(ReliablePlanQualificationModel, "rpe_verdict_" + case.reference)
    return EvaluationRecordedVerdict.model_validate(row.facts) if row is not None else None


async def read_recorded_evaluation_verdict(
    session: AsyncSession, *, run_id: str, check_evidence: bool = False
) -> EvaluationRecordedVerdict | None:
    """Read a receipt by its durable binding without re-evaluating its oracle."""
    run = await session.get(RunModel, run_id)
    if run is None or EVALUATION_AUTHORIZATION_KEY not in run.config:
        raise EvaluationAdmissionError("run is not bound to a frozen evaluation case")
    try:
        binding = EvaluationRunBinding.model_validate(run.config[EVALUATION_AUTHORIZATION_KEY])
        raw = await ReliablePlanQualificationRepository(session).require_bound(
            binding.reference, "rpe-run:" + run_id
        )
        grant = EvaluationCaseGrant.model_validate(raw)
        if (
            binding.authority_sha256 != evaluation_hash(grant.model_dump(mode="json"))
            or binding.batch_reference != grant.batch_reference
            or binding.case_id != grant.case.case_id
            or binding.reference != grant.case.reference
        ):
            raise EvaluationAdmissionError("evaluation binding differs from durable case authority")
        receipt = await _read_case_verdict(session, grant.case)
        if receipt is not None:
            batch_row = await session.get(ReliablePlanQualificationModel, binding.batch_reference)
            if batch_row is None:
                raise EvaluationAdmissionError("unknown evaluation batch reference")
            batch = EvaluationBatchAuthority.model_validate(batch_row.facts)
            if (
                receipt.run_id != run_id
                or receipt.case_reference != binding.reference
                or receipt.case_id != binding.case_id
                or receipt.batch_reference != binding.batch_reference
                or batch.reference != binding.batch_reference
                or receipt.batch_sha256 != grant.batch_sha256
                or receipt.batch_sha256 != evaluation_hash(batch.model_dump(mode="json"))
                or grant.case not in batch.cases
                or receipt.fixture_sha256 != grant.case.fixture_sha256
                or receipt.card_sha256 != batch.card_sha256
                or receipt.oracle_sha256 != batch.oracle_sha256
                or receipt.verdict.case_id != receipt.case_id
                or receipt.verdict.oracle_sha256 != receipt.oracle_sha256
                or receipt.verdict.accepted_tree_sha != receipt.accepted_tree_sha
            ):
                raise EvaluationAdmissionError(
                    "recorded evaluation receipt differs from durable case authority"
                )
        if (
            receipt is not None
            and check_evidence
            and not await _receipt_evidence_matches(session, receipt)
        ):
            raise EvaluationAdmissionError(
                "recorded evaluation evidence changed; verdict cannot be overwritten"
            )
        return receipt
    except (ValidationError, ReliablePlanQualificationReferenceError) as exc:
        raise EvaluationAdmissionError(
            "invalid or unavailable evaluation authority: " + str(exc)
        ) from exc


async def _require_batch_sequence(
    session: AsyncSession,
    batch: EvaluationBatchAuthority,
    case_id: EvaluationCaseId,
) -> None:
    stopped = await session.get(ReliablePlanQualificationModel, "rpe_stopped_" + batch.reference)
    if stopped is not None:
        stop = EvaluationBatchStop.model_validate(stopped.facts)
        raise EvaluationAdmissionError(
            "evaluation batch stopped: " + stop.reason,
            cause="evaluation_batch_stopped",
        )
    order = [case.case_id for case in canonical_decision_v1_model_evaluation_manifest().cases]
    cases = {case.case_id: case for case in batch.cases}
    if await _read_case_verdict(session, cases[case_id]) is not None:
        raise EvaluationAdmissionError(
            "evaluation case already has a terminal recorded verdict",
            cause="evaluation_case_already_settled",
        )
    for predecessor in order[: order.index(case_id)]:
        receipt = await _read_case_verdict(session, cases[predecessor])
        if receipt is None:
            raise EvaluationAdmissionError(
                f"evaluation case {case_id} requires a recorded passing verdict for {predecessor}",
                cause="evaluation_case_out_of_order",
            )
        try:
            durable_receipt = await read_recorded_evaluation_verdict(session, run_id=receipt.run_id)
        except EvaluationAdmissionError as exc:
            raise EvaluationAdmissionError(
                f"evaluation prior-case evidence changed or failed: {predecessor}",
                cause="evaluation_batch_stopped",
            ) from exc
        if (
            durable_receipt != receipt
            or not receipt.verdict.passed
            or receipt.batch_reference != batch.reference
            or receipt.batch_sha256 != evaluation_hash(batch.model_dump(mode="json"))
            or receipt.fixture_sha256 != cases[predecessor].fixture_sha256
            or receipt.card_sha256 != batch.card_sha256
            or receipt.oracle_sha256 != batch.oracle_sha256
            or not await _receipt_evidence_matches(session, receipt)
        ):
            raise EvaluationAdmissionError(
                f"evaluation prior-case evidence changed or failed: {predecessor}",
                cause="evaluation_batch_stopped",
            )


async def record_evaluation_case_verdict(
    session: AsyncSession,
    *,
    run_id: str,
    now: datetime,
    verdict: EvaluationOracleVerdict,
) -> EvaluationRecordedVerdict:
    """Persist a server-computed settled verdict; HTTP never accepts a pass flag."""
    admission = await read_bound_evaluation_run(session, run_id=run_id, now=now)
    if admission is None:
        raise EvaluationAdmissionError("run is not a frozen evaluation member")
    batch = await _read_batch(session, admission.batch_reference, now, enforce_deadline=False)
    case = next(case for case in batch.cases if case.case_id == admission.case_id)
    position = await _graph_position(session, run_id)
    if verdict.case_id != case.case_id or verdict.oracle_sha256 != batch.oracle_sha256:
        raise EvaluationAdmissionError(
            "computed verdict does not match frozen case/oracle authority"
        )
    existing = await _read_case_verdict(session, case)
    if existing is not None:
        if (
            existing.run_id != run_id
            or not await _receipt_evidence_matches(session, existing)
            or existing.verdict != verdict
        ):
            raise EvaluationAdmissionError(
                "recorded evaluation evidence changed; verdict cannot be overwritten"
            )
        return existing
    await _require_batch_sequence(session, batch, case.case_id)
    receipt = EvaluationRecordedVerdict(
        batch_reference=batch.reference,
        batch_sha256=evaluation_hash(batch.model_dump(mode="json")),
        case_reference=case.reference,
        run_id=run_id,
        case_id=case.case_id,
        graph_position=position,
        runtime_observation_position=await _runtime_observation_position(session, run_id),
        accepted_tree_sha=verdict.accepted_tree_sha,
        fixture_sha256=case.fixture_sha256,
        card_sha256=batch.card_sha256,
        oracle_sha256=batch.oracle_sha256,
        recorded_at=_utc(now),
        verdict=verdict,
    )
    repository = ReliablePlanQualificationRepository(session)
    await repository.issue("rpe_verdict_" + case.reference, receipt.model_dump(mode="json"))
    if not verdict.passed:
        stop = EvaluationBatchStop(
            batch_reference=batch.reference,
            case_reference=case.reference,
            run_id=run_id,
            verdict_sha256=evaluation_hash(receipt.model_dump(mode="json")),
            reason="; ".join(verdict.violations) or "protected case oracle failed",
            stopped_at=_utc(now),
        )
        await repository.issue("rpe_stopped_" + batch.reference, stop.model_dump(mode="json"))
    return receipt


async def read_evaluation_batch_results(
    session: AsyncSession,
    *,
    reference: str,
    now: datetime,
) -> dict[str, Any]:
    """Fixed-denominator batch inspection remains available after a stop or expiry."""
    batch = await _read_batch(
        session, reference, now, enforce_deadline=False, enforce_current_identity=False
    )
    members: list[dict[str, Any]] = []
    failed = False
    for case in batch.cases:
        owner = await session.get(ReliablePlanQualificationModel, case.reference)
        run_id = (
            owner.consumed_by_run_id.removeprefix("rpe-run:")
            if owner and owner.consumed_by_run_id
            else None
        )
        receipt = await _read_case_verdict(session, case)
        status = "not_started" if run_id is None else "incomplete"
        if receipt is not None:
            if run_id is None:
                raise EvaluationAdmissionError("recorded evaluation receipt has no bound run")
            validated = await read_recorded_evaluation_verdict(session, run_id=run_id)
            if validated != receipt or receipt.case_reference != case.reference:
                raise EvaluationAdmissionError(
                    "recorded evaluation receipt differs from durable case authority"
                )
            matches = await _receipt_evidence_matches(session, receipt)
            status = "passed" if receipt.verdict.passed and matches else "failed"
            failed |= status == "failed"
        members.append(
            {
                "case_id": case.case_id,
                "run_id": run_id,
                "status": status,
                "recorded_verdict": receipt.model_dump(mode="json") if receipt else None,
            }
        )
    stop_row = await session.get(ReliablePlanQualificationModel, "rpe_stopped_" + batch.reference)
    stop = EvaluationBatchStop.model_validate(stop_row.facts) if stop_row is not None else None
    complete = all(member["status"] == "passed" for member in members)
    expired = _utc(now) >= batch.deadline_at
    run_ids = [str(member["run_id"]) for member in members if member["run_id"] is not None]
    events = (
        await session.scalars(
            select(EventV2Model).where(
                EventV2Model.aggregate_id.in_("graph:" + run_id for run_id in run_ids),
                EventV2Model.event_type.in_(
                    ("runner_baseline_recorded", "decision_answer_rejected")
                ),
            )
        )
    ).all()
    starts: set[tuple[str, str]] = set()
    rejected: set[tuple[str, str, str]] = set()
    for event in events:
        raw = cast(dict[str, Any], json.loads(event.payload))
        payload = cast(dict[str, Any], raw.get("payload", raw))
        execution = str(payload.get("execution_id", ""))
        if event.event_type == "runner_baseline_recorded":
            starts.add((event.aggregate_id, execution))
        else:
            rejected.add(
                (
                    event.aggregate_id,
                    execution,
                    str(
                        payload.get(
                            "answer_attempt_id", payload.get("submission_id", event.version)
                        )
                    ),
                )
            )
    return {
        "batch_reference": batch.reference,
        "denominator": 5,
        "status": "failed"
        if failed or stop is not None or (expired and not complete)
        else "passed"
        if complete
        else "incomplete",
        "complete": complete,
        "cases": members,
        "stop": stop.model_dump(mode="json") if stop else None,
        "deadline_at": batch.deadline_at.isoformat(),
        "deadline_exhausted": expired,
        "runner_start_count": len(starts),
        "runner_start_limit": 80,
        "rejected_answer_count": len(rejected),
        "rejected_answer_limit": 160,
    }
