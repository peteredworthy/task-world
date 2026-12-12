"""Run from the repository root with uv run python - < docs/reviews/backend-recovery/audit/observe.py.

These are scripted decision-v1 infrastructure controls. The fixture embeds a
routine and supplies qualification grants. It cannot qualify the named launch.
"""

import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from typing import Any

from orchestrator.git import get_head_tree
from orchestrator.graph import (
    build_projection,
    completion_decision_passed,
    final_audit_predecessor_handoffs,
    leases_view,
    node_payload_view,
)
from orchestrator.graph_runtime import GraphEventStore
from tests.integration import test_graph_decision_unit_product_path as decision
from tests.integration import test_graph_sequential_product_path as joined

HERE = Path("docs/reviews/backend-recovery/audit")


async def observe(root: Path, qualification: Any, case: str) -> dict[str, Any]:
    root.mkdir()
    output = decision._OUTPUT
    options = {}
    if case == "oversize":
        other = root / "elsewhere"
        factory = decision._LargeCandidateFactory(other / output)
        scenario = "decision-one"
        command = f"test -s {output}"
        options["feature_spec_content"] = decision._SPEC.read_text()
    elif case == "A2":
        factory = decision._SingleFindingFactory("unit_revision")
        scenario = "decision-unit_revision"
        command = f"grep -qx 'decision-smoke: core' {output}"
    else:
        factory = decision._DependentRepairFactory(int(case[-1]))
        scenario = "decision-dependent"
        command = f"grep -qx done {output}"
    h = await joined._make_joined_harness(
        root, qualification, scenario=scenario, factory_override=factory
    )
    try:
        if isinstance(factory, decision._LargeCandidateFactory):
            await asyncio.to_thread(
                subprocess.run, ["git", "clone", "-q", str(h.repo), str(other)], check=True
            )
            factory.other.parent.mkdir(exist_ok=True, parents=True)
            factory.other.write_bytes(b"#" * 5000 + b"\nquota: ok\n")
        run_id = await h.create_and_start(acceptance_command=command, **options)
        await h.drain_start(run_id)
        await h.wait_driver(run_id)
        run = await h.client.get(f"/api/runs/{run_id}")
        branch = await h.client.get(f"/api/runs/{run_id}/branch-status")
        assert run.status_code == branch.status_code == 200
        assert run.json()["status"] == "completed", run.text
        assert branch.json()["merge_disposition"]["status"] == "ready"
        async with h.app.state.session_factory() as session:
            events = await GraphEventStore(session).read_run_projection(run_id)
        projection = build_projection(events)
        (audit,) = [
            c
            for c in factory.execution_contexts
            if (node_payload_view(projection, c.node_id) or {}).get("semantic_stage")
            == "final_audit"
        ]
        detail = await h.client.get(
            f"/api/runs/{run_id}/graph/nodes/{audit.node_id}?payload_mode=full"
        )
        assert detail.status_code == 200
        summary = detail.json()["prompt_summary"]
        assert summary["runner_prompt_sha256"] == hashlib.sha256(audit.prompt.encode()).hexdigest()
        assert completion_decision_passed(projection)
        assert not h.process_registry.has_run_owners(run_id)
        assert not any(
            lease.state in {"active", "suspended"} for lease in leases_view(projection).values()
        )
        checkout = Path(run.json()["worktree_path"])
        result = {
            "run_id": run_id,
            "create": 201,
            "start": 202,
            "status": run.json()["status"],
            "branch": branch.json()["merge_disposition"]["status"],
            "head_tree": await asyncio.to_thread(get_head_tree, checkout),
            "output_sha256": hashlib.sha256((checkout / output).read_bytes()).hexdigest(),
            "audit_execution": audit.execution_id,
            "audit_prompt_sha256": summary["runner_prompt_sha256"],
            "position": events[-1].position,
            "active_leases_or_processes": False,
            "verdicts": [
                [e.payload["candidate_id"], e.payload["outcome"]]
                for e in events
                if e.event_type == "output_record_accepted"
                and e.payload.get("record_type") == "verification_report"
            ],
        }
        if isinstance(factory, decision._LargeCandidateFactory):
            result["spec_sha256"] = hashlib.sha256(decision._SPEC.read_bytes()).hexdigest()
            result["reads"] = [
                {"execution": execution, "from_byte_5001": data[5001:].decode(), "receipt": receipt}
                for _, execution, data, receipt in factory.observations
            ]
            assert [r["from_byte_5001"] for r in result["reads"]] == [
                "quota: broken\n",
                "quota: ok\n",
                "quota: ok\n",
            ]
            assert summary["candidate_reads"] == result["reads"][-1]["receipt"]
            assert summary["candidate_reads"]["tree_sha"] == result["head_tree"]
        else:
            handoffs, _ = json.JSONDecoder().raw_decode(
                audit.prompt.split("Accepted predecessor handoffs:\n", 1)[1]
            )
            assert handoffs == [
                link.model_dump(mode="json")
                for link in final_audit_predecessor_handoffs(projection, audit.node_id)
            ]
            (handoff,) = handoffs
            chain = handoff["dependent_lineage"]
            assert handoff["predecessor_snapshot_id"] == chain[0]["base_snapshot_id"]
            assert len(chain) == (1 if case == "A2" else int(case[-1]))
            assert all(a["snapshot_id"] == b["base_snapshot_id"] for a, b in zip(chain, chain[1:]))
            assert chain[-1]["tree_sha"] == result["head_tree"]
            result["delivered_handoff"] = handoff
        return result
    finally:
        await h.close()


async def main() -> None:
    evaluation = joined.ReliablePlanEvaluationConfig.model_validate_json(
        joined.QUALIFICATION_FIXTURE.read_text()
    )
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        qualification = await joined.run_reliable_plan_product_path_scenarios(
            evaluation.scenario_manifest, root=root / "qualification"
        )
        assert qualification.qualification.qualified
        for case in ("B2", "oversize", "A2", "B3"):
            receipt = await observe(root / case, qualification, case)
            print(case, receipt["run_id"], receipt["status"], flush=True)
            (HERE / f"{case}.json").write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
