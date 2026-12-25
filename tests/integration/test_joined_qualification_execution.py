"""Every joined decision-v1 case, executed as ``POST /api/runs/reliable-plan-qualification`` does."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.graph import canonical_decision_v1_joined_case_manifest
from orchestrator.graph_runtime import run_reliable_plan_joined_cases


@pytest.mark.slow
@pytest.mark.asyncio
async def test_every_joined_case_really_reaches_its_declared_outcome(tmp_path: Path) -> None:
    manifest = canonical_decision_v1_joined_case_manifest()

    result = await run_reliable_plan_joined_cases(manifest, root=tmp_path)

    assert result.qualification.qualified
    observed = {item.case_id: item for item in result.observations}
    assert {case_id: item.outcome for case_id, item in observed.items()} == {
        case.case_id: case.expected_outcome for case in manifest.cases
    }
    completed = [item for item in observed.values() if item.finalized_execution_count]
    for item in completed:
        assert (item.active_lease_count, item.suspended_lease_count) == (0, 0)
        assert (item.owned_process_count, item.pending_outbox_count) == (0, 0)
    assert observed["smoke"].candidate_paths == ("stage3-smoke.txt",)
    assert observed["smoke"].exact_candidate and observed["smoke"].clean_checkout
