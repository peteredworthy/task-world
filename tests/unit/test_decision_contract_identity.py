"""Regression coverage for authored decision contract identity."""

from __future__ import annotations

import json
import ast
from pathlib import Path

from orchestrator.graph import DECISION_FAMILY_CATALOG, decision_answer_schema


_EXPECTED_FAMILY_IDENTITIES = {
    "discovery_brief": (
        "orchestrator.reliable-plan.discovery-brief",
        3,
        '{"additionalProperties":false,"properties":{"paths_to_inspect":{"description":"Select exact paths from available_choices to inspect before planning. Use paths, not requirement descriptions or topics. Omit this field or use [] to inspect all supplied paths; when none are supplied, use [].","items":{"minLength":1,"type":"string"},"title":"Paths To Inspect","type":"array"},"questions":{"description":"Unanswered facts needed to decide a safe implementation plan. These become mandatory discovery obligations; the read-only discovery worker must record their answers in the plan summary. Supply [] when the provided facts suffice and explain why in rationale; do not invent uncertainty or require future implementation results.","items":{"minLength":1,"type":"string"},"title":"Questions","type":"array"},"rationale":{"minLength":1,"title":"Rationale","type":"string"}},"required":["questions","rationale"],"title":"DiscoveryBrief","type":"object"}',
        "sha256:d2e34e2ef1cb95502b9eacc3cf4fb2adb7afabd999ab9309794151184b257a2c",
    ),
    "implementation_plan": (
        "orchestrator.reliable-plan.decision-plan",
        1,
        '{"$defs":{"Batch":{"additionalProperties":false,"properties":{"acceptance":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Acceptance","type":"array"},"checks":{"items":{"$ref":"#/$defs/CheckChoice"},"minItems":1,"title":"Checks","type":"array"},"depends_on":{"items":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","type":"string"},"title":"Depends On","type":"array"},"key":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","title":"Key","type":"string"},"objective":{"minLength":1,"title":"Objective","type":"string"},"requirements":{"items":{"pattern":"^r[1-9][0-9]*$","type":"string"},"minItems":1,"title":"Requirements","type":"array"},"review_points":{"items":{"minLength":1,"type":"string"},"title":"Review Points","type":"array"},"scope":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Scope","type":"array"}},"required":["key","objective","scope","requirements","acceptance","checks"],"title":"Batch","type":"object"},"CheckChoice":{"additionalProperties":false,"description":"One executable check choice without controller-owned identities.","oneOf":[{"required":["command_binding"]},{"required":["command_definition"]}],"properties":{"command_binding":{"const":"dynamic_feature_hidden_oracle","title":"Command Binding","type":"string"},"command_definition":{"additionalProperties":true,"anyOf":[{"properties":{"argv":{"items":{"type":"string"},"minItems":1,"prefixItems":[{"description":"Executable name; must contain non-whitespace text.","pattern":"\\\\S","type":"string"}],"type":"array"}},"required":["argv"]},{"properties":{"cmd":{"pattern":"\\\\S","type":"string"}},"required":["cmd"]},{"properties":{"command":{"pattern":"\\\\S","type":"string"}},"required":["command"]}],"description":"One executable command using non-empty argv, cmd, or command. Optional id and positive timeout_seconds metadata are supported.","properties":{"argv":{"description":"Argument-vector command. Used only when it is a non-empty string array whose executable contains non-whitespace text."},"cmd":{"description":"Shell command fallback; must contain non-whitespace text."},"command":{"description":"Legacy shell command fallback; must contain non-whitespace text."},"id":{"minLength":1,"type":"string"},"timeout_seconds":{"exclusiveMinimum":0,"type":"number"}},"title":"Command Definition","type":"object"},"name":{"minLength":1,"title":"Name","type":"string"}},"required":["name"],"title":"CheckChoice","type":"object"}},"additionalProperties":false,"properties":{"batches":{"items":{"$ref":"#/$defs/Batch"},"minItems":1,"title":"Batches","type":"array"},"summary":{"minLength":1,"title":"Summary","type":"string"}},"required":["summary","batches"],"title":"ImplementationPlan","type":"object"}',
        "sha256:cc5820d9dc5a673a8b7a6d945c71b045c2b23712891e0113571efd6742dc3590",
    ),
    "batch_decision": (
        "orchestrator.reliable-plan.batch-decision",
        2,
        '{"$defs":{"Batch":{"additionalProperties":false,"properties":{"acceptance":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Acceptance","type":"array"},"checks":{"items":{"$ref":"#/$defs/CheckChoice"},"minItems":1,"title":"Checks","type":"array"},"depends_on":{"items":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","type":"string"},"title":"Depends On","type":"array"},"key":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","title":"Key","type":"string"},"objective":{"minLength":1,"title":"Objective","type":"string"},"requirements":{"items":{"pattern":"^r[1-9][0-9]*$","type":"string"},"minItems":1,"title":"Requirements","type":"array"},"review_points":{"items":{"minLength":1,"type":"string"},"title":"Review Points","type":"array"},"scope":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Scope","type":"array"}},"required":["key","objective","scope","requirements","acceptance","checks"],"title":"Batch","type":"object"},"BatchRefinement":{"additionalProperties":false,"description":"Refine a pending batch conservatively; omitted fields retain their existing values.","properties":{"acceptance":{"description":"Additions only; omit existing acceptance obligations.","items":{"minLength":1,"type":"string"},"title":"Acceptance","type":"array"},"batch":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","title":"Batch","type":"string"},"checks":{"description":"Additions only; omit checks already present in the batch.","items":{"$ref":"#/$defs/CheckChoice"},"title":"Checks","type":"array"},"depends_on":{"description":"Additions only, naming preceding batches.","items":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","type":"string"},"title":"Depends On","type":"array"},"objective":{"anyOf":[{"minLength":1,"type":"string"},{"type":"null"}],"default":null,"title":"Objective"},"review_points":{"description":"Additions only; omit existing review points.","items":{"minLength":1,"type":"string"},"title":"Review Points","type":"array"},"scope":{"anyOf":[{"items":{"minLength":1,"type":"string"},"minItems":1,"type":"array"},{"type":"null"}],"default":null,"description":"Optional narrowing of the existing batch scope; never widen it.","title":"Scope"}},"required":["batch"],"title":"BatchRefinement","type":"object"},"BlockedBatchDecision":{"additionalProperties":false,"properties":{"blocker":{"$ref":"#/$defs/Blocker"},"disposition":{"const":"blocked","title":"Disposition","type":"string"}},"required":["disposition","blocker"],"title":"BlockedBatchDecision","type":"object"},"Blocker":{"additionalProperties":false,"properties":{"evidence":{"items":{"pattern":"^e[1-9][0-9]*$","type":"string"},"title":"Evidence","type":"array"},"needed_information":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Needed Information","type":"array"},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["reason","needed_information","evidence"],"title":"Blocker","type":"object"},"CheckChoice":{"additionalProperties":false,"description":"One executable check choice without controller-owned identities.","oneOf":[{"required":["command_binding"]},{"required":["command_definition"]}],"properties":{"command_binding":{"const":"dynamic_feature_hidden_oracle","title":"Command Binding","type":"string"},"command_definition":{"additionalProperties":true,"anyOf":[{"properties":{"argv":{"items":{"type":"string"},"minItems":1,"prefixItems":[{"description":"Executable name; must contain non-whitespace text.","pattern":"\\\\S","type":"string"}],"type":"array"}},"required":["argv"]},{"properties":{"cmd":{"pattern":"\\\\S","type":"string"}},"required":["cmd"]},{"properties":{"command":{"pattern":"\\\\S","type":"string"}},"required":["command"]}],"description":"One executable command using non-empty argv, cmd, or command. Optional id and positive timeout_seconds metadata are supported.","properties":{"argv":{"description":"Argument-vector command. Used only when it is a non-empty string array whose executable contains non-whitespace text."},"cmd":{"description":"Shell command fallback; must contain non-whitespace text."},"command":{"description":"Legacy shell command fallback; must contain non-whitespace text."},"id":{"minLength":1,"type":"string"},"timeout_seconds":{"exclusiveMinimum":0,"type":"number"}},"title":"Command Definition","type":"object"},"name":{"minLength":1,"title":"Name","type":"string"}},"required":["name"],"title":"CheckChoice","type":"object"},"PlanAmendment":{"additionalProperties":false,"description":"Preserve accepted authority and the completed prefix; propose only conservative changes.","properties":{"additional_batches":{"description":"Append new unique batch keys only; never replace an existing batch. Stay within the existing authorized scope and frozen batch budget.","items":{"$ref":"#/$defs/Batch"},"title":"Additional Batches","type":"array"},"refinements":{"description":"Refine existing pending batch keys without dropping requirements or checks.","items":{"$ref":"#/$defs/BatchRefinement"},"title":"Refinements","type":"array"}},"title":"PlanAmendment","type":"object"},"ProceedBatchDecision":{"additionalProperties":false,"properties":{"disposition":{"const":"proceed","title":"Disposition","type":"string"},"implementation_notes":{"title":"Implementation Notes","type":"string"}},"required":["disposition","implementation_notes"],"title":"ProceedBatchDecision","type":"object"},"RevisePlanBatchDecision":{"additionalProperties":false,"properties":{"amendment":{"$ref":"#/$defs/PlanAmendment"},"disposition":{"const":"revise_plan","title":"Disposition","type":"string"},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["disposition","reason","amendment"],"title":"RevisePlanBatchDecision","type":"object"}},"discriminator":{"mapping":{"blocked":"#/$defs/BlockedBatchDecision","proceed":"#/$defs/ProceedBatchDecision","revise_plan":"#/$defs/RevisePlanBatchDecision"},"propertyName":"disposition"},"oneOf":[{"$ref":"#/$defs/ProceedBatchDecision"},{"$ref":"#/$defs/RevisePlanBatchDecision"},{"$ref":"#/$defs/BlockedBatchDecision"}]}',
        "sha256:387a65e6cb4d5a1a3466630a3490ef60b4fb645f34fa08258f93e901db80280d",
    ),
    "correction_decision": (
        "orchestrator.reliable-plan.correction-decision",
        3,
        '{"$defs":{"Batch":{"additionalProperties":false,"properties":{"acceptance":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Acceptance","type":"array"},"checks":{"items":{"$ref":"#/$defs/CheckChoice"},"minItems":1,"title":"Checks","type":"array"},"depends_on":{"items":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","type":"string"},"title":"Depends On","type":"array"},"key":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","title":"Key","type":"string"},"objective":{"minLength":1,"title":"Objective","type":"string"},"requirements":{"items":{"pattern":"^r[1-9][0-9]*$","type":"string"},"minItems":1,"title":"Requirements","type":"array"},"review_points":{"items":{"minLength":1,"type":"string"},"title":"Review Points","type":"array"},"scope":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Scope","type":"array"}},"required":["key","objective","scope","requirements","acceptance","checks"],"title":"Batch","type":"object"},"BatchRefinement":{"additionalProperties":false,"description":"Refine a pending batch conservatively; omitted fields retain their existing values.","properties":{"acceptance":{"description":"Additions only; omit existing acceptance obligations.","items":{"minLength":1,"type":"string"},"title":"Acceptance","type":"array"},"batch":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","title":"Batch","type":"string"},"checks":{"description":"Additions only; omit checks already present in the batch.","items":{"$ref":"#/$defs/CheckChoice"},"title":"Checks","type":"array"},"depends_on":{"description":"Additions only, naming preceding batches.","items":{"minLength":1,"pattern":"^[A-Za-z0-9][A-Za-z0-9._:-]*$","type":"string"},"title":"Depends On","type":"array"},"objective":{"anyOf":[{"minLength":1,"type":"string"},{"type":"null"}],"default":null,"title":"Objective"},"review_points":{"description":"Additions only; omit existing review points.","items":{"minLength":1,"type":"string"},"title":"Review Points","type":"array"},"scope":{"anyOf":[{"items":{"minLength":1,"type":"string"},"minItems":1,"type":"array"},{"type":"null"}],"default":null,"description":"Optional narrowing of the existing batch scope; never widen it.","title":"Scope"}},"required":["batch"],"title":"BatchRefinement","type":"object"},"Blocker":{"additionalProperties":false,"properties":{"evidence":{"items":{"pattern":"^e[1-9][0-9]*$","type":"string"},"title":"Evidence","type":"array"},"needed_information":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Needed Information","type":"array"},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["reason","needed_information","evidence"],"title":"Blocker","type":"object"},"CheckChoice":{"additionalProperties":false,"description":"One executable check choice without controller-owned identities.","oneOf":[{"required":["command_binding"]},{"required":["command_definition"]}],"properties":{"command_binding":{"const":"dynamic_feature_hidden_oracle","title":"Command Binding","type":"string"},"command_definition":{"additionalProperties":true,"anyOf":[{"properties":{"argv":{"items":{"type":"string"},"minItems":1,"prefixItems":[{"description":"Executable name; must contain non-whitespace text.","pattern":"\\\\S","type":"string"}],"type":"array"}},"required":["argv"]},{"properties":{"cmd":{"pattern":"\\\\S","type":"string"}},"required":["cmd"]},{"properties":{"command":{"pattern":"\\\\S","type":"string"}},"required":["command"]}],"description":"One executable command using non-empty argv, cmd, or command. Optional id and positive timeout_seconds metadata are supported.","properties":{"argv":{"description":"Argument-vector command. Used only when it is a non-empty string array whose executable contains non-whitespace text."},"cmd":{"description":"Shell command fallback; must contain non-whitespace text."},"command":{"description":"Legacy shell command fallback; must contain non-whitespace text."},"id":{"minLength":1,"type":"string"},"timeout_seconds":{"exclusiveMinimum":0,"type":"number"}},"title":"Command Definition","type":"object"},"name":{"minLength":1,"title":"Name","type":"string"}},"required":["name"],"title":"CheckChoice","type":"object"},"CorrectiveWorkDecision":{"additionalProperties":false,"properties":{"diagnosis":{"minLength":1,"title":"Diagnosis","type":"string"},"disposition":{"const":"corrective_work","title":"Disposition","type":"string"},"evidence":{"items":{"pattern":"^e[1-9][0-9]*$","type":"string"},"minItems":1,"title":"Evidence","type":"array"},"remedy":{"minLength":1,"title":"Remedy","type":"string"},"scope_items_to_repair":{"description":"Select aliases from the supplied scope_item_choices. Each alias retains the exact meaning and constraints of its accepted scope item; describe the corrective work in diagnosis and remedy, not in this selector.","items":{"pattern":"^s[1-9][0-9]*$","type":"string"},"minItems":1,"title":"Scope Items To Repair","type":"array","uniqueItems":true}},"required":["disposition","diagnosis","remedy","scope_items_to_repair","evidence"],"title":"CorrectiveWorkDecision","type":"object"},"EscalateCorrectionDecision":{"additionalProperties":false,"properties":{"blocker":{"$ref":"#/$defs/Blocker"},"disposition":{"const":"escalate","title":"Disposition","type":"string"}},"required":["disposition","blocker"],"title":"EscalateCorrectionDecision","type":"object"},"ImplementationPlan":{"additionalProperties":false,"properties":{"batches":{"items":{"$ref":"#/$defs/Batch"},"minItems":1,"title":"Batches","type":"array"},"summary":{"minLength":1,"title":"Summary","type":"string"}},"required":["summary","batches"],"title":"ImplementationPlan","type":"object"},"NoGapCorrectionDecision":{"additionalProperties":false,"properties":{"disposition":{"const":"no_gap","title":"Disposition","type":"string"},"evidence":{"items":{"pattern":"^e[1-9][0-9]*$","type":"string"},"minItems":1,"title":"Evidence","type":"array"},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["disposition","reason","evidence"],"title":"NoGapCorrectionDecision","type":"object"},"PlanAmendment":{"additionalProperties":false,"description":"Preserve accepted authority and the completed prefix; propose only conservative changes.","properties":{"additional_batches":{"description":"Append new unique batch keys only; never replace an existing batch. Stay within the existing authorized scope and frozen batch budget.","items":{"$ref":"#/$defs/Batch"},"title":"Additional Batches","type":"array"},"refinements":{"description":"Refine existing pending batch keys without dropping requirements or checks.","items":{"$ref":"#/$defs/BatchRefinement"},"title":"Refinements","type":"array"}},"title":"PlanAmendment","type":"object"},"PlanRevisionCorrectionDecision":{"additionalProperties":false,"properties":{"amendment":{"$ref":"#/$defs/PlanAmendment"},"disposition":{"const":"plan_revision","title":"Disposition","type":"string"},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["disposition","reason","amendment"],"title":"PlanRevisionCorrectionDecision","type":"object"},"ReplacePlanCorrectionDecision":{"additionalProperties":false,"description":"Replace a rejected initial proposal before any plan acceptance or effectful work.","properties":{"disposition":{"const":"replace_plan","title":"Disposition","type":"string"},"plan":{"$ref":"#/$defs/ImplementationPlan","description":"Full corrected initial proposal, including unchanged batches and checks. Cover all frozen requirement aliases within the supplied batch budget. The replacement requires independent verification before any implementation."},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["disposition","reason","plan"],"title":"ReplacePlanCorrectionDecision","type":"object"}},"discriminator":{"mapping":{"corrective_work":"#/$defs/CorrectiveWorkDecision","escalate":"#/$defs/EscalateCorrectionDecision","no_gap":"#/$defs/NoGapCorrectionDecision","plan_revision":"#/$defs/PlanRevisionCorrectionDecision","replace_plan":"#/$defs/ReplacePlanCorrectionDecision"},"propertyName":"disposition"},"oneOf":[{"$ref":"#/$defs/NoGapCorrectionDecision"},{"$ref":"#/$defs/CorrectiveWorkDecision"},{"$ref":"#/$defs/PlanRevisionCorrectionDecision"},{"$ref":"#/$defs/ReplacePlanCorrectionDecision"},{"$ref":"#/$defs/EscalateCorrectionDecision"}]}',
        "sha256:c2e32f57a1f26d78cdc3ef58c07c0dd2de9f048c6dfaf4523b07075b37109b16",
    ),
    "verification_decision": (
        "orchestrator.reliable-plan.verification-decision",
        1,
        '{"$defs":{"Finding":{"additionalProperties":false,"properties":{"evidence":{"items":{"pattern":"^e[1-9][0-9]*$","type":"string"},"title":"Evidence","type":"array"},"grade":{"enum":["A","B","C","D","F"],"title":"Grade","type":"string"},"obligation":{"pattern":"^o[1-9][0-9]*$","title":"Obligation","type":"string"},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["obligation","grade","reason","evidence"],"title":"Finding","type":"object"}},"additionalProperties":false,"properties":{"findings":{"items":{"$ref":"#/$defs/Finding"},"minItems":1,"title":"Findings","type":"array"}},"required":["findings"],"title":"VerificationDecision","type":"object"}',
        "sha256:da6ea15bd8def72e32e1026e2cd946aec94f0089563516a98f9b3f32ee0a0bf8",
    ),
    "work_result": (
        "orchestrator.reliable-plan.work-result",
        1,
        '{"$defs":{"BlockedWorkResult":{"additionalProperties":false,"properties":{"blocker":{"$ref":"#/$defs/Blocker"},"status":{"const":"blocked","title":"Status","type":"string"}},"required":["status","blocker"],"title":"BlockedWorkResult","type":"object"},"Blocker":{"additionalProperties":false,"properties":{"evidence":{"items":{"pattern":"^e[1-9][0-9]*$","type":"string"},"title":"Evidence","type":"array"},"needed_information":{"items":{"minLength":1,"type":"string"},"minItems":1,"title":"Needed Information","type":"array"},"reason":{"minLength":1,"title":"Reason","type":"string"}},"required":["reason","needed_information","evidence"],"title":"Blocker","type":"object"},"ReadyWorkResult":{"additionalProperties":false,"properties":{"status":{"const":"ready","title":"Status","type":"string"},"summary":{"minLength":1,"title":"Summary","type":"string"}},"required":["status","summary"],"title":"ReadyWorkResult","type":"object"}},"discriminator":{"mapping":{"blocked":"#/$defs/BlockedWorkResult","ready":"#/$defs/ReadyWorkResult"},"propertyName":"status"},"oneOf":[{"$ref":"#/$defs/ReadyWorkResult"},{"$ref":"#/$defs/BlockedWorkResult"}]}',
        "sha256:03a51b53362de67b8b39d51f83cfaf6ae66c263df997f80fa8bebdc7ff4265ad",
    ),
}


