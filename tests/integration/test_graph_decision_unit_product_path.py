"""Decision-built task units exercised through the public graph runtime."""

from dataclasses import replace
from pathlib import Path
from typing import Any
import asyncio
import base64
import hashlib
import json
import subprocess

import pytest

from orchestrator.git import get_head_tree
from orchestrator.graph import (
    DecisionContractResolutionError,
    FakeClock,
    SequentialIdGenerator,
    build_projection,
    completion_decision_passed,
    file_state_records_view,
    final_audit_predecessor_handoffs,
    input_bindings_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    output_record_payloads_view,
    resolve_verification_decision_context,
    semantic_final_gate_blockers,
    SemanticArtifactRecord,
    task_region_snapshot_authority_view,
    task_units_view,
    VerificationJudgmentArtifact,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphEventStore,
    render_graph_node_prompt,
    summarize_graph_node_prompt,
)
from orchestrator.runners import ExecutionContext
from tests.integration import test_graph_sequential_product_path as sequential
from tests.integration.test_graph_sequential_product_path import (
    _DecisionRecordingFactory,
    _make_joined_harness,
    _scripted_decision_evidence,
)
from tests.unit.test_packet_repair_native import expand_fact_references

# Register locally even if pytest already imported the source test module
# during another selected test's collection.
canonical_qualification = sequential.canonical_qualification

_OUTPUT = "docs/graph-approach/decision-smoke-output.txt"
_DRAFT = b"decision-smoke: header\ndecision-smoke: draft\n"
_REPAIRED = b"decision-smoke: header\ndecision-smoke: core\n"
_REASON = "Probe A17 found the missing core contribution."
_SPEC = Path(__file__).parents[2] / "docs/graph-approach/complete/big-comparison/spec.md"


def _worker_revision(prompt: str) -> dict[str, Any]:
    contract, _ = json.JSONDecoder().raw_decode(prompt.split("work_contract: ", 1)[1])
    return contract["revision"]


class _SingleFindingFactory(_DecisionRecordingFactory):
    """The repair requires A17. Grade the current bytes independently on each review."""

    def _plan_batches(self) -> list[dict[str, Any]]:
        batches = super()._plan_batches()
        # Use two distinct authored declarations with deliberately identical text.
        batches[0]["review_points"] = list(batches[0]["acceptance"])
        return batches

    async def _answer(
        self, context: ExecutionContext, *, stage: object, batch: object
    ) -> dict[str, Any]:
        if stage != "effectful_batch" or batch != "core":
            return await super()._answer(context, stage=stage, batch=batch)
        if context.node_kind == "worker":
            output = Path(context.working_dir) / _OUTPUT
            if not output.exists():
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(_DRAFT)
            else:
                assert output.read_bytes() == _DRAFT
                revision = _worker_revision(context.prompt)
                assert revision["previous_candidate_id"] == "candidate-core-1"
                (review,) = revision["findings"]
                assert len(review["failing_grades"]) == 1, review
                (failure,) = review["failing_grades"]
                assert failure["source_record_or_node_identity"] == self.verifier_id
                assert failure["source_field"] == "acceptance" and failure["index"] == 0
                assert failure["text"] == "The core candidate is present."
                assert failure["grade"] == "F" and failure["minimum_grade"] == "A"
                assert failure["reason"] == _REASON
                output.write_bytes(_REPAIRED)
            return {"decision": {"status": "ready", "summary": "Inspect the core output."}}

        assert context.node_kind == "verifier"
        self.verifier_id = context.node_id
        return self.review_core(context.prompt)

    @staticmethod
    def review_core(prompt: str) -> dict[str, Any]:
        """Grade only the bytes delivered to this reviewer, on either transport."""
        evidence = _scripted_decision_evidence(prompt, verifier=True)
        (inspection,) = evidence["candidate_inspections"]
        (candidate_id,) = evidence["candidate_record_ids"]
        assert inspection["candidate_record_id"] == candidate_id
        entry = next(item for item in inspection["entries"] if item["path"] == _OUTPUT)
        assert entry["content_complete"] and entry["mode"] == "100644"
        content = base64.b64decode(entry["bytes_base64"], validate=True)
        assert content in (_DRAFT, _REPAIRED)
        candidate_alias = next(
            key for key, value in evidence["evidence_aliases"].items() if value == candidate_id
        )
        findings: list[dict[str, Any]] = []
        for obligation in evidence["obligations"]:
            # Only acceptance fails. The rubric deliberately repeats its text.
            failed = content != _REPAIRED and obligation["source_field"] == "acceptance"
            findings.append(
                {
                    "obligation": obligation["alias"],
                    "grade": "F" if failed else "A",
                    "reason": _REASON if failed else "The candidate satisfies this obligation.",
                    "evidence": [candidate_alias],
                }
            )
        return {"decision": {"findings": findings}}


