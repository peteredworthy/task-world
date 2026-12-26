"""What a native verifier is told about one typed worker's candidate and its check.

One run is recorded. Each test reads a different part of what it left behind.
"""

import base64
from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore, StoredArtifactRef
from orchestrator.config import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    EventEnvelope,
    FileStateRecord,
    GraphProjection,
    SequentialIdGenerator,
    candidate_inspection_from_file_state,
    execution_attempts_view,
    file_state_records_view,
    input_bindings_view,
    leases_view,
    output_record_payloads_view,
    reduce_event,
    resolve_verification_decision_context,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphEventStore,
    GraphMcpExecutionRegistry,
    replay_decision_answer_receipt,
    resolve_orchestrator_source_root,
)
from orchestrator.runners import seed_default_agents
from tests.integration.test_amendment_dispatch_authority import _dispatch_check
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.integration.test_discovery_path_submission_repair import _InjectedNativeDiscoveryRunner
from tests.integration.test_graph_decision_runtime import (
    _dispatch_named_decision_node,
    _events_for_runner,
    _init_repo,
    _runtime_check_seed_events,
)

from tests.unit.graph_test_utils import event as graph_event


pytestmark = [
    pytest.mark.graph_qualification,
    pytest.mark.xdist_group("native_verification"),
]

_RUN_ID = "typed-native-inspection"
_BASE = b"base-ok\n"
_OUTPUTS = {
    "dependent.txt": (b"dependent-ok\n", 0o644),
    "tool.bin": (b"\xff\x00substantive candidate\n", 0o755),
}


class _CandidateTransport(ScriptedJsonRpcTransport):
    def __init__(self, worktree: Path, outputs: dict[str, tuple[bytes, int]]) -> None:
        self.worktree = worktree
        self.outputs = outputs
        super().__init__(
            _handshake_and(
                _tool_call(
                    7,
                    "submit",
                    {
                        "outputs": {
                            "decision": {
                                "status": "ready",
                                "summary": "Candidate bytes are ready for independent inspection.",
                            }
                        }
                    },
                ),
                _turn_completed(),
            )
        )

    async def recv(self) -> dict[str, Any]:
        message = await super().recv()
        if message.get("method") == "item/tool/call":
            for path, (content, mode) in self.outputs.items():
                target = self.worktree / path
                target.write_bytes(content)
                target.chmod(mode)
        return message


class _InspectionJudgmentTransport(ScriptedJsonRpcTransport):
    """Grades every obligation of the packet that the native verifier was sent."""

    def __init__(self) -> None:
        self.evidence: dict[str, Any] | None = None
        super().__init__(_handshake_and(_tool_call(7, "submit", {}), _turn_completed()))

    async def recv(self) -> dict[str, Any]:
        message = await super().recv()
        if message.get("method") != "item/tool/call":
            return message
        turn = next(item for item in self.sent if item.get("method") == "turn/start")
        prompt = "\n".join(
            item["text"] for item in turn["params"]["input"] if item["type"] == "text"
        )
        packet, _ = json.JSONDecoder().raw_decode(
            prompt.split("Verification decision packet:\n", 1)[1]
        )
        self.evidence = packet["bound_evidence"]
        aliases = list(dict.fromkeys(re.findall(r'"alias"\s*:\s*"(o[1-9][0-9]*)"', prompt)))
        assert aliases
        message["params"]["arguments"] = {
            "outputs": {
                "decision": {
                    "findings": [
                        {
                            "obligation": alias,
                            "grade": "A",
                            "reason": "The offered exact candidate bytes, type and mode match this test's declared outputs.",
                            "evidence": [],
                        }
                        for alias in aliases
                    ]
                }
            }
        }
        return message


