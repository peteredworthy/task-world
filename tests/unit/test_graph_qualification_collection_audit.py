"""Negative controls for the required graph qualification collection audit."""

from tests.qualification_audit import (
    REQUIRED_GRAPH_QUALIFICATION_NODE_IDS,
    audit_qualification_nodes,
)


def test_removing_a_critical_case_from_observed_collection_fails_audit() -> None:
    observed = set(REQUIRED_GRAPH_QUALIFICATION_NODE_IDS)
    assert audit_qualification_nodes(observed) == ()

    missing = "tests/integration/test_graph_run_driver.py::test_driver_mismatched_cache_authority_does_not_consume_sole_grant"
    observed.remove(missing)

    assert audit_qualification_nodes(observed) == (
        f"missing required graph qualification: {missing}",
    )


def test_external_model_and_split_suites_cannot_enter_required_collection() -> None:
    observed = set(REQUIRED_GRAPH_QUALIFICATION_NODE_IDS)
    external = "tests/integration/test_paid_probe.py::test_external_model"
    slow = "tests/slow/test_cli_agent_external.py::test_codex_creates_file"
    e2e = "tests/e2e/test_cli_agent_workflow.py::test_cli_subprocess_calls_rest_api_and_changes_workflow_state"
    observed.update({external, slow, e2e})

    errors = audit_qualification_nodes(observed, external_model_node_ids={external})

    assert f"external-model test entered graph qualification: {external}" in errors
    assert f"excluded suite entered graph qualification: {slow}" in errors
    assert f"excluded suite entered graph qualification: {e2e}" in errors


def test_skipped_anchor_fails_qualification_collection_audit() -> None:
    observed = set(REQUIRED_GRAPH_QUALIFICATION_NODE_IDS)
    anchor = (
        "tests/integration/test_graph_execution_process_authority_regressions.py::"
        "test_unsupported_host_process_starts_neither_writer_nor_successor"
    )

    assert audit_qualification_nodes(observed, skipped_node_ids={anchor}) == (
        f"skipped graph qualification: {anchor}",
    )
