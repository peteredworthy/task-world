"""Explicit selected implementation-plan authority, including historic carriers."""

from typing import Any

import pytest

from orchestrator.graph import (
    accepted_declared_batch_ids,
    build_projection,
    classify_write_worker_semantics,
    semantic_final_gate_blockers,
)
from tests.unit.graph_test_utils import event

pytestmark = pytest.mark.graph_qualification


def facts(
    *,
    role: str = "implementation_plan",
    carrier: str = "inline",
    identity: Any = None,
    selected: bool = True,
    declaration_role: str | None = None,
    extra: bool = False,
    validation_declaration: str = "declaration",
    json_schema: dict[str, Any] | None = None,
    extra_content: dict[str, Any] | None = None,
):
    content = {"batches": [identity if identity is not None else {"batch_id": "batch-1"}]}
    declaration = {
        "record_id": "declaration",
        "record_type": "semantic_schema_declaration",
        "record_kind": "graph_record",
        "producer_node_id": "routine",
        "port": "semantic_schema_declaration",
        "schema": "SemanticSchemaDeclaration",
        "value": {
            "schema_id": "plan",
            "version": 1,
            "semantic_role": declaration_role or role,
            "authority": "routine_snapshot",
            "json_schema": json_schema if json_schema is not None else {"type": "object"},
        },
    }
    value = {
        "schema_id": "plan",
        "schema_version": 1,
        "semantic_role": role,
        "authority_status": "accepted",
        "provenance": {},
    }
    if carrier == "inline":
        value["content"] = content
    else:
        value["artifact_ref"] = {
            "artifact_id": "plan",
            "storage_uri": "artifact://sha256/" + "a" * 64,
            "content_hash": "sha256:" + "a" * 64,
            "size_bytes": 1,
            "media_type": "application/json",
        }
        value["artifact_validation"] = {
            "declaration_record_id": validation_declaration,
            "content_hash": "sha256:" + "a" * 64,
            "validated_json": content,
        }
    record = {
        "record_id": "plan",
        "record_type": "semantic_artifact",
        "record_kind": "graph_record",
        "producer_node_id": "discovery",
        "port": "semantic_artifact",
        "schema": "SemanticArtifact",
        "value": value,
    }
    payloads = [
        ("node_created", {"node_id": "routine", "kind": "artifact"}),
        ("output_record_accepted", declaration),
        ("node_created", {"node_id": "discovery", "kind": "worker", "role": "discovery"}),
        (
            "node_created",
            {
                "node_id": "verifier",
                "kind": "verifier",
                "semantic_stage": "plan_verification",
                "semantic_schema_id": "plan",
                "semantic_schema_version": 1,
            },
        ),
        ("node_created", {"node_id": "gate", "kind": "final_gate", "declared_batch_ids": []}),
        (
            "edge_created",
            {
                "edge_id": "plan-input",
                "from_node_id": "discovery",
                "from_port": "semantic_artifact",
                "to_node_id": "verifier",
                "to_port": "semantic_artifact",
            },
        ),
        ("output_record_accepted", record),
    ]
    if selected:
        payloads.append(
            (
                "input_bound",
                {
                    "edge_id": "plan-input",
                    "to_node_id": "verifier",
                    "to_port": "semantic_artifact",
                    "record_ids": ["plan"],
                    "bound_at_position": 6,
                },
            )
        )
    if extra:
        payloads.append(
            (
                "output_record_accepted",
                {
                    **record,
                    "record_id": "unselected-plan",
                    "value": {
                        **value,
                        "content": extra_content
                        if extra_content is not None
                        else {"batches": [{"batch_id": "spoofed"}]},
                    },
                },
            )
        )
    return build_projection(
        [event(kind, payload, position=i) for i, (kind, payload) in enumerate(payloads)]
    )


