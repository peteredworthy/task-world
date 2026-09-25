"""Guard the behavior-critical cases in the required graph test collection."""

from collections.abc import Collection


REQUIRED_GRAPH_QUALIFICATION_NODE_IDS = frozenset(
    {
        "tests/integration/test_graph_run_driver.py::test_driver_mismatched_cache_authority_does_not_consume_sole_grant",
        "tests/integration/test_graph_run_driver.py::test_real_verifier_dispatch_excludes_builder_summary_but_retains_evidence",
        "tests/integration/test_graph_post_exit_process_ownership.py::test_detached_descendant_keeps_recovery_fenced_after_cli_root_exit",
        "tests/integration/test_graph_post_exit_process_ownership.py::test_fast_cli_submit_cannot_prove_detached_writer_is_gone",
        "tests/integration/test_graph_post_exit_process_ownership.py::test_observed_tree_drain_cannot_prove_reparented_writer_is_gone",
        "tests/integration/test_graph_execution_process_authority_regressions.py::test_unsupported_host_process_starts_neither_writer_nor_successor",
        "tests/unit/test_graph_process_ownership.py::test_reaped_root_does_not_claim_a_detached_descendant",
        "tests/unit/test_graph_projection_performance.py::test_create_and_ready_region_replay_scales_better_than_quadratic",
        "tests/unit/test_graph_projection_performance.py::test_create_and_ready_regions_match_incremental_and_checkpoint_replay",
        "tests/unit/test_graph_dispatch_contract_matrix.py::test_every_graph_capable_runner_declares_owned_execution_and_close",
        "tests/integration/test_reliable_plan_product_path_qualification.py::test_product_path_runner_is_the_only_all_ten_one_horizon_gate",
    }
)


def audit_qualification_nodes(
    node_ids: Collection[str],
    *,
    external_model_node_ids: Collection[str] = (),
    skipped_node_ids: Collection[str] = (),
) -> tuple[str, ...]:
    """Report missing anchors and forbidden selected cases after pytest deselection."""
    observed = set(node_ids)
    unparametrized = {node_id.split("[", 1)[0] for node_id in observed}
    errors = [
        f"missing required graph qualification: {node_id}"
        for node_id in REQUIRED_GRAPH_QUALIFICATION_NODE_IDS - unparametrized
    ]
    errors.extend(
        f"excluded suite entered graph qualification: {node_id}"
        for node_id in observed
        if node_id.startswith(("tests/slow/", "tests/e2e/"))
    )
    errors.extend(
        f"external-model test entered graph qualification: {node_id}"
        for node_id in observed.intersection(external_model_node_ids)
    )
    errors.extend(
        f"skipped graph qualification: {node_id}"
        for node_id in observed.intersection(skipped_node_ids)
    )
    return tuple(sorted(errors))
