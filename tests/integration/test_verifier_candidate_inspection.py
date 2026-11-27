"""Runtime/native verifier input contains direct immutable candidate observations."""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from orchestrator.runners import CodexServerAgent, ExecutionContext, SubmissionInvocation
from orchestrator.artifacts import FilesystemArtifactStore, StoredArtifactRef
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import (
    replay_decision_answer_receipt,
    resolve_orchestrator_source_root,
)
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.integration.test_graph_decision_runtime import _exercise_runtime_check_verifier


pytestmark = pytest.mark.graph_qualification


async def test_native_verifier_receives_candidate_bytes_type_mode_and_binary_diagnostic(
    tmp_path: Path,
) -> None:
    observed: list[ExecutionContext] = []
    contents = b"\xff\x00substantive candidate\n"

    def work(worktree: Path) -> None:
        target = worktree / "README.md"
        target.write_bytes(contents)
        target.chmod(0o755)

    events, _projection = await _exercise_runtime_check_verifier(
        tmp_path,
        check_exit_code=0,
        expected_outcome="passed",
        worker_work=work,
        observe_verifier=observed.append,
    )
    assert len(observed) == 1
    source = observed[0]
    transport = ScriptedJsonRpcTransport(
        _handshake_and(
            _tool_call(10, "submit", {"outputs": {"decision": {"findings": []}}}),
            _turn_completed(),
        )
    )
    runner = CodexServerAgent(api_key=None, _transport=transport, _environ={})

    async def checklist(*_args: Any) -> None:
        return None

    async def submit(_invocation: SubmissionInvocation) -> None:
        return None

    await runner.execute(
        context=ExecutionContext(
            run_id=source.run_id,
            execution_id="native-inspection-proof",
            task_id=source.task_id,
            working_dir=str(tmp_path / "runtime-check-worktree"),
            prompt=source.prompt,
            requirements=source.requirements,
            node_kind="verifier",
            node_role="verifier",
            available_tools=source.available_tools,
            submission_contract=source.submission_contract,
        ),
        on_checklist_update=checklist,
        on_submit=submit,
    )
    turn = next(message for message in transport.sent if message.get("method") == "turn/start")
    prompt = "\n".join(item["text"] for item in turn["params"]["input"] if item["type"] == "text")
    encoded = prompt.split("Verification decision packet:\n", 1)[1]
    packet, _ = json.JSONDecoder().raw_decode(encoded)
    evidence = packet["bound_evidence"]
    inspections = evidence.get("candidate_inspections")
    assert inspections, "The actual native verifier needs direct canonical candidate inspection."
    entry = next(
        entry
        for inspection in inspections
        for entry in inspection["entries"]
        if entry["path"] == "README.md"
    )
    assert entry["file_type"] == "file"
    assert entry["mode"] == "100755"
    assert entry["utf8_valid"] is False
    assert base64.b64decode(entry["bytes_base64"], validate=True) == contents
    assert entry["content_complete"] is True
    assert (
        "Do not infer execution of another command"
        in evidence["judgment_policy"]["receipt_scope_rule"]
    )
    inspection = inspections[0]
    assert (
        inspection["file_state_accepted_position"]
        < inspection["check_receipt_positions"][0]["graph_position"]
    )
    assert evidence["protocol_history"]["accepted_correction_count"] == 0
    assert evidence["protocol_history"]["accepted_amendment_count"] == 0
    assert evidence["protocol_history"]["lifecycle"]["availability"] == "available"
    staged = next(
        event
        for event in events
        if event.event_type == "runner_submission_staged"
        and event.payload.get("node_id") == "planner-plan"
    )
    ref = StoredArtifactRef.model_validate(staged.payload["decision_answer_receipt_ref"])
    shutil.rmtree(tmp_path / "runtime-check-worktree")
    source_engine = create_engine(tmp_path / "runtime-check.db")
    replay_engine = create_engine(tmp_path / "inspection-replay.db")
    await init_db(replay_engine)
    try:
        replay = await replay_decision_answer_receipt(
            artifact_store=FilesystemArtifactStore(tmp_path / "runtime-check-artifacts"),
            evidence_ref=ref,
            authorization_session_factory=create_session_factory(source_engine),
            isolated_session_factory=create_session_factory(replay_engine),
            run_id=source.run_id,
            worktree_path=resolve_orchestrator_source_root(),
            clock=FakeClock(),
            id_gen=SequentialIdGenerator(),
        )
        assert replay.original_status == "accepted"
    finally:
        await replay_engine.dispose()
        await source_engine.dispose()
