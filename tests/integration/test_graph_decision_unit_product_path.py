"""Decision-built task units exercised through the public graph runtime.

Both runs start from an accepted history. `tests/unit/test_decision_unit_delivery.py`
proves the rules of revision, handoff and final acceptance on the pure kernel.
"""

import asyncio
import base64
from collections.abc import Callable
import hashlib
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from orchestrator.git import get_head_tree
from orchestrator.graph import build_projection, completion_decision_passed, task_units_view
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.runners import ExecutionContext, seed_default_agents
from tests.integration.prepared_journeys import ProgramApp
from tests.integration.test_graph_sequential_product_path import (
    _DecisionRecordingFactory,
    _JoinedHarness,
    _make_joined_harness,
    _scripted_decision_evidence,
)
from tests.unit.graph_decision_harness import (
    DecisionRun,
    batch,
    findings,
    findings_for,
    json_after,
    stage,
    standard,
)
from tests.unit.graph_program_harness import Agent, Turn
from tests.unit.test_packet_repair_native import expand_fact_references

_OUTPUT = "docs/graph-approach/decision-smoke-output.txt"
_DRAFT = b"decision-smoke: header\ndecision-smoke: draft\n"
_REPAIRED = b"decision-smoke: header\ndecision-smoke: core\n"
_REASON = "Probe A17 found the missing core contribution."
_SPEC = Path(__file__).parents[2] / "docs/graph-approach/complete/big-comparison/spec.md"
_BROKEN_QUOTA = b"#" * 5_000 + b"\nquota: broken\n"
_FIXED_QUOTA = b"#" * 5_000 + b"\nquota: ok\n"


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


async def _adopt(
    harness: _JoinedHarness,
    agent: Agent,
    until: Callable[[DecisionRun], bool],
    *,
    acceptance: str,
    specification: str = "Produce the decision-smoke output.",
) -> tuple[ProgramApp, DecisionRun]:
    """Create a run over the API whose accepted past is `agent`'s work so far."""
    history = (
        DecisionRun(
            seed_files={
                str(path.relative_to(harness.repo)): path.read_bytes()
                for path in harness.repo.rglob("*")
                if path.is_file() and ".git" not in path.parts
            },
            specification=specification,
            acceptance_command=acceptance,
        )
        .start()
        .advance(agent, until)
    )
    app = ProgramApp(harness, {}, grant=False)
    # The history already holds the qualified plan, so this run needs no grant.
    await app.create(
        {
            "routine_embedded": history.routine.model_dump(mode="json", by_alias=True),
            "repo_name": harness.repo.name,
            "branch": "main",
            "agent_runner_type": "codex_server",
            "agent_runner_config": {"model": "gpt-5.6-luna"},
            "config": history.config,
        }
    )
    async with harness.app.state.session_factory() as session:
        await seed_default_agents(session)  # as server startup does
        await session.commit()
    await app.adopt(history)
    return app, history


