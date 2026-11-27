"""The captured base verifier judges its accepted batch without waiving the feature."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    node_payload_view,
    compile_verification_decision,
    resolve_verification_decision_context,
)
from orchestrator.graph_runtime import (
    CompressedDecisionPrefix,
    GraphController,
    GraphDispatchContext,
    GraphEventStore,
    decode_decision_prefix,
    render_graph_node_prompt,
)

from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.runners import CodexServerAgent, ExecutionContext, SubmissionInvocation
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)

pytestmark = pytest.mark.graph_qualification


def _incident() -> dict[str, Any]:
    return json.loads(
        (
            Path(__file__).parents[1] / "fixtures/graph/batch_verifier_scope_ebe949d5.json"
        ).read_text()
    )


def _expand_native_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Interpret only the complete anchors delivered in the native packet."""
    records: dict[str, dict[str, Any]] = {}
    for item in evidence["canonical_evidence"]:
        record = deepcopy(item["record_payload"])
        mirrors = record.pop("display_mirrors", {})
        for key in mirrors.pop("record_from_value", []):
            record[key] = deepcopy(record["value"][key])
        for relation, fields in mirrors.items():
            owner, source = relation.split("_from_")
            source_record = record if source == "record" else record[source]
            for key in fields:
                record.setdefault(owner, {})[key] = deepcopy(source_record[key])
        records[item["record_id"]] = record
    anchors = {
        alias: records[identity].get("value")
        for alias, identity in evidence["evidence_aliases"].items()
    }
    anchors.update({item["alias"]: item["text"] for item in evidence["obligations"]})

    def expand(value: Any) -> Any:
        if isinstance(value, dict):
            if set(value) == {"literal_json"}:
                return deepcopy(value["literal_json"])
            if set(value) == {"fact_ref"}:
                alias, *tokens = value["fact_ref"].split("/")
                fact = anchors[alias]
                for token in tokens:
                    key = token.replace("~1", "/").replace("~0", "~")
                    fact = fact[int(key)] if isinstance(fact, list) else fact[key]
                return deepcopy(fact)
            return {key: expand(item) for key, item in value.items()}
        if isinstance(value, list):
            return [expand(item) for item in value]
        return value

    return {
        key: [{**item, "record_payload": records[item["record_id"]]} for item in value]
        if key == "canonical_evidence"
        else deepcopy(value)
        if key in {"obligations", "evidence_aliases"}
        else expand(value)
        for key, value in evidence.items()
    }


async def _projection(root: Path, position: int):
    fixture = _incident()
    encoded = CompressedDecisionPrefix.model_validate(fixture["lossless_prefix"])
    events = decode_decision_prefix(
        encoded,
        graph_position=encoded.event_count,
        run_id=fixture["source_run_id"],
        expected_hash=encoded.decoded_sha256,
    )
    engine = create_engine(root / "captured.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await GraphEventStore(session).append_events(
                fixture["source_run_id"], 0, list(events[:position])
            )
            await session.commit()
        return await GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        ).read_projection(fixture["source_run_id"])
    finally:
        await engine.dispose()


def _context(projection, node_id: str, root: Path) -> GraphDispatchContext:
    node = node_payload_view(projection, node_id)
    assert node is not None
    return GraphDispatchContext(
        run_id=_incident()["source_run_id"],
        node_id=node_id,
        node_kind=node["kind"],
        node_role=node["role"],
        node_payload=dict(node),
        requirements=[],
        worktree_path=str(root),
        lease_id="lease",
        lease_generation=1,
        execution_id="execution",
        base_snapshot_id="base",
        dispatch_event_id="dispatch",
        graph_projection=projection,
    )


async def test_native_batch_verifier_distinguishes_current_contribution_from_future_duties(
    tmp_path: Path,
) -> None:
    authorities: list[tuple[str, str]] = []
    # One captured incident across its initial and amended candidate boundaries.
    for position in (235, 451):
        root = tmp_path / str(position)
        root.mkdir()
        projection = await _projection(root, position)
        capture = _incident()["verifiers"][str(position)]
        node_id = capture["node_id"]
        question = resolve_verification_decision_context(
            projection, node_id
        ).protected_question_context()
        scope = question["batch_assessment"]
        authorities.append((scope["plan_record_id"], scope["plan_verification_record_id"]))
        assert scope["selected_batch"]["key"] == "base"
        assert [batch["key"] for batch in scope["future_batches"]] == ["dependent"]
        assert scope["future_batches"][0]["depends_on"] == ["base"]
        assert question["obligations"][0]["text"].startswith("Feature specification at")
        assert question["obligations"][0]["minimum_grade"] == "A"
        context = _context(projection, node_id, root)
        transport = ScriptedJsonRpcTransport(
            _handshake_and(
                _tool_call(10, "submit", {"outputs": {"decision": capture["answer"]}}),
                _turn_completed(),
            )
        )
        runner = CodexServerAgent(api_key=None, _transport=transport, _environ={})
        submitted: list[SubmissionInvocation] = []

        async def checklist(*_args: Any) -> None:
            return None

        async def submit(invocation: SubmissionInvocation) -> None:
            submitted.append(invocation)

        await runner.execute(
            context=ExecutionContext(
                run_id=context.run_id,
                execution_id=context.execution_id,
                task_id=node_id,
                working_dir=str(root),
                prompt=render_graph_node_prompt(context),
                requirements=[],
                node_kind=context.node_kind,
                node_role=context.node_role,
                submission_contract=_submission_contract(context),
            ),
            on_checklist_update=checklist,
            on_submit=submit,
        )
        assert submitted
        assert any(message.get("method") == "thread/start" for message in transport.sent)
        turn = next(message for message in transport.sent if message.get("method") == "turn/start")
        native = "\n".join(
            item["text"] for item in turn["params"]["input"] if item["type"] == "text"
        )
        packet = json.JSONDecoder().raw_decode(
            native.split("Verification decision packet:\n", 1)[1]
        )[0]
        evidence = _expand_native_evidence(packet["bound_evidence"])
        assert (
            evidence["judgment_policy"]["assessment_subject"]
            == "current_batch_implementation_candidate"
        )
        assert evidence["batch_assessment"] == scope
        assert evidence["obligations"] == question["obligations"]
        assert evidence["feature_specification"] == question["feature_specification"]
        assert "future-batch duties" in packet["question"]
        assert "preservation" in evidence["judgment_policy"]["obligation_applicability_rule"]
        # No grade rewriting: the captured F remains failed, and an independently
        # authored A correction remains passing under the same compiler thresholds.
        result = compile_verification_decision(
            projection,
            node_id=node_id,
            decision_request_id=f"scope-probe-{position}",
            base_graph_position=position,
            answer=capture["answer"],
        )
        assert set(authorities[-1]) <= set(result.read_set)
        assert result.verification_record is not None
        assert result.verification_record.outcome == ("failed" if position == 235 else "passed")
        negative = deepcopy(capture["answer"])
        negative["findings"][0].update(
            grade="F",
            reason="Current batch contribution or preservation obligation is unsatisfied.",
        )
        rejected = compile_verification_decision(
            projection,
            node_id=node_id,
            decision_request_id=f"scope-negative-{position}",
            base_graph_position=position,
            answer=negative,
        )
        assert rejected.verification_record is not None
        assert rejected.verification_record.outcome == "failed"

    assert authorities[0][0] != authorities[1][0]
    assert authorities[0][1] != authorities[1][1]
