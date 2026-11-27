"""Typed work-result finalization preserves immutable candidate observations."""

import base64
from copy import deepcopy
import hashlib
import json
import subprocess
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
    run_state,
    CheckResultRecord,
    FileStateRecord,
    SequentialIdGenerator,
    candidate_inspection_from_file_state,
    execution_attempts_view,
    file_state_records_view,
    output_record_payloads_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphEventStore,
    GraphMcpExecutionRegistry,
    replay_decision_answer_receipt,
    resolve_orchestrator_source_root,
)
from orchestrator.runners import seed_default_agents
from tests.integration.ordinary_amendment_proof import (
    CommittedOutputProof,
    OrdinaryNativeAmendmentProof,
    OwnedPhaseProof,
)
from tests.integration.test_amendment_dispatch_authority import (
    _dispatch_check,
    _exercise_ordinary_task_verified_amendment_rework,
)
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


pytestmark = pytest.mark.graph_qualification


class _CandidateTransport(ScriptedJsonRpcTransport):
    def __init__(self, worktree: Path, outputs: dict[str, bytes]) -> None:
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
            for path, content in self.outputs.items():
                target = self.worktree / path
                target.write_bytes(content)
                target.chmod(0o644)
        return message


class _InspectionJudgmentTransport(ScriptedJsonRpcTransport):
    def __init__(self, expected: dict[str, bytes]) -> None:
        self.expected = expected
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
        checks = self.evidence["mandatory_check_receipts"]
        assert checks and all(check["status"] == "passed" for check in checks)
        entries = {
            entry["path"]: entry
            for inspection in self.evidence["candidate_inspections"]
            for entry in inspection["entries"]
        }
        assert set(self.expected) <= set(entries), (
            "Actual native verifier lost required current candidate facts."
        )
        for path, content in self.expected.items():
            entry = entries[path]
            assert entry["mode"] == "100644" and entry["file_type"] == "file"
            assert entry["utf8_valid"] is True
            assert base64.b64decode(entry["bytes_base64"], validate=True) == content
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