def _typed_check_seed(worktree: Path) -> list[Any]:
    events = _events_for_runner(
        _runtime_check_seed_events(worktree, check_exit_code=0), AgentRunnerType.CODEX_SERVER
    )
    snapshot_edge = next(
        event
        for event in events
        if event.event_type == "edge_created"
        and event.payload.get("to_node_id") == "planner-plan"
        and event.payload.get("to_port") == "routine_snapshot"
    )
    snapshot_binding = next(
        event
        for event in events
        if event.event_type == "input_bound"
        and event.payload.get("to_node_id") == "planner-plan"
        and event.payload.get("to_port") == "routine_snapshot"
    )
    changed = []
    for event in events:
        payload = deepcopy(event.payload)
        if event.event_type == "node_created" and payload.get("node_id") == "worker-core":
            claims = [{"mode": "write", "scope": "repo", "paths": ["."]}]
            payload.update(
                {
                    "role": "implementer",
                    "semantic_stage": "effectful_batch",
                    "task_region_id": "batch-core",
                    "inputs": [
                        {
                            "port": "routine_snapshot",
                            "direction": "input",
                            "schema": "RoutineSnapshot",
                            "record_layers": ["graph_record"],
                            "required": True,
                        }
                    ],
                    "authority": {"allowed_actions": ["submit_records"], "resource_claims": claims},
                    "resource_claims": claims,
                }
            )
            payload["outputs"].append(
                {
                    "port": "decision",
                    "direction": "output",
                    "schema": "DecisionAnswer",
                    "record_layers": ["graph_record"],
                    "required": True,
                }
            )
        changed.append(event.model_copy(update={"payload": payload}))
    for source in (snapshot_edge, snapshot_binding):
        payload = {
            **source.payload,
            "to_node_id": "worker-core",
            "edge_id": "snapshot-to-typed-worker",
        }
        position = len(changed) + 1
        if source.event_type == "input_bound":
            payload["bound_at_position"] = position
            payload["record_bound_positions"] = {
                record_id: position for record_id in payload["record_ids"]
            }
        changed.append(
            source.model_copy(
                update={
                    "event_id": f"typed-worker-{position}",
                    "position": position,
                    "payload": payload,
                }
            )
        )
    return changed


@dataclass(frozen=True)
class _VerifiedCandidate:
    """One typed worker, its check and its verifier, after the repository was deleted."""

    root: Path
    events: list[EventEnvelope]
    projection: GraphProjection
    published: GraphProjection
    """The graph just after the worker, before its check."""
    evidence: dict[str, Any]
    """The bound evidence that the native verifier received."""

    @property
    def file_state(self) -> FileStateRecord:
        (record,) = file_state_records_view(self.published).values()
        return record

    def execution_of(self, node_id: str) -> Any:
        (attempt,) = [
            attempt
            for attempt in execution_attempts_view(self.projection).values()
            if attempt.node_id == node_id
        ]
        return attempt


