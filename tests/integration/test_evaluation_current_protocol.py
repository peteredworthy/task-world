"""Current accepted plan replacements cannot evade frozen no-intervention intent."""

from pathlib import Path

import pytest

from orchestrator.graph_runtime import (
    evaluate_evaluation_records,
    enforce_current_evaluation_protocol,
)
from tests.integration.test_amendment_dispatch_causality import _events, _incident, _load

pytestmark = pytest.mark.graph_qualification


async def test_original_accepted_plan_revision_is_refused_by_current_evaluation_protocol(
    tmp_path: Path,
) -> None:
    engine, _, controller = await _load(tmp_path, 316)
    try:
        projection = await controller.read_projection(_incident()["source_run_id"])
        base = evaluate_evaluation_records(
            "single-batch",
            projection,
            _events()[:316],
            public_status="completed",
            accepted_tree_sha="a" * 40,
        )
        verdict = enforce_current_evaluation_protocol(base, projection)
        assert not verdict.passed
        assert any("no-intervention" in reason for reason in verdict.violations)
        assert set(base.violations).issubset(verdict.violations)
        assert verdict.oracle_sha256 == base.oracle_sha256
    finally:
        await engine.dispose()


async def test_first_pass_prefix_keeps_frozen_verdict_and_format_rejection_is_not_work_correction(
    tmp_path: Path,
) -> None:
    engine, _, controller = await _load(tmp_path, 286)
    try:
        projection = await controller.read_projection(_incident()["source_run_id"])
        base = evaluate_evaluation_records(
            "single-batch",
            projection,
            _events()[:286],
            public_status="completed",
            accepted_tree_sha="a" * 40,
        )
        assert enforce_current_evaluation_protocol(base, projection) is base
    finally:
        await engine.dispose()