@pytest.mark.parametrize(
    "role,selected,declaration_role",
    [
        ("benchmark_observations", True, None),
        ("implementation_plan", False, None),
        ("implementation_plan", True, "benchmark_observations"),
    ],
)
def test_unrelated_undeclared_or_unselected_artifact_confers_no_plan_authority(
    role, selected, declaration_role
):
    projection = facts(role=role, selected=selected, declaration_role=declaration_role)
    assert accepted_declared_batch_ids(projection) == set()
    assert semantic_final_gate_blockers(projection, "gate") == []
    assert (
        classify_write_worker_semantics(
            "independent", {"kind": "worker", "access_mode": "write"}, projection, edges=[]
        )
        == "general_write"
    )


@pytest.mark.parametrize(
    "identity", [{"batch_id": "batch-1"}, {"id": "batch-1"}, {"key": "batch-1"}, "batch-1"]
)
@pytest.mark.parametrize("carrier", ["inline", "reference"])
def test_selected_plan_carriers_and_historical_batch_identities_have_identical_policy(
    identity, carrier
):
    projection = facts(identity=identity, carrier=carrier)
    assert accepted_declared_batch_ids(projection) == {"batch-1"}
    assert semantic_final_gate_blockers(projection, "gate") == [
        {"kind": "final_gate_batch_contract_mismatch", "node_id": "gate"}
    ]


def test_second_unbound_plan_from_same_producer_cannot_expand_selected_contract():
    assert accepted_declared_batch_ids(facts(extra=True)) == {"batch-1"}


def test_two_selected_plans_with_same_schema_keep_independent_content_diagnostics():
    from orchestrator.graph import reduce_event

    projection = facts(
        extra=True,
        json_schema={"type": "object", "properties": {"batches": {"type": "array"}}},
        extra_content={"batches": "not-an-array"},
    )
    added = [
        (
            "node_created",
            {
                "node_id": "verifier-extra",
                "kind": "verifier",
                "semantic_stage": "plan_verification",
                "semantic_schema_id": "plan",
                "semantic_schema_version": 1,
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "extra-input",
                "from_node_id": "discovery",
                "from_port": "semantic_artifact",
                "to_node_id": "verifier-extra",
                "to_port": "semantic_artifact",
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "extra-input",
                "to_node_id": "verifier-extra",
                "to_port": "semantic_artifact",
                "record_ids": ["unselected-plan"],
                "bound_at_position": 12,
            },
        ),
    ]
    for position, (kind, payload) in enumerate(added, 10):
        projection = reduce_event(projection, event(kind, payload, position=position))

    assert accepted_declared_batch_ids(projection) == {"batch-1"}
    blockers = semantic_final_gate_blockers(projection, "gate")
    assert len(blockers) == 1
    assert blockers[0]["kind"] == "invalid_declared_plan_authority"
    assert blockers[0]["support_ids"] == ["unselected-plan"]
    assert "not of type 'array'" in blockers[0]["reason"]


