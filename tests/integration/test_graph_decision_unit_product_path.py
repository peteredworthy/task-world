"""Decision-built task units exercised through the public graph runtime."""

from pathlib import Path
from typing import Any
import json

import pytest

from orchestrator.graph import (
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
    SemanticArtifactRecord,
    task_region_snapshot_authority_view,
    task_units_view,
    VerificationJudgmentArtifact,
)
from orchestrator.graph_runtime import GraphController
from tests.integration.test_graph_sequential_product_path import (
    _make_joined_harness,
    _scripted_decision_evidence,
)

pytest_plugins = ("tests.integration.test_graph_sequential_product_path",)


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.xdist_group("sequential-canonical-qualification")
@pytest.mark.timeout(180)
async def test_decision_unit_revision_releases_successor_with_accepted_evidence(
    tmp_path: Path,
    canonical_qualification: Any,
) -> None:
    """A decision-built unit revises in place before the dependent batch runs."""
    harness = await _make_joined_harness(
        tmp_path, canonical_qualification, scenario="decision-unit_revision"
    )
    try:
        run_id = await harness.create_and_start(
            acceptance_command="test -f docs/graph-approach/decision-smoke-output.txt",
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
            f"/api/runs/{run_id}/graph/nodes/{core.worker_node_id}"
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
        # Node acceptance grades are preserved in the typed judgment rather than projected
        # to the requirement-only grades of the verification report.
        obligation = next(
            item for item in judgment.obligations if item.source_field == "acceptance"
        )
        grade = next(item for item in judgment.findings if item.obligation == obligation.alias)
        assert grade.grade == "F"
        prior = revision_packet["previous_findings"][0]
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
        revised_evidence = _scripted_decision_evidence(revised_prompt, verifier=True)
        assert revised_evidence["candidate_record_ids"] == [accepted_candidate.record_id]
        earlier_records = {first_report.record_id, first_candidate.record_id, first_check.record_id}
        assert earlier_records.isdisjoint(revised_evidence["evidence_aliases"].values())
        assert earlier_records.isdisjoint(accepted_report.evaluated_record_ids)
        verifier_detail = await harness.client.get(
            f"/api/runs/{run_id}/graph/nodes/{verifier_id}?payload_mode=full"
        )
        assert verifier_detail.status_code == 200, verifier_detail.text
        assert "previous_findings" in verifier_detail.json()["prompt_summary"]["prompt_sections"]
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
        stale_lease_projection = build_projection(
            [stale_base_lease if event is api_lease else event for event in events]
        )
        assert not final_audit_predecessor_handoffs(
            stale_lease_projection, final_audit.producer_node_id
        )
        assert completion_decision_passed(projection)
        checkout = Path(public.json()["worktree_path"])
        assert (checkout / "docs/graph-approach/decision-smoke-output.txt").read_text(
            encoding="utf-8"
        ).count("decision-smoke") == 3
        assert not any(
            event.event_type == "node_created"
            and event.payload.get("semantic_stage") == "corrective_work"
            for event in events
        )
        assert not any(lease.state == "active" for lease in leases_view(projection).values())
        assert not harness.process_registry.has_run_owners(run_id)
    finally:
        await harness.close()