class _LargeCandidateReviewer(_DecisionRecordingFactory):
    """Judges the bytes beyond the inline inspection limit in the offered checkout."""

    def __init__(self) -> None:
        super().__init__("one")
        self.review: tuple[ExecutionContext, bytes, dict[str, Any], dict[str, Any]] | None = None
        self.repair: asyncio.Future[str] = asyncio.Future()

    async def _answer(
        self, context: ExecutionContext, *, stage: object, batch: object
    ) -> dict[str, Any]:
        if context.node_kind == "worker":
            self.repair.set_result(context.prompt)
            await asyncio.Event().wait()
        content = (Path(context.working_dir) / _OUTPUT).read_bytes()
        packet = expand_fact_references(_scripted_decision_evidence(context.prompt, verifier=True))
        receipt = json_after(context.prompt, "Exact candidate reads:\n")
        self.review = (context, content, packet, receipt)
        failure = None if content[5001:] == b"quota: ok\n" else "Defect at offset 5001."
        return findings_for(packet, lambda _item: failure, cites=receipt["file_state_record_id"])


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_full_spec_review_reads_exact_oversized_candidate_and_rejects_late_defect(
    tmp_path: Path,
) -> None:
    reviewer = _LargeCandidateReviewer()
    harness = await _make_joined_harness(
        tmp_path, None, scenario="decision-one", factory_override=reviewer
    )

    def write(turn: Turn) -> dict[str, Any]:
        turn.files[_OUTPUT] = _BROKEN_QUOTA
        return {"decision": {"status": "ready", "summary": "Inspect quota support."}}

    try:
        app, history = await _adopt(
            harness,
            standard([batch("core")], worker_core=write),
            lambda run: bool(run.records("check_result")),
            acceptance=f"grep -qx 'quota: ok' {_OUTPUT}",
            specification=_SPEC.read_text(),
        )
        # Other checkouts that hold the corrected bytes must not be read.
        other = tmp_path / "other"
        await asyncio.to_thread(
            subprocess.run, ["git", "clone", "-q", str(harness.repo), str(other)], check=True
        )
        (other / _OUTPUT).parent.mkdir(parents=True, exist_ok=True)
        (other / _OUTPUT).write_bytes(_FIXED_QUOTA)
        worktree = Path((await app.get(""))["worktree_path"])
        (worktree / _OUTPUT).write_bytes(_FIXED_QUOTA)

        repair_prompt = await app.reach(reviewer.repair)

        assert reviewer.review is not None
        context, content, packet, receipt = reviewer.review
        assert content == _BROKEN_QUOTA
        assert Path(context.working_dir) not in {worktree, harness.repo, other}
        assert packet["feature_specification"]["content"] == _SPEC.read_text()
        (inspection,) = packet["candidate_inspections"]
        assert inspection["entries"][0]["unavailable_reason"] == "content_byte_limit"
        (entry,) = receipt["files"]
        assert entry["path"] == _OUTPUT
        assert entry["sha256"] == hashlib.sha256(_BROKEN_QUOTA).hexdigest()
        assert (entry["start_byte"], entry["end_byte"]) == (0, len(_BROKEN_QUOTA))
        assert receipt["snapshot_id"] == inspection["snapshot_id"]
        node = await app.get(f"/graph/nodes/{context.node_id}?payload_mode=full")
        assert node["prompt_summary"]["candidate_reads"] == receipt
        (report,) = [
            event.payload
            for event in (await app.events())[len(history.events) :]
            if event.payload.get("record_type") == "verification_report"
        ]
        assert (report["candidate_id"], report["outcome"]) == ("candidate-core-1", "failed")
        assert receipt["file_state_record_id"] in report["evaluated_record_ids"]
        assert "Defect at offset 5001." in repair_prompt
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_decision_unit_revision_releases_successor_with_accepted_evidence(
    tmp_path: Path,
) -> None:
    """The dependent builds on the repaired core, and only that tree is accepted.

    `scripts/backend_recovery` runs this test as a control and reads
    `recorded-events.json` and the finished checkout.
    """
    factory = _SingleFindingFactory("unit_revision")
    harness = await _make_joined_harness(
        tmp_path, None, scenario="decision-unit_revision", factory_override=factory
    )

    def write_core(turn: Turn) -> dict[str, Any]:
        turn.files[_OUTPUT] = _REPAIRED if _OUTPUT in turn.files else _DRAFT
        return {"decision": {"status": "ready", "summary": "Inspect the core output."}}

    def review_core(turn: Turn) -> dict[str, Any]:
        repaired = (
            "candidate-core-2"
            in json_after(turn.prompt, "Verification decision packet:\n")["bound_evidence"][
                "candidate_record_ids"
            ]
        )
        return findings(turn, lambda _item: None if repaired else _REASON)

    def core_accepted_and_successor_planned(run: DecisionRun) -> bool:
        return sum(stage(turn) == "successor_planning" for turn in run.turns) == 2

    try:
        app, history = await _adopt(
            harness,
            standard(
                [batch("core"), batch("api", needs=("core",))],
                worker_core=write_core,
                verifier_core=review_core,
            ),
            core_accepted_and_successor_planned,
            acceptance=f"grep -qx 'decision-smoke: core' {_OUTPUT}",
        )
        await app.start()
        outcome = await harness.wait_driver(app.run_id)
        detail = await app.get("")
        assert detail["status"] == "completed", (detail["last_error"], outcome)
        assert outcome.completed is True
        async with harness.app.state.session_factory() as session:
            events = await GraphEventStore(session).read_run_projection(app.run_id)
        (tmp_path / "recorded-events.json").write_text(
            json.dumps([event.model_dump(mode="json") for event in events]), encoding="utf-8"
        )
        projection = build_projection(events)
        assert completion_decision_passed(projection)

        core = history.records("file_state")[-1]
        assert core["git"]["ref"].endswith(core["snapshot_id"])
        states = {
            event.payload["producer_node_id"]: event.payload
            for event in events
            if event.event_type == "file_state_accepted"
        }
        worker, reviewer, audit = factory.execution_contexts
        api = states[worker.node_id]
        assert api["base_snapshot_id"] == core["snapshot_id"]
        (check,) = [
            event.payload
            for event in events[len(history.events) :]
            if event.payload.get("record_type") == "check_result"
            and event.payload["value"]["command_text"].startswith("grep")
        ]
        assert check["value"]["status"] == "passed"
        assert check["value"]["execution_snapshot_id"] == api["snapshot_id"]
        assert check["value"]["execution_snapshot_ref"] == api["git"]["ref"]
        assert {core["record_id"], api["record_id"]} <= set(check["file_state_record_ids"])
        (handoff,) = json_after(audit.prompt, "Accepted predecessor handoffs:\n")
        assert handoff["predecessor_candidate_record_id"] == "candidate-core-2"
        assert handoff["dependent_candidate_record_id"] == "candidate-api-1"
        packet = _scripted_decision_evidence(audit.prompt, verifier=True)
        assert [item["record_id"] for item in packet["mandatory_check_receipts"]] == [
            check["record_id"]
        ]

        for context, section in (
            (worker, "work_contract"),
            (reviewer, "verification_decision_packet"),
            (audit, "accepted_predecessor_handoffs"),
        ):
            node = await app.get(f"/graph/nodes/{context.node_id}?payload_mode=full")
            summary = node["prompt_summary"]
            assert summary["lease"]["execution_id"] == context.execution_id
            digest = hashlib.sha256(context.prompt.encode()).hexdigest()
            assert summary["runner_prompt_sha256"] == digest
            assert section in summary["prompt_sections"]
        node = await app.get(f"/graph/nodes/{core['producer_node_id']}?payload_mode=full")
        accepted = node["snapshot_authority"]["accepted_snapshot"]
        assert accepted["candidate_id"] == "candidate-core-2"
        assert accepted["snapshot_id"] == core["snapshot_id"]
        reports = [
            record["record_id"]
            for record in history.records("verification_report")
            if record["candidate_id"] == "candidate-core-2"
        ]
        assert [accepted["verification_record_id"]] == reports
        task_states = (await app.get("/graph"))["task_states"]
        assert [task_states[unit] for unit in task_units_view(projection)] == ["accepted"] * 2
        assert (await app.get("/branch-status"))["merge_disposition"]["status"] == "ready"
        worktree = Path(detail["worktree_path"])
        assert await asyncio.to_thread(get_head_tree, worktree) == api["git"]["tree_sha"]
        assert (worktree / _OUTPUT).read_bytes() == (
            _REPAIRED + f"{worker.node_id}: decision-smoke\n".encode()
        )
        assert not harness.process_registry.has_run_owners(app.run_id)
    finally:
        await harness.close()