def test_selected_plans_recheck_mutated_schema_without_hiding_other_authority():
    from orchestrator.graph import (
        SemanticArtifactRecord,
        output_record_payloads_view,
        reduce_event,
        semantic_schema_declarations_view,
        validate_semantic_artifact_content,
    )

    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"batches": {"type": "array"}},
    }

    def selected_plans():
        projection = facts(
            extra=True,
            json_schema=schema,
            extra_content={"batches": "not-an-array"},
        )
        additions = [
            (
                "node_created",
                {
                    "node_id": "verifier-extra",
                    "kind": "verifier",
                    "semantic_stage": "plan_verification",
                    "semantic_schema_id": "plan",
                    "semantic_schema_version": 1,
                },
            ),
            (
                "edge_created",
                {
                    "edge_id": "extra-input",
                    "from_node_id": "discovery",
                    "from_port": "semantic_artifact",
                    "to_node_id": "verifier-extra",
                    "to_port": "semantic_artifact",
                },
            ),
            (
                "input_bound",
                {
                    "edge_id": "extra-input",
                    "to_node_id": "verifier-extra",
                    "to_port": "semantic_artifact",
                    "record_ids": ["unselected-plan"],
                    "bound_at_position": 12,
                },
            ),
            (
                "output_record_accepted",
                {
                    "record_id": "independent-declaration",
                    "record_type": "semantic_schema_declaration",
                    "record_kind": "graph_record",
                    "producer_node_id": "routine",
                    "port": "semantic_schema_declaration",
                    "schema": "SemanticSchemaDeclaration",
                    "value": {
                        "schema_id": "independent",
                        "version": 1,
                        "semantic_role": "implementation_plan",
                        "authority": "routine_snapshot",
                        "json_schema": {"type": "object"},
                    },
                },
            ),
            (
                "output_record_accepted",
                {
                    "record_id": "independent-plan",
                    "record_type": "semantic_artifact",
                    "record_kind": "graph_record",
                    "producer_node_id": "discovery",
                    "port": "semantic_artifact",
                    "schema": "SemanticArtifact",
                    "value": {
                        "schema_id": "independent",
                        "schema_version": 1,
                        "semantic_role": "implementation_plan",
                        "authority_status": "accepted",
                        "provenance": {},
                        "content": {"batches": [{"batch_id": "independent-batch"}]},
                    },
                },
            ),
            (
                "node_created",
                {
                    "node_id": "verifier-independent",
                    "kind": "verifier",
                    "semantic_stage": "plan_verification",
                    "semantic_schema_id": "independent",
                    "semantic_schema_version": 1,
                },
            ),
            (
                "edge_created",
                {
                    "edge_id": "independent-input",
                    "from_node_id": "discovery",
                    "from_port": "semantic_artifact",
                    "to_node_id": "verifier-independent",
                    "to_port": "semantic_artifact",
                },
            ),
            (
                "input_bound",
                {
                    "edge_id": "independent-input",
                    "to_node_id": "verifier-independent",
                    "to_port": "semantic_artifact",
                    "record_ids": ["independent-plan"],
                    "bound_at_position": 17,
                },
            ),
        ]
        for position, (kind, payload) in enumerate(additions, 10):
            projection = reduce_event(projection, event(kind, payload, position=position))
        return projection

    original = selected_plans()
    assert accepted_declared_batch_ids(original) == {"batch-1", "independent-batch"}
    original_blockers = semantic_final_gate_blockers(original, "gate")
    assert len(original_blockers) == 1
    assert original_blockers[0]["support_ids"] == ["unselected-plan"]
    assert "not of type 'array'" in original_blockers[0]["reason"]

    # A later operation sees the caller's changed declaration, while the
    # previously constructed immutable projection retains its original schema.
    schema["required"] = "not-an-array"
    malformed = selected_plans()
    assert accepted_declared_batch_ids(original) == {"batch-1", "independent-batch"}
    assert semantic_final_gate_blockers(original, "gate") == original_blockers
    assert accepted_declared_batch_ids(malformed) == {"independent-batch"}
    assert semantic_final_gate_blockers(malformed, "gate") == [
        {"kind": "final_gate_batch_contract_mismatch", "node_id": "gate"}
    ]
    declarations = semantic_schema_declarations_view(malformed)
    records = output_record_payloads_view(malformed)
    for record_id in ("plan", "unselected-plan"):
        artifact = records[record_id]
        assert isinstance(artifact, SemanticArtifactRecord)
        error = validate_semantic_artifact_content(artifact, declarations)
        assert error is not None
        assert error.startswith("semantic artifact schema declaration plan@1 is invalid")

    schema["required"] = ["batches"]
    repaired = selected_plans()
    assert accepted_declared_batch_ids(repaired) == {"batch-1", "independent-batch"}
    assert semantic_final_gate_blockers(repaired, "gate") == original_blockers