async def _exercise_native_check_and_verifier(
    tmp_path: Path, *, prior: dict[str, bytes], outputs: dict[str, bytes]
) -> None:
    worktree = tmp_path / "native-worktree"
    _init_repo(worktree)
    for path, content in prior.items():
        (worktree / path).write_bytes(content)
    engine = create_engine(tmp_path / "native.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "typed-native-inspection"
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
    registry = GraphMcpExecutionRegistry()
    try:
        async with sessions() as session:
            await seed_default_agents(session)
            await session.commit()
        seed = [
            event.model_copy(
                update={"run_id": run_id, "payload": {**event.payload, "run_id": run_id}}
            )
            for event in _typed_check_seed(worktree)
        ]
        seeded = await controller.handle_command(
            run_id, 0, "seed_compiled_events", {"events": seed}
        )
        assert not any(event.event_type == "command_rejected" for event in seeded.events)
        for command in ("accept_run", "start"):
            await controller.handle_command(
                run_id, await controller.current_position(run_id), command
            )

        async def dispatch(node_id: str, runner: Any) -> None:
            await _dispatch_named_decision_node(
                controller=controller,
                sessions=sessions,
                run_id=run_id,
                node_id=node_id,
                worktree=worktree,
                artifacts=artifacts,
                registry=registry,
                runner_builder=lambda _execution_id: runner,
            )

        await dispatch(
            "worker-core",
            _InjectedNativeDiscoveryRunner(
                api_key=None, _transport=_CandidateTransport(worktree, outputs), _environ={}
            ),
        )
        published = await controller.read_projection(run_id)
        record = next(iter(file_state_records_view(published).values()))
        assert {entry.path for entry in record.paths} == set(outputs)
        inspection = candidate_inspection_from_file_state(record)
        assert inspection is not None
        assert {entry.path for entry in inspection.entries} == set(prior) | set(outputs)
        attempt = next(
            attempt
            for attempt in execution_attempts_view(published).values()
            if attempt.node_id == "worker-core"
        )
        assert attempt.state == "finalized"
        assert attempt.payload_ref is not None
        staged_payload = json.loads((await artifacts.read(attempt.payload_ref)).decode("utf-8"))
        assert record.git is not None
        assert (
            FileStateRecord.model_validate(staged_payload["runtime_file_state"]).git == record.git
        )
        await _dispatch_check(controller, sessions, run_id, "check-core-1", worktree, artifacts)
        checked = await controller.read_projection(run_id)
        assert any(
            isinstance(record, CheckResultRecord) and record.value.status == "passed"
            for record in output_record_payloads_view(checked).values()
        )
        transport = _InspectionJudgmentTransport({**prior, **outputs})
        await dispatch(
            "planner-plan",
            _InjectedNativeDiscoveryRunner(api_key=None, _transport=transport, _environ={}),
        )
        assert transport.evidence is not None
        assert (
            transport.evidence["candidate_inspections"][0]["file_state_accepted_position"]
            < transport.evidence["candidate_inspections"][0]["check_receipt_positions"][0][
                "graph_position"
            ]
        )
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
        receipts = [
            StoredArtifactRef.model_validate(event.payload["decision_answer_receipt_ref"])
            for event in events
            if event.event_type == "runner_submission_staged"
            and event.payload.get("node_id") in {"worker-core", "planner-plan"}
        ]
        assert len(receipts) == 2
        shutil.rmtree(worktree)
        for index, receipt in enumerate(receipts):
            isolated = create_engine(tmp_path / f"replay-{index}.db")
            await init_db(isolated)
            try:
                replay = await replay_decision_answer_receipt(
                    artifact_store=artifacts,
                    evidence_ref=receipt,
                    authorization_session_factory=sessions,
                    isolated_session_factory=create_session_factory(isolated),
                    run_id=run_id,
                    worktree_path=resolve_orchestrator_source_root(),
                    clock=FakeClock(),
                    id_gen=SequentialIdGenerator(),
                )
                assert replay.original_status == "accepted"
            finally:
                await isolated.dispose()
    finally:
        await engine.dispose()


async def test_native_work_result_check_and_verifier_replay_without_candidate_repository(
    tmp_path: Path,
) -> None:
    await _exercise_native_check_and_verifier(
        tmp_path, prior={}, outputs={"single.txt": b"single-ok\n"}
    )


async def test_native_dependent_candidate_observes_current_unchanged_base_bytes(
    tmp_path: Path,
) -> None:
    await _exercise_native_check_and_verifier(
        tmp_path, prior={"base.txt": b"base-ok\n"}, outputs={"dependent.txt": b"dependent-ok\n"}
    )


async def _build_ordinary_native_amendment_proof(
    tmp_path: Path,
) -> OrdinaryNativeAmendmentProof:
    """Run the full lifecycle and every post-deletion inspection/replay assertion once."""
    transport = _InspectionJudgmentTransport(
        {"single.txt": b"single-ok\n", "proof.txt": b"approved\n"}
    )
    await _exercise_ordinary_task_verified_amendment_rework(
        tmp_path,
        corrective_verifier_builder=lambda _execution_id: _InjectedNativeDiscoveryRunner(
            api_key=None, _transport=transport, _environ={}
        ),
    )
    assert transport.evidence is not None
    engine = create_engine(tmp_path / "ordinary.db")
    try:
        async with create_session_factory(engine)() as session:
            events = await GraphEventStore(session).read_run("ordinary-verified-amendment-rework")
        accepted = [event for event in events if event.event_type == "file_state_accepted"]
        assert len(accepted) == 2
        for event in accepted:
            record = FileStateRecord.model_validate(event.payload)
            inspection = candidate_inspection_from_file_state(record)
            assert inspection is not None, (
                "Native typed work_result must publish its staged immutable inspection; "
                f"canonical file_state_accepted at position {event.position} lost it."
            )
            assert any(entry.path.endswith(".txt") for entry in inspection.entries)
        corrected = candidate_inspection_from_file_state(
            FileStateRecord.model_validate(accepted[-1].payload)
        )
        assert corrected is not None
        assert {entry.path for entry in corrected.entries} == {"single.txt", "proof.txt"}, (
            "The corrective candidate needs fresh facts for its unchanged prior output too."
        )
        corrective_nodes = {
            event.payload["node_id"]
            for event in events
            if event.event_type == "node_created"
            and event.payload.get("semantic_stage") == "corrective_work"
            and event.payload.get("kind") in {"worker", "verifier"}
        }
        receipts = [
            StoredArtifactRef.model_validate(event.payload["decision_answer_receipt_ref"])
            for event in events
            if event.event_type == "runner_submission_staged"
            and event.payload.get("node_id") in corrective_nodes
        ]
        assert len(receipts) == 2
        worktree = tmp_path / "ordinary-worktree"
        commit_sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        outputs = tuple(
            CommittedOutputProof(
                path=path,
                content=(worktree / path).read_bytes(),
                git_blob=subprocess.run(
                    ["git", "-C", str(worktree), "rev-parse", f"HEAD:{path}"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
            )
            for path in ("single.txt", "proof.txt")
        )
        phases = tuple(
            OwnedPhaseProof.model_validate_json(line)
            for line in (tmp_path / "owned-phase-delivery.jsonl").read_text().splitlines()
        )
        assert len(phases) == 17
        assert all(phase.undelivered_rows == 0 for phase in phases)
        assert all(item.attempts == 1 for phase in phases for item in phase.delivered)
        completed_state = run_state(
            await GraphController(
                create_session_factory(engine),
                FakeClock(),
                SequentialIdGenerator(),
                auto_dispatch=False,
            ).read_projection("ordinary-verified-amendment-rework")
        )
        assert completed_state == "completed"
        shutil.rmtree(worktree)
        replay_statuses: list[str] = []
        for index, receipt in enumerate(receipts):
            isolated = create_engine(tmp_path / f"corrective-replay-{index}.db")
            await init_db(isolated)
            try:
                replay = await replay_decision_answer_receipt(
                    artifact_store=FilesystemArtifactStore(tmp_path / "ordinary-artifacts"),
                    evidence_ref=receipt,
                    authorization_session_factory=create_session_factory(engine),
                    isolated_session_factory=create_session_factory(isolated),
                    run_id="ordinary-verified-amendment-rework",
                    worktree_path=resolve_orchestrator_source_root(),
                    clock=FakeClock(),
                    id_gen=SequentialIdGenerator(),
                )
                assert replay.original_status == "accepted"
                replay_statuses.append(replay.original_status)
            finally:
                await isolated.dispose()
    finally:
        await engine.dispose()

    return OrdinaryNativeAmendmentProof(
        evidence_id="sha256:" + hashlib.sha256(f"{tmp_path}:{commit_sha}".encode()).hexdigest(),
        run_state=completed_state,
        commit_sha=commit_sha,
        outputs=outputs,
        phases=phases,
        file_state_count=len(accepted),
        corrective_inspected_paths=tuple(sorted(entry.path for entry in corrected.entries)),
        candidate_repository_removed=not worktree.exists(),
        corrective_replay_statuses=tuple(replay_statuses),
    )


@pytest.mark.slow
@pytest.mark.xdist_group("ordinary_native_amendment_proof")
@pytest.mark.timeout(300)
async def test_native_txt_work_result_keeps_inspection_through_finalization(
    ordinary_native_amendment_proof: OrdinaryNativeAmendmentProof,
) -> None:
    proof = ordinary_native_amendment_proof
    assert proof.evidence_id.startswith("sha256:")
    assert proof.file_state_count == 2
    assert proof.corrective_inspected_paths == ("proof.txt", "single.txt")
    assert proof.candidate_repository_removed
    assert proof.corrective_replay_statuses == ("accepted", "accepted")