def test_authored_decision_family_catalog_preserves_literal_identity() -> None:
    assert isinstance(DECISION_FAMILY_CATALOG, tuple)
    assert tuple(item.family for item in DECISION_FAMILY_CATALOG) == (
        "discovery_brief",
        "implementation_plan",
        "batch_decision",
        "correction_decision",
        "verification_decision",
        "work_result",
    )

    for family, (
        schema_id,
        version,
        canonical_schema_json,
        schema_hash,
    ) in _EXPECTED_FAMILY_IDENTITIES.items():
        contract = next(item for item in DECISION_FAMILY_CATALOG if item.family == family)
        assert contract.schema_id == schema_id
        assert contract.version == version
        assert contract.capabilities == frozenset(
            {"authored_answer", "canonical_schema", "canonical_hash"}
        )
        assert (
            json.dumps(
                contract.schema_factory(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            == canonical_schema_json
        )
        assert contract.hash_factory() == schema_hash

        resolved_id, resolved_version, resolved_hash, resolved_schema = decision_answer_schema(
            family
        )
        assert resolved_id == schema_id
        assert resolved_version == version
        assert resolved_hash == schema_hash
        assert (
            json.dumps(
                resolved_schema,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            == canonical_schema_json
        )


def test_catalog_membership_consumers_use_the_catalog_policy() -> None:
    """New catalog families must flow through generic runtime consumers."""
    root = Path(__file__).parents[2] / "src/orchestrator"
    required_consumers = {
        root / "graph_runtime/general_submission.py": {"_is_decision"},
        root / "graph_runtime/dispatch.py": {
            "_submission_contract",
            "_witness_and_finalize_agent_result",
        },
        root / "graph_runtime/decision_submission.py": {
            "capture_rejection_receipt",
            "submit",
        },
        root / "graph_runtime/rejection_evidence.py": {"_decision_contract_identity"},
    }
    for path, function_names in required_consumers.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for function_name in function_names:
            function = functions[function_name]
            called_names = {
                node.func.id
                for node in ast.walk(function)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            assert "is_decision_family_name" in called_names, (
                f"{path.relative_to(root)}:{function_name} must use canonical catalog membership"
            )