def test_referenced_selected_decision_plan_compiles_same_effectful_contract_as_inline():
    from orchestrator.graph import compile_batch_decision, semantic_schema_declarations_view
    from tests.unit.test_graph_decisions import decision_successor_events

    events = decision_successor_events()
    projection = build_projection(events)
    declaration_id = semantic_schema_declarations_view(projection)[
        ("orchestrator.reliable-plan.decision-plan", 1)
    ].record_id
    replaced = []
    for item in events:
        if (
            item.event_type == "output_record_accepted"
            and item.payload.get("record_id") == "accepted-decision-plan"
        ):
            value = dict(item.payload["value"])
            content = value.pop("content")
            value["artifact_ref"] = {
                "artifact_id": "plan",
                "storage_uri": "artifact://sha256/" + "a" * 64,
                "content_hash": "sha256:" + "a" * 64,
                "size_bytes": 1,
                "media_type": "application/json",
            }
            value["artifact_validation"] = {
                "declaration_record_id": declaration_id,
                "content_hash": "sha256:" + "a" * 64,
                "validated_json": content,
            }
            item = item.model_copy(update={"payload": {**item.payload, "value": value}})
        replaced.append(item)
    reference = build_projection(replaced)
    kwargs = {
        "node_id": "planner-plan",
        "decision_request_id": "same-decision",
        "base_graph_position": 99,
        "answer": {"disposition": "proceed", "implementation_notes": "Keep scope exact."},
    }
    inline_result = compile_batch_decision(projection, **kwargs)
    reference_result = compile_batch_decision(reference, **kwargs)
    assert inline_result.ops == reference_result.ops
    assert accepted_declared_batch_ids(reference) == accepted_declared_batch_ids(projection)


def test_selected_reference_with_wrong_declaration_blocks_instead_of_removing_authority():
    projection = facts(carrier="reference", validation_declaration="different-declaration")
    assert (
        classify_write_worker_semantics(
            "independent", {"kind": "worker", "access_mode": "write"}, projection, edges=[]
        )
        == "invalid_declared_batch_write"
    )
    blockers = semantic_final_gate_blockers(projection, "gate")
    assert blockers[0]["kind"] == "invalid_declared_plan_authority"
    assert "exact declaration" in blockers[0]["reason"]


def test_declared_schema_version_amendment_preserves_superseding_plan_authority():
    from orchestrator.graph import output_record_payloads_view, reduce_event

    projection = facts()
    records = output_record_payloads_view(projection)
    declaration = records["declaration"].model_dump(mode="json")
    declaration["record_id"] = "declaration-v2"
    declaration["value"].update(
        {
            "version": 2,
            "authority": "planner_amendment",
            "supersedes_declaration_record_id": "declaration",
        }
    )
    record = records["plan"].model_dump(mode="json")
    record["record_id"] = "plan-v2"
    record["value"].update(
        {
            "schema_version": 2,
            "supersedes_record_id": "plan",
            "source_record_ids": ["plan"],
            "content": {"batches": [{"batch_id": "batch-1"}, {"batch_id": "batch-2"}]},
        }
    )
    payloads = [
        ("output_record_accepted", declaration),
        (
            "node_created",
            {
                "node_id": "verifier-v2",
                "kind": "verifier",
                "semantic_stage": "plan_verification",
                "semantic_schema_id": "plan",
                "semantic_schema_version": 2,
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "plan-v2-input",
                "from_node_id": "discovery",
                "from_port": "semantic_artifact",
                "to_node_id": "verifier-v2",
                "to_port": "semantic_artifact",
            },
        ),
        ("output_record_accepted", record),
        (
            "input_bound",
            {
                "edge_id": "plan-v2-input",
                "to_node_id": "verifier-v2",
                "to_port": "semantic_artifact",
                "record_ids": ["plan-v2"],
                "bound_at_position": 11,
            },
        ),
    ]
    for position, (kind, payload) in enumerate(payloads, 9):
        projection = reduce_event(projection, event(kind, payload, position=position))
    assert accepted_declared_batch_ids(projection) == {"batch-1", "batch-2"}