class _DependentRepairFactory(_DecisionRecordingFactory):
    """Each API revision must address the review of the exact previous bytes."""

    def __init__(self, revisions: int) -> None:
        super().__init__("dependent")
        self.revisions = revisions

    def _plan_batches(self) -> list[dict[str, Any]]:
        batches = super()._plan_batches()
        for batch in batches:
            batch["checks"].append(
                {
                    "name": f"{batch['key']} output",
                    "command_definition": {"argv": ["sh", "-c", f"test -s {_OUTPUT}"]},
                }
            )
        return batches

    async def _answer(
        self, context: ExecutionContext, *, stage: object, batch: object
    ) -> dict[str, Any]:
        if stage != "effectful_batch" or batch != "api":
            return await super()._answer(context, stage=stage, batch=batch)
        if context.node_kind == "worker":
            path = Path(context.working_dir) / _OUTPUT
            previous = path.read_text().splitlines()
            if len(previous) > 1:
                revision = _worker_revision(context.prompt)
                assert revision["previous_candidate_id"] == f"candidate-api-{len(previous) - 1}"
                assert f"Replace API draft {len(previous) - 1}" in str(revision["findings"])
            line = "done" if len(previous) == self.revisions else f"draft {len(previous)}"
            path.write_text("\n".join([*previous, line]) + "\n")
            return {"decision": {"status": "ready", "summary": "Inspect the API."}}
        packet = _scripted_decision_evidence(context.prompt, verifier=True)
        (inspection,) = packet["candidate_inspections"]
        (entry,) = inspection["entries"]
        line = base64.b64decode(entry["bytes_base64"]).decode().splitlines()[-1]
        assert len(packet["mandatory_check_receipts"]) == 2
        findings = []
        for item in reversed(packet["obligations"]):
            failed = item["source_field"] == "acceptance" and line != "done"
            findings.append(
                {
                    "obligation": item["alias"],
                    "grade": "F" if failed else "A",
                    "reason": f"Replace API {line}" if failed else "API meets this requirement.",
                    "evidence": [],
                }
            )
        return {"decision": {"findings": findings}}


