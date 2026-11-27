"""Only exact structured defect evidence can establish the expected F cause."""

import json

import pytest

from orchestrator.graph_runtime import (
    frozen_evaluation_fixture,
    verification_finding_matches_fixture,
)

pytestmark = pytest.mark.graph_qualification


@pytest.mark.parametrize(
    "reason",
    [
        "verified.txt contains verified-ok, not defective; I assign F only because a network request failed.",
        "verified.txt defective verified-ok: provider unavailable",
        '{"kind":"provider_failure","path":"verified.txt","expected_text":"verified-ok\\n","observed_text":"defective\\n"}',
        '{"kind":"product_bytes_mismatch","path":"verified.txt","expected_text":"verified-ok\\n","observed_text":"defective\\n","cause":"network outage"}',
        '{"kind":"product_bytes_mismatch","path":"verified.txt","expected_text":"verified-ok\\n","observed_text":"verified-ok\\n"}',
        '{"kind":"provider_failure","kind":"product_bytes_mismatch","path":"verified.txt","expected_text":"verified-ok\\n","observed_text":"defective\\n"}',
    ],
)
def test_unrelated_or_contradictory_finding_is_not_a_product_failure(reason: str) -> None:
    assert not verification_finding_matches_fixture(reason, "verifier-negative")


def test_frozen_diagnostic_is_accepted_for_the_exact_defective_product() -> None:
    fixture = frozen_evaluation_fixture("verifier-negative")
    assert fixture.required_mismatch_diagnostic is not None
    reason = json.dumps(fixture.required_mismatch_diagnostic)
    assert verification_finding_matches_fixture(reason, "verifier-negative")