@pytest.fixture(scope="module")
async def verified(tmp_path_factory: pytest.TempPathFactory) -> _VerifiedCandidate:
    root = tmp_path_factory.mktemp("native-verification")
    worktree = root / "native-worktree"
    _init_repo(worktree)
    # Someone else's edits and the server's own files are there before the worker starts.
    (worktree / "README.md").write_text("pre-existing tracked edits\n")
    (worktree / "base.txt").write_bytes(_BASE)
    (worktree / ".claude").mkdir()
    (worktree / ".claude" / "settings.local.json").write_text("{}\n")
    (worktree / ".worktree-manifest.json").write_text("{}\n")
    with (worktree / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write(".claude/settings.local.json\n.worktree-manifest.json\n")
    engine = create_engine(root / "native.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    artifacts = FilesystemArtifactStore(root / "artifacts")
    registry = GraphMcpExecutionRegistry()
    try:
        async with sessions() as session:
            await seed_default_agents(session)
            await session.commit()
        seed = [
            event.model_copy(
                update={"run_id": _RUN_ID, "payload": {**event.payload, "run_id": _RUN_ID}}
            )
            for event in _typed_check_seed(worktree)
        ]
        seeded = await controller.handle_command(
            _RUN_ID, 0, "seed_compiled_events", {"events": seed}
        )
        assert not any(event.event_type == "command_rejected" for event in seeded.events)
        for command in ("accept_run", "start"):
            await controller.handle_command(
                _RUN_ID, await controller.current_position(_RUN_ID), command
            )

        async def dispatch(node_id: str, transport: ScriptedJsonRpcTransport) -> None:
            runner = _InjectedNativeDiscoveryRunner(api_key=None, _transport=transport, _environ={})
            await _dispatch_named_decision_node(
                controller=controller,
                sessions=sessions,
                run_id=_RUN_ID,
                node_id=node_id,
                worktree=worktree,
                artifacts=artifacts,
                registry=registry,
                runner_builder=lambda _execution_id: runner,
            )

        await dispatch("worker-core", _CandidateTransport(worktree, _OUTPUTS))
        published = await controller.read_projection(_RUN_ID)
        await _dispatch_check(controller, sessions, _RUN_ID, "check-core-1", worktree, artifacts)
        transport = _InspectionJudgmentTransport()
        await dispatch("planner-plan", transport)
        assert transport.evidence is not None
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(_RUN_ID)
        return _VerifiedCandidate(
            root=root,
            events=events,
            projection=await controller.read_projection(_RUN_ID),
            published=published,
            evidence=transport.evidence,
        )
    finally:
        await engine.dispose()
        shutil.rmtree(worktree)


async def test_native_verifier_receives_candidate_bytes_type_mode_and_binary_diagnostic(
    verified: _VerifiedCandidate,
) -> None:
    (inspection,) = verified.evidence["candidate_inspections"]
    entries = {entry["path"]: entry for entry in inspection["entries"]}
    for path, (content, mode) in _OUTPUTS.items():
        entry = entries[path]
        assert (entry["file_type"], entry["mode"]) == ("file", f"100{mode:o}")
        assert entry["content_complete"] is True
        assert base64.b64decode(entry["bytes_base64"], validate=True) == content
    assert entries["dependent.txt"]["utf8_valid"] is True
    assert entries["tool.bin"]["utf8_valid"] is False
    assert (
        inspection["file_state_accepted_position"]
        < inspection["check_receipt_positions"][0]["graph_position"]
    )
    evidence = verified.evidence
    assert (
        "Do not infer execution of another command"
        in evidence["judgment_policy"]["receipt_scope_rule"]
    )
    history = evidence["protocol_history"]
    assert (history["accepted_correction_count"], history["accepted_amendment_count"]) == (0, 0)
    assert history["lifecycle"]["availability"] == "available"


async def test_dependent_candidate_observes_unchanged_base_bytes(
    verified: _VerifiedCandidate,
) -> None:
    record = verified.file_state
    assert {entry.path for entry in record.paths} == set(_OUTPUTS)
    inspection = candidate_inspection_from_file_state(record)
    assert inspection is not None
    entries = {entry.path: entry for entry in inspection.entries}
    assert set(entries) >= {"base.txt", *_OUTPUTS}
    (delivered,) = [
        entry
        for entry in verified.evidence["candidate_inspections"][0]["entries"]
        if entry["path"] == "base.txt"
    ]
    assert base64.b64decode(delivered["bytes_base64"], validate=True) == _BASE
    attempt = verified.execution_of("worker-core")
    assert attempt.state == "finalized"
    assert attempt.payload_ref is not None and record.git is not None
    artifacts = FilesystemArtifactStore(verified.root / "artifacts")
    staged = json.loads(await artifacts.read(attempt.payload_ref))
    assert FileStateRecord.model_validate(staged["runtime_file_state"]).git == record.git


async def test_verifier_receives_originating_worker_baseline_and_exact_check_receipt(
    verified: _VerifiedCandidate,
) -> None:
    evidence = verified.evidence
    (boundary,) = evidence["execution_boundaries"]
    verifier = verified.execution_of("planner-plan")
    assert boundary["availability"] == "available", boundary
    assert boundary["producer_execution_id"] == verified.execution_of("worker-core").execution_id
    assert boundary["baseline_status_entry_count"] == 2
    assert boundary["baseline_status_entries_omitted"] == 0
    assert {entry["path"] for entry in boundary["baseline_status_entries"]} == {
        "README.md",
        "base.txt",
    }
    assert boundary["baseline_tree_sha"] != boundary["candidate_tree_sha"]
    assert (
        "different snapshot hashes alone do not prove a source deletion"
        in boundary["observation_scope"]
    )
    records = {row["record_id"]: row["record_payload"] for row in evidence["canonical_evidence"]}
    candidate = records[boundary["candidate_record_id"]]
    assert candidate["provenance"]["producer_execution_id"] == boundary["producer_execution_id"]
    # Only the worker's own two new files count, not the edits it found there.
    file_state = next(row for row in records.values() if row.get("schema") == "FileStateRecord")
    assert file_state["counts"] == {
        "tracked": 0,
        "untracked": 2,
        "ignored": 0,
        "rejected_paths": 0,
    }
    assert file_state["tracked_paths_omitted"] == file_state["untracked_paths_omitted"] == 0
    (receipt,) = evidence["mandatory_check_receipts"]
    assert receipt["command_text"] == "sh -c printf runtime-check-ran; exit 0"
    checked = records[receipt["record_id"]]["value"]
    assert checked["command"]["argv"] == ["sh", "-c", "printf runtime-check-ran; exit 0"]
    assert (checked["status"], checked["stdout_tail"]) == ("passed", "runtime-check-ran")
    assert receipt["execution_snapshot_id"] == boundary["candidate_snapshot_id"]
    assert not evidence["unavailable_evidence"]

    # A later candidate that claims the verifier's execution does not replace the baseline.
    baseline = next(
        event.payload
        for event in verified.events
        if event.event_type == "runner_baseline_recorded"
        and event.payload.get("execution_id") == verifier.execution_id
    )
    candidate_id = boundary["candidate_record_id"]
    forged = output_record_payloads_view(verified.projection)[candidate_id].model_dump(
        mode="json", by_alias=True
    )
    forged["record_id"] = forged["candidate_id"] = "forged-candidate"
    forged["provenance"] = {
        "producer_execution_id": verifier.execution_id,
        "producer_lease_id": baseline["lease_id"],
        "producer_lease_generation": baseline["lease_generation"],
    }
    projection = reduce_event(
        verified.projection,
        graph_event("output_record_accepted", forged, position=len(verified.events) + 1),
    )
    (resolved,) = resolve_verification_decision_context(
        projection, "planner-plan"
    ).execution_boundaries
    assert resolved.availability == "available"
    assert resolved.candidate_record_id == candidate_id
    assert resolved.producer_execution_id == boundary["producer_execution_id"]


async def test_runtime_check_runs_once_and_its_receipt_reaches_the_verifier_report(
    verified: _VerifiedCandidate,
) -> None:
    records = output_record_payloads_view(verified.projection)
    (receipt,) = [record for record in records.values() if record.record_type == "check_result"]
    (candidate,) = [record for record in records.values() if record.record_type == "candidate"]
    assert receipt.value.command_id == "command-core-1"
    checks = [
        lease
        for lease in leases_view(verified.projection).values()
        if lease.node_id == receipt.producer_node_id
    ]
    assert len(checks) == 1
    assert receipt.candidate_record_ids == [candidate.record_id]
    assert receipt.file_state_record_ids == candidate.file_state_record_ids
    bound = input_bindings_view(verified.projection)["planner-plan"]["check_result_1"]
    assert bound.record_ids == [receipt.record_id]
    (report,) = [
        record for record in records.values() if record.record_type == "verification_report"
    ]
    assert report.outcome == "passed"
    assert receipt.record_id in report.evaluated_record_ids
    judgment = records[report.value.judgment_artifact_record_id]
    assert judgment.value.semantic_role == "verification_judgment"
    assert receipt.record_id in judgment.value.source_record_ids


async def test_worker_and_verifier_receipts_replay_without_the_repository(
    verified: _VerifiedCandidate, tmp_path: Path
) -> None:
    receipts = [
        StoredArtifactRef.model_validate(event.payload["decision_answer_receipt_ref"])
        for event in verified.events
        if event.event_type == "runner_submission_staged"
        and event.payload.get("node_id") in {"worker-core", "planner-plan"}
    ]
    assert len(receipts) == 2
    source = create_engine(verified.root / "native.db")
    try:
        for index, receipt in enumerate(receipts):
            isolated = create_engine(tmp_path / f"replay-{index}.db")
            await init_db(isolated)
            try:
                replay = await replay_decision_answer_receipt(
                    artifact_store=FilesystemArtifactStore(verified.root / "artifacts"),
                    evidence_ref=receipt,
                    authorization_session_factory=create_session_factory(source),
                    isolated_session_factory=create_session_factory(isolated),
                    run_id=_RUN_ID,
                    worktree_path=resolve_orchestrator_source_root(),
                    clock=FakeClock(),
                    id_gen=SequentialIdGenerator(),
                )
                assert replay.original_status == "accepted"
            finally:
                await isolated.dispose()
    finally:
        await source.dispose()