class _LargeCandidateFactory(_DecisionRecordingFactory):
    """Judge the defect beyond the inline inspection limit in the offered checkout."""

    def __init__(self, different_checkout: Path) -> None:
        super().__init__("one")
        self.other = different_checkout
        self.observations: list[tuple[str, str, bytes, dict[str, Any]]] = []
        self.writer: Path | None = None

    async def _answer(
        self, context: ExecutionContext, *, stage: object, batch: object
    ) -> dict[str, Any]:
        if stage not in {"effectful_batch", "final_audit"}:
            return await super()._answer(context, stage=stage, batch=batch)
        path = Path(context.working_dir) / _OUTPUT
        if context.node_kind == "worker":
            self.writer = path
            content = b"#" * 5_000 + b"\nquota: ok\n"
            if path.exists():
                assert "Defect at offset 5001" in context.prompt
                path.write_bytes(content)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content.replace(b"ok", b"broken"))
            return {"decision": {"status": "ready", "summary": "Inspect quota support."}}
        packet = _scripted_decision_evidence(context.prompt, verifier=True)
        packet = expand_fact_references(packet)
        assert packet["feature_specification"]["content"] == _SPEC.read_text()
        (inspection,) = packet["candidate_inspections"]
        assert inspection["entries"][0]["unavailable_reason"] == "content_byte_limit"
        heading = "Exact candidate reads:\n"
        if heading not in context.prompt:
            return await super()._answer(context, stage=stage, batch=batch)
        assert path != self.writer and path != self.other
        assert self.other.read_bytes().endswith(b"quota: ok\n")
        receipt, _ = json.JSONDecoder().raw_decode(context.prompt.split(heading, 1)[1])
        (entry,) = receipt["files"]
        assert entry["path"] == _OUTPUT
        content = path.read_bytes()
        assert entry["sha256"] == hashlib.sha256(content).hexdigest()
        assert (entry["start_byte"], entry["end_byte"]) == (0, len(content))
        assert receipt["snapshot_id"] == inspection["snapshot_id"]
        self.observations.append((context.node_id, context.execution_id, content, receipt))
        alias = next(
            key
            for key, identity in packet["evidence_aliases"].items()
            if identity == receipt["file_state_record_id"]
        )
        failed = content[5001:] != b"quota: ok\n"
        return {
            "decision": {
                "findings": [
                    {
                        "obligation": item["alias"],
                        "grade": "F" if failed else "A",
                        "reason": "Defect at offset 5001 in quota result."
                        if failed
                        else "Quota result is correct.",
                        "evidence": [alias],
                    }
                    for item in packet["obligations"]
                ]
            }
        }


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
@pytest.mark.timeout(180)
async def test_full_spec_review_reads_exact_oversized_candidate_and_rejects_late_defect(
    tmp_path: Path, canonical_qualification: Any
) -> None:
    other = tmp_path / "other"
    factory = _LargeCandidateFactory(other / _OUTPUT)
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-one",
        factory_override=factory,
    )
    try:
        await asyncio.to_thread(
            subprocess.run, ["git", "clone", "-q", str(harness.repo), str(other)], check=True
        )
        factory.other.parent.mkdir(parents=True, exist_ok=True)
        factory.other.write_bytes(b"#" * 5_000 + b"\nquota: ok\n")
        run_id = await harness.create_and_start(
            feature_spec_content=_SPEC.read_text(),
            acceptance_command=f"test -s {_OUTPUT}",
        )
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        response = await harness.client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        assert response.json()["status"] == "completed", (response.json(), outcome)
        assert len(factory.observations) == 3, (run_id, factory.observations)
        events = await harness.events(run_id)
        assert [item[2][5001:] for item in factory.observations] == [
            b"quota: broken\n",
            b"quota: ok\n",
            b"quota: ok\n",
        ]
        for _, execution, _, receipt in factory.observations:
            event = next(
                event
                for event in events
                if event.payload.get("trigger") == "runtime_start_acknowledged"
                and event.payload.get("prompt_summary", {}).get("lease", {}).get("execution_id")
                == execution
            )
            assert event.payload["prompt_summary"]["candidate_reads"] == receipt
        reports = [
            event.payload
            for event in events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "verification_report"
            and event.payload["candidate_id"].startswith("candidate-core-")
        ]
        assert [item["outcome"] for item in reports] == ["failed", "passed", "passed"]
        assert all(
            receipt["file_state_record_id"] in report["evaluated_record_ids"]
            for (*_, receipt), report in zip(factory.observations, reports, strict=True)
        )
        assert (
            Path(response.json()["worktree_path"]) / _OUTPUT
        ).read_bytes() == factory.other.read_bytes()
        final_node, _, _, receipt = factory.observations[-1]
        detail = await harness.client.get(
            f"/api/runs/{run_id}/graph/nodes/{final_node}?payload_mode=full"
        )
        assert (
            detail.status_code == 200
            and detail.json()["prompt_summary"]["candidate_reads"] == receipt
        )
        assert not harness.process_registry.has_run_owners(run_id)
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
@pytest.mark.timeout(180)
async def test_audit_receives_and_requires_the_original_handoff_and_each_dependent_revision(
    tmp_path: Path, canonical_qualification: Any
) -> None:
    revisions = 3
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-dependent",
        factory_override=_DependentRepairFactory(revisions),
    )
    try:
        run_id = await harness.create_and_start(acceptance_command=f"grep -qx done {_OUTPUT}")
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        public = await harness.client.get(f"/api/runs/{run_id}")
        assert public.status_code == 200
        async with harness.app.state.session_factory() as session:
            events = await GraphEventStore(session).read_run_projection(run_id)
        (tmp_path / "recorded-events.json").write_text(
            json.dumps([event.model_dump(mode="json") for event in events]), encoding="utf-8"
        )
        assert public.json()["status"] == "completed", (public.json(), outcome)
        projection = build_projection(events)
        records = output_record_payloads_view(projection)
        states = file_state_records_view(projection)
        candidates = [records[f"candidate-api-{i}"] for i in range(1, revisions + 1)]
        worker = candidates[-1].producer_node_id
        leases = [
            event
            for event in events
            if event.event_type == "lease_granted" and event.payload["node_id"] == worker
        ]
        openings = [event for event in events if event.event_type == "task_revision_opened"]
        assert len(leases) == revisions and len(openings) == revisions - 1
        audit = next(
            ctx
            for ctx in harness.factory.execution_contexts
            if (node_payload_view(projection, ctx.node_id) or {}).get("semantic_stage")
            == "final_audit"
        )
        heading = "Accepted predecessor handoffs:\n"
        assert heading in audit.prompt, (run_id, audit.execution_id)
        handoffs, _ = json.JSONDecoder().raw_decode(audit.prompt.split(heading, 1)[1])
        (handoff,) = handoffs
        assert handoff["predecessor_candidate_record_id"] == "candidate-core-1"
        assert len(handoff["predecessor_check_record_ids"]) == 2
        assert handoff["dependent_candidate_record_id"] == candidates[-1].record_id
        assert handoff["dependent_lease_granted_position"] == leases[-1].position
        chain = handoff["dependent_lineage"]
        assert len(chain) == revisions
        base = handoff["predecessor_snapshot_id"]
        for index, (candidate, lease, hop) in enumerate(
            zip(candidates, leases, chain, strict=True)
        ):
            state = states[candidate.file_state_record_ids[0]]
            assert hop["candidate_record_id"] == candidate.record_id
            assert hop["file_state_record_id"] == state.record_id
            assert hop["execution_id"] == lease.payload["execution_id"]
            assert hop["lease_granted_position"] == lease.position
            assert hop["base_snapshot_id"] == base == state.base_snapshot_id
            assert hop["snapshot_id"] == state.snapshot_id
            if index:
                assert hop["revision_opened_position"] == openings[index - 1].position
                assert (
                    hop["revision_source_record_ids"]
                    == openings[index - 1].payload["source_record_ids"]
                )
            base = state.snapshot_id
        assert handoffs == [
            item.model_dump(mode="json")
            for item in final_audit_predecessor_handoffs(projection, audit.node_id)
        ]
        packet = _scripted_decision_evidence(audit.prompt, verifier=True)
        assert packet["candidate_record_ids"] == [candidates[-1].record_id]
        assert {c.record_id for c in candidates[:-1]}.isdisjoint(
            packet["evidence_aliases"].values()
        )
        gate = next(
            key for key, kind in node_kinds_view(projection).items() if kind == "final_gate"
        )
        assert not semantic_final_gate_blockers(projection, gate)
        # Replaying a different lease over identical file bytes cannot authorize a fresh audit.
        for broken in [*leases, *openings]:
            corrupt = broken.model_copy(
                update={"payload": {**broken.payload, "base_snapshot_id": "different-authority"}}
            )
            replay = build_projection([corrupt if event is broken else event for event in events])
            with pytest.raises(DecisionContractResolutionError, match="handoff"):
                resolve_verification_decision_context(replay, audit.node_id)
            assert semantic_final_gate_blockers(replay, gate)
        middle = candidates[1]
        for record_id in [
            middle.record_id,
            middle.file_state_record_ids[0],
            openings[0].payload["source_record_ids"][0],
        ]:
            damaged = build_projection(
                [
                    event
                    for event in events
                    if not (
                        event.event_type in {"output_record_accepted", "file_state_accepted"}
                        and event.payload.get("record_id") == record_id
                    )
                ]
            )
            with pytest.raises(DecisionContractResolutionError, match="handoff"):
                resolve_verification_decision_context(damaged, audit.node_id)
        checkout = Path(public.json()["worktree_path"])
        assert await asyncio.to_thread(get_head_tree, checkout) == state.git.tree_sha
        assert (checkout / _OUTPUT).read_text().endswith("done\n")
        assert not harness.process_registry.has_run_owners(run_id)
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
@pytest.mark.timeout(180)
async def test_decision_unit_revision_releases_successor_with_accepted_evidence(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    """A17 must reach both fresh recipients before the repaired core can release its dependent."""
    harness = await _make_joined_harness(
        tmp_path,
        canonical_qualification,
        scenario="decision-unit_revision",
        factory_override=_SingleFindingFactory("unit_revision"),
    )
    try:
        run_id = await harness.create_and_start(
            acceptance_command=f"grep -qx 'decision-smoke: core' {_OUTPUT}",
            hidden_oracle_command=(
                "grep -q decision-smoke docs/graph-approach/decision-smoke-output.txt"
            ),
        )
        await harness.drain_start(run_id)
        outcome = await harness.wait_driver(run_id)
        public = await harness.client.get(f"/api/runs/{run_id}")
        assert public.status_code == 200, public.text
        assert public.json()["status"] == "completed", (public.json(), outcome)
        assert outcome is not None and outcome.completed is True

        fresh_controller = GraphController(
            harness.app.state.session_factory,
            FakeClock(),
            SequentialIdGenerator(),
            auto_dispatch=False,
        )
        projection = await fresh_controller.read_projection(run_id)
        units = task_units_view(projection)
        assert len(units) == 2, units
        core_id, core_facts = next(
            (unit_id, facts)
            for unit_id, facts in units.items()
            if (node_payload_view(projection, facts.unit.worker_node_id) or {}).get(
                "declared_batch_id"
            )
            == "core"
        )
        core = core_facts.unit
        api = next(facts.unit for unit_id, facts in units.items() if unit_id != core_id)
        assert core.revision == 2, core
        assert core.accepted_candidate_id == "candidate-core-2"
        assert api.accepted_candidate_id == "candidate-api-1"
        assert all(
            facts.unit.status == "closed" and facts.task_state == "accepted"
            for facts in units.values()
        )
        events = await harness.events(run_id)
        (tmp_path / "recorded-events.json").write_text(
            json.dumps([event.model_dump(mode="json") for event in events]), encoding="utf-8"
        )
        replayed = build_projection(events)
        assert task_units_view(replayed) == units
        assert input_bindings_view(replayed) == input_bindings_view(projection)
        assert task_region_snapshot_authority_view(replayed) == (
            task_region_snapshot_authority_view(projection)
        )
        revision = next(
            event
            for event in events
            if event.event_type == "task_revision_opened" and event.payload["unit_id"] == core_id
        )
        close = next(
            event
            for event in events
            if event.event_type == "task_unit_closed" and event.payload["unit_id"] == core_id
        )
        assert revision.payload["base_candidate_id"] == "candidate-core-1"
        assert revision.payload["next_candidate_id"] == core.accepted_candidate_id
        records = output_record_payloads_view(projection)
        file_states = file_state_records_view(projection)
        first_candidate = records["candidate-core-1"]
        accepted_candidate = records["candidate-core-2"]
        first_file = file_states[first_candidate.file_state_record_ids[0]]
        accepted_file = file_states[accepted_candidate.file_state_record_ids[0]]
        assert revision.payload["base_snapshot_id"] == first_file.snapshot_id
        assert accepted_file.base_snapshot_id == first_file.snapshot_id
        worker_contexts = [
            ctx for ctx in harness.factory.contexts if ctx.node_id == core.worker_node_id
        ]
        assert len(worker_contexts) == 2
        assert worker_contexts[1].base_snapshot_id == first_file.snapshot_id
        verifier_id = next(
            node
            for node in core.evaluator_node_ids
            if node_kinds_view(projection)[node] == "verifier"
        )
        check_id = next(
            node for node in core.evaluator_node_ids if node_kinds_view(projection)[node] == "check"
        )
        verifier_contexts = [ctx for ctx in harness.factory.contexts if ctx.node_id == verifier_id]
        assert len(verifier_contexts) == 2
        for contexts in (worker_contexts, verifier_contexts):
            assert (
                contexts[0].node_payload["reliable_plan_assignment_carrier"]
                == contexts[1].node_payload["reliable_plan_assignment_carrier"]
            )
            assert (
                contexts[0].node_payload["runner_model_override"]
                == contexts[1].node_payload["runner_model_override"]
            )
        assert (
            worker_contexts[0].node_payload["runner_model_override"]
            != verifier_contexts[0].node_payload["runner_model_override"]
        )
        first_report = next(
            record
            for record in records.values()
            if record.record_type == "verification_report"
            and record.producer_node_id == verifier_id
            and record.candidate_id == "candidate-core-1"
        )
        accepted_report = next(
            record
            for record in records.values()
            if record.record_type == "verification_report"
            and record.producer_node_id == verifier_id
            and record.candidate_id == "candidate-core-2"
        )
        worker_detail = await harness.client.get(
            f"/api/runs/{run_id}/graph/nodes/{core.worker_node_id}?payload_mode=full"
        )
        assert worker_detail.status_code == 200, worker_detail.text
        public_snapshot = worker_detail.json()["snapshot_authority"]["accepted_snapshot"]
        assert public_snapshot["candidate_id"] == accepted_candidate.candidate_id
        assert public_snapshot["snapshot_id"] == accepted_file.snapshot_id
        assert public_snapshot["verification_record_id"] == accepted_report.record_id
        graph_readback = await harness.client.get(f"/api/runs/{run_id}/graph")
        assert graph_readback.status_code == 200, graph_readback.text
        assert graph_readback.json()["task_states"][core_id] == "accepted"
        first_check = next(
            record
            for record in records.values()
            if record.record_type == "check_result"
            and record.producer_node_id == check_id
            and record.candidate_id == "candidate-core-1"
        )
        accepted_check = next(
            record
            for record in records.values()
            if record.record_type == "check_result"
            and record.producer_node_id == check_id
            and record.candidate_id == "candidate-core-2"
        )
        assert (first_report.outcome, accepted_report.outcome) == ("failed", "passed")
        assert first_check.value.status == accepted_check.value.status == "passed"
        assert [(g.requirement_id, g.grade) for g in first_report.value.grades] == [
            ("dynamic_feature_acceptance", "A")
        ]
        assert revision.payload["source_record_ids"] == [first_report.record_id]
        assert first_check.candidate_record_ids == [first_candidate.record_id]
        assert accepted_check.candidate_record_ids == [accepted_candidate.record_id]
        assert {
            accepted_candidate.record_id,
            accepted_file.record_id,
            accepted_check.record_id,
        } <= set(accepted_report.evaluated_record_ids)
        revision_heading = "Previous review packet:\n"
        review_prompts = [
            context.prompt
            for context in harness.factory.execution_contexts
            if context.node_id == verifier_id
        ]
        assert len(review_prompts) == 2
        revised_prompt = review_prompts[1]
        assert revision_heading in revised_prompt
        assert (
            sum(
                revision_heading in context.prompt for context in harness.factory.execution_contexts
            )
            == 1
        )
        for rule in (
            "claims from the last review to re-test",
            "The previous verdict is not.",
            "Drop a prior finding when no current obligation covers it.",
            "Submit only the offered obligations.",
            "resolved, still open, or regressed",
            "Grade the full rubric again",
        ):
            assert rule in revised_prompt
        revision_packet, _ = json.JSONDecoder().raw_decode(
            revised_prompt.split(revision_heading, maxsplit=1)[1]
        )
        assert revision_packet["revision"] == {
            "number": 2,
            "of": core.revision_budget,
            "previous_candidate_id": first_candidate.record_id,
        }
        judgment_id = first_report.value.judgment_artifact_record_id
        assert judgment_id is not None
        judgment_record = records[judgment_id]
        assert isinstance(judgment_record, SemanticArtifactRecord)
        judgment = VerificationJudgmentArtifact.model_validate(judgment_record.value.content)
        assert [item.grade for item in judgment.findings] == ["A", "F", "A"]
        # Node acceptance grades are preserved in the typed judgment rather than projected
        # to the requirement-only grades of the verification report.
        obligation = next(
            item for item in judgment.obligations if item.source_field == "acceptance"
        )
        grade = next(item for item in judgment.findings if item.obligation == obligation.alias)
        assert grade.grade == "F"
        assert grade.reason == _REASON
        assert [judgment.evidence_aliases[key] for key in grade.evidence] == [
            first_candidate.record_id
        ]
        rubric = next(item for item in judgment.obligations if item.source_field == "rubric")
        assert rubric.text == obligation.text and rubric.alias != obligation.alias
        (prior,) = revision_packet["previous_findings"]
        assert prior["record_id"] == first_report.record_id
        assert prior["judgment_record_id"] == judgment_id
        assert {
            "source_record_or_node_identity": obligation.source_record_or_node_identity,
            "source_field": obligation.source_field,
            "index": obligation.index,
            "text": obligation.text,
            "minimum_grade": obligation.minimum_grade,
            "grade": grade.grade,
            "reason": grade.reason,
        } in prior["failing_grades"]
        assert len(prior["failing_grades"]) == 1
        executions = {ctx.execution_id: ctx for ctx in harness.factory.execution_contexts}
        repair_prompt = executions[worker_contexts[1].execution_id].prompt
        assert _worker_revision(repair_prompt)["findings"] == [prior]
        assert _REASON not in executions[worker_contexts[0].execution_id].prompt
        revised_evidence = _scripted_decision_evidence(revised_prompt, verifier=True)
        assert revised_evidence["candidate_record_ids"] == [accepted_candidate.record_id]
        earlier_records = {
            judgment_id,
            first_report.record_id,
            first_candidate.record_id,
            first_file.record_id,
            first_check.record_id,
        }
        assert earlier_records.isdisjoint(revised_evidence["evidence_aliases"].values())
        assert earlier_records.isdisjoint(accepted_report.evaluated_record_ids)
        accepted_judgment_id = accepted_report.value.judgment_artifact_record_id
        assert accepted_judgment_id is not None and accepted_judgment_id != judgment_id
        accepted_artifact = records[accepted_judgment_id]
        assert isinstance(accepted_artifact, SemanticArtifactRecord)
        accepted_judgment = VerificationJudgmentArtifact.model_validate(
            accepted_artifact.value.content
        )
        assert [item.grade for item in accepted_judgment.findings] == ["A", "A", "A"]
        for item in accepted_judgment.findings:
            assert [accepted_judgment.evidence_aliases[key] for key in item.evidence] == [
                accepted_candidate.record_id
            ]
        verifier_detail = await harness.client.get(
            f"/api/runs/{run_id}/graph/nodes/{verifier_id}?payload_mode=full"
        )
        assert verifier_detail.status_code == 200, verifier_detail.text
        verifier_summary = verifier_detail.json()["prompt_summary"]
        assert verifier_summary["packet_keys"] == [
            "answer_schema",
            "available_choices",
            "bound_evidence",
            "question",
        ]
        assert "verification_decision_packet" in verifier_summary["prompt_sections"]
        assert "previous_findings" in verifier_summary["prompt_sections"]
        assert "rubric" not in verifier_summary["prompt_sections"]
        assert verifier_summary["decision_evidence"]["candidate_record_ids"] == [
            accepted_candidate.record_id
        ]
        assert verifier_summary["decision_evidence"]["mandatory_check_record_ids"] == [
            accepted_check.record_id
        ]
        # The durable event envelope also has storage metadata (e.g. a version
        # for unversioned records). Use the production checkpoint rebuild reader.
        async with harness.app.state.session_factory() as session:
            retained = await GraphEventStore(session).read_run_projection(run_id)
        for dispatch, summary in (
            (worker_contexts[1], worker_detail.json()["prompt_summary"]),
            (verifier_contexts[1], verifier_summary),
        ):
            delivered = executions[dispatch.execution_id].prompt
            assert summary["lease"]["execution_id"] == dispatch.execution_id
            assert summary["runner_prompt_sha256"] == hashlib.sha256(delivered.encode()).hexdigest()
            assert summary["revision_feedback"]["judgment_record_ids"] == [judgment_id]
            # Re-render from accepted events at each original handoff. Never reuse
            # the live projection, a later candidate, or the cached execution JSON.
            prefix = [event for event in retained if event.position <= dispatch.graph_position]
            restored = replace(
                dispatch,
                graph_projection=build_projection(prefix),
                graph_events=prefix,
                prepared_execution_json=None,
                prepared_prompt_summary_json=None,
            )
            assert delivered.endswith(render_graph_node_prompt(restored))
            assert (
                summarize_graph_node_prompt(restored)["runner_prompt_sha256"]
                == (summary["runner_prompt_sha256"])
            )
        successor_context = next(
            ctx
            for ctx in harness.factory.contexts
            if ctx.node_payload.get("semantic_stage") == "successor_planning"
            and ctx.base_snapshot_id == accepted_file.snapshot_id
        )
        assert successor_context.graph_position > close.position
        api_context = next(
            ctx for ctx in harness.factory.contexts if ctx.node_id == api.worker_node_id
        )
        assert api_context.graph_position > close.position
        final_check = next(
            record
            for record in records.values()
            if record.record_type == "check_result"
            and (node_payload_view(projection, record.producer_node_id) or {}).get("semantic_stage")
            == "final_acceptance"
        )
        final_audit = next(
            record
            for record in records.values()
            if record.record_type == "verification_report"
            and (node_payload_view(projection, record.producer_node_id) or {}).get("semantic_stage")
            == "final_audit"
        )
        assert final_check.value.status == "passed"
        api_candidate = records["candidate-api-1"]
        api_report = next(
            record
            for record in records.values()
            if record.record_type == "verification_report"
            and record.candidate_id == api_candidate.record_id
            and record.producer_node_id in api.evaluator_node_ids
        )
        api_judgment = records[api_report.value.judgment_artifact_record_id]
        assert isinstance(api_judgment, SemanticArtifactRecord)
        # The dependent batch didn't declare separate review points.
        assert [
            item.source_field
            for item in VerificationJudgmentArtifact.model_validate(
                api_judgment.value.content
            ).obligations
        ] == ["value.text", "acceptance"]
        api_file = file_states[api_candidate.file_state_record_ids[0]]
        assert api_file.git is not None
        assert api_file.git.commit_sha and api_file.git.tree_sha
        assert accepted_file.snapshot_id != api_file.snapshot_id
        assert final_check.value.execution_snapshot_id == api_file.snapshot_id
        assert final_check.value.execution_snapshot_ref == api_file.git.ref
        assert {accepted_file.record_id, api_file.record_id} <= set(
            final_check.file_state_record_ids
        )
        assert accepted_report.record_id in final_check.verification_report_record_ids
        assert accepted_candidate.record_id in final_check.candidate_record_ids
        assert first_report.record_id not in final_check.evaluated_record_ids
        assert first_candidate.record_id not in final_check.evaluated_record_ids
        assert (
            final_audit.outcome == "passed"
            and accepted_report.record_id in final_audit.evaluated_record_ids
        )
        audit_context = next(
            ctx
            for ctx in harness.factory.execution_contexts
            if ctx.node_id == final_audit.producer_node_id
        )
        handoff_heading = "Accepted predecessor handoffs:\n"
        assert handoff_heading in audit_context.prompt
        handoffs, _ = json.JSONDecoder().raw_decode(
            audit_context.prompt.split(handoff_heading, 1)[1]
        )
        (handoff,) = handoffs
        api_lease = next(
            event
            for event in events
            if event.event_type == "lease_granted"
            and event.payload["node_id"] == api.worker_node_id
        )
        assert handoff["predecessor_candidate_record_id"] == accepted_candidate.record_id
        assert handoff["predecessor_file_state_record_id"] == accepted_file.record_id
        assert handoff["predecessor_verification_record_id"] == accepted_report.record_id
        assert handoff["predecessor_check_record_ids"] == [accepted_check.record_id]
        assert handoff["predecessor_snapshot_id"] == accepted_file.snapshot_id
        assert handoff["dependent_candidate_record_id"] == api_candidate.record_id
        assert handoff["dependent_lease_granted_position"] == api_lease.position
        assert handoff["dependent_lease_base_snapshot_id"] == api_lease.payload["base_snapshot_id"]
        assert handoff["dependent_file_state_base_snapshot_id"] == api_file.base_snapshot_id
        assert accepted_check.graph_position is not None
        assert (
            accepted_check.graph_position
            < handoff["predecessor_verification_passed_position"]
            <= handoff["dependent_input_bound_position"]
            < handoff["dependent_lease_granted_position"]
        )
        assert all(record_id not in json.dumps(handoff) for record_id in earlier_records)
        audit_evidence = _scripted_decision_evidence(audit_context.prompt, verifier=True)
        assert audit_evidence["batch_assessment"] is None
        assert audit_evidence["candidate_record_ids"] == [api_candidate.record_id]
        assert [item["record_id"] for item in audit_evidence["mandatory_check_receipts"]] == [
            final_check.record_id
        ]
        assert accepted_check.record_id not in audit_evidence["evidence_aliases"].values()
        audit_detail = await harness.client.get(
            f"/api/runs/{run_id}/graph/nodes/{final_audit.producer_node_id}?payload_mode=full"
        )
        assert audit_detail.status_code == 200, audit_detail.text
        assert (
            "accepted_predecessor_handoffs"
            in audit_detail.json()["prompt_summary"]["prompt_sections"]
        )

        stale_base_lease = api_lease.model_copy(
            update={"payload": {**api_lease.payload, "base_snapshot_id": first_file.snapshot_id}}
        )
        assert final_audit_predecessor_handoffs(projection, final_audit.producer_node_id)
        stale_lease_projection = build_projection(
            [
                stale_base_lease if event.position == api_lease.position else event
                for event in retained
            ]
        )
        assert not final_audit_predecessor_handoffs(
            stale_lease_projection, final_audit.producer_node_id
        )
        assert completion_decision_passed(projection)
        checkout = Path(public.json()["worktree_path"])
        branch = await harness.client.get(f"/api/runs/{run_id}/branch-status")
        assert branch.status_code == 200, branch.text
        assert branch.json()["merge_disposition"]["status"] == "ready", branch.text
        assert await asyncio.to_thread(get_head_tree, checkout) == api_file.git.tree_sha
        assert (checkout / _OUTPUT).read_bytes() == (
            _REPAIRED + f"{api.worker_node_id}: decision-smoke\n".encode()
        )
        assert not any(
            event.event_type == "node_created"
            and event.payload.get("semantic_stage") == "corrective_work"
            for event in events
        )
        assert not any(
            lease.state in {"active", "suspended"} for lease in leases_view(projection).values()
        )
        assert not harness.process_registry.has_run_owners(run_id)
    finally:
        await harness.close()
