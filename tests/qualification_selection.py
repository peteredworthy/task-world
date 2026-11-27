"""Select safe reuse of executed decision-v1 qualification evidence."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from orchestrator.graph_runtime import ReliablePlanJoinedCaseRun

FROZEN_PROBE_NODE_ID = (
    "tests/integration/test_frozen_model_evaluation_api_probe.py::"
    "test_five_frozen_cases_reach_exact_api_oracle_outcomes_without_a_model"
)


def grouped_or_serial(config: pytest.Config) -> bool:
    """Detect xdist's worker-side loadgroup flag or an in-process run."""
    return not hasattr(config, "workerinput") or bool(getattr(config.option, "loadgroup", False))


def frozen_probe_selected(node_ids: Iterable[str], *, grouped_or_serial: bool = True) -> bool:
    """Reuse the selected probe only when its consumers have the same worker."""
    return grouped_or_serial and any(qualification_order(node_id) == 0 for node_id in node_ids)


def qualification_order(node_id: str) -> int:
    """Run the probe first so its own deadline owns its shared setup."""
    return int(node_id.partition("@")[0] != FROZEN_PROBE_NODE_ID)


def validated_joined_evidence(evidence: ReliablePlanJoinedCaseRun) -> ReliablePlanJoinedCaseRun:
    """Reject noncanonical, incomplete, reordered, or failed evidence."""
    from orchestrator.graph import canonical_decision_v1_joined_case_manifest

    expected = canonical_decision_v1_joined_case_manifest()
    if evidence.qualification.manifest != expected:
        raise ValueError("expected the canonical joined manifest")
    if evidence.observations != evidence.qualification.observations:
        raise ValueError("joined observations differ from their qualification")
    if tuple(observed.case_id for observed in evidence.observations) != tuple(
        case.case_id for case in expected.cases
    ):
        raise ValueError("joined observations do not follow canonical order")
    if not evidence.qualification.qualified:
        raise ValueError("joined evidence must pass")
    return evidence
