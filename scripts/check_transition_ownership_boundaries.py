#!/usr/bin/env python3
"""Reject lifecycle decisions and writes outside their designated owners.

The accepted event classes remain public for decoding historical events. This
check restricts *production* event construction and mutable status writes; it
does not ask replay projectors to rerun contemporary command policy.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path


PRODUCTION_ROOT = "src/orchestrator/"
EVENT_NAMES = frozenset(
    {
        "RunStatusChanged",
        "TaskStatusChanged",
        "StepSkipped",
        "StepIndexRewound",
        "RunStepBackward",
        "TaskReverted",
        "FanOutChildrenReset",
        "FanOutChildRetried",
        "StepCompleted",
        "StepHumanApprovalRecorded",
        "ClarificationRequested",
        "ClarificationResponded",
        "ApprovalRequested",
        "ApprovalDecision",
        "TaskAttemptCreated",
        "FanOutChildrenCreated",
    }
)
EVENT_FACTORY_METHODS = frozenset(
    {"model_validate", "model_validate_json", "model_construct", "parse_obj", "parse_raw"}
)
GENERIC_SETTER_NAMES = frozenset(
    {
        "UpdateRunStatusCommand",
        "UpdateTaskStatusCommand",
        "RewindStepIndexCommand",
        "handle_update_run_status",
        "handle_update_task_status",
        "handle_rewind_step_index",
    }
)
GENERIC_STATUS_FIELDS = frozenset(
    {"new_status", "old_status", "new_task_status", "parent_new_status", "reverted_from_status"}
)
STATUS_BEARING_EVENTS: dict[str, frozenset[str]] = {
    "TaskAttemptCreated": frozenset({"new_task_status"}),
    "AttemptUpdated": frozenset({"new_task_status"}),
    "TaskReverted": frozenset({"reverted_from_status"}),
    "FanOutChildrenCreated": frozenset({"parent_new_status"}),
    "ClarificationResponded": frozenset({"new_status"}),
    "ApprovalDecision": frozenset({"new_status"}),
}
LIFECYCLE_FIELDS = frozenset(
    {
        "status",
        "pause_reason",
        "last_error",
        "current_step_index",
        "current_attempt",
        "pending_action_type",
        "pending_clarification_id",
        "completed",
        "skipped",
        "skip_reason",
        "human_approval",
    }
)
SQL_LIFECYCLE_FIELDS: dict[str, frozenset[str]] = {
    "RunModel": frozenset({"status"}),
    "TaskModel": frozenset({"status"}),
    "StepModel": frozenset({"completed"}),
}
SELECT_CHAIN_METHODS = frozenset(
    {
        "where",
        "filter",
        "filter_by",
        "order_by",
        "limit",
        "offset",
        "options",
        "join",
        "outerjoin",
        "distinct",
        "group_by",
        "having",
    }
)

# Exact event owners; the accepted-history decoders and projectors construct no
# new transitions. Additional owners require a documented responsibility here.
EVENT_OWNERS: dict[str, dict[str, frozenset[str]]] = {
    "src/orchestrator/workflow/commands/status_mutations.py": {
        "handle_skip_manual_gate": frozenset({"StepSkipped"}),
        "handle_start_fan_out_parent": frozenset({"TaskStatusChanged"}),
    },
    "src/orchestrator/workflow/commands/run_lifecycle.py": {
        # Initial run snapshots are historical/creation facts, not a command
        # advancing an existing task.
        "handle_create_run": frozenset({"TaskStatusChanged", "TaskAttemptCreated"}),
        "expand_run_snapshot_for_projection": frozenset({"TaskAttemptCreated"}),
    },
    "src/orchestrator/workflow/commands/step_gates.py": {
        "handle_record_step_human_approval": frozenset({"StepHumanApprovalRecorded"}),
    },
    "src/orchestrator/workflow/commands/attempt_and_fanout.py": {
        "handle_create_task_attempt": frozenset({"TaskAttemptCreated"}),
        "handle_create_fan_out_children": frozenset({"FanOutChildrenCreated"}),
        # Reset is a semantic, guarded command. Replay keeps the old event form.
        "handle_reset_fan_out_children": frozenset({"FanOutChildrenReset"}),
        "handle_retry_fan_out_child": frozenset({"StepIndexRewound", "FanOutChildRetried"}),
    },
    "src/orchestrator/workflow/commands/clarifications.py": {
        "handle_record_clarification_request": frozenset({"ClarificationRequested"}),
        "handle_record_clarification_response": frozenset({"ClarificationResponded"}),
        "handle_record_approval_decision": frozenset({"ApprovalDecision"}),
    },
    "src/orchestrator/workflow/engine/engine.py": {
        "complete_verification": frozenset({"StepCompleted"}),
        "force_accept": frozenset({"StepCompleted"}),
    },
    "src/orchestrator/workflow/service.py": {
        "complete_fan_out_parent": frozenset({"StepCompleted"}),
        "execute_script_task": frozenset({"StepCompleted"}),
        "complete_recovery_skip": frozenset({"StepCompleted"}),
        "force_accept_task": frozenset({"ApprovalDecision"}),
    },
    "src/orchestrator/workflow/signals/runtime.py": {
        "_run_loop": frozenset({"ApprovalRequested"}),
    },
}
DIRECT_WRITE_OWNERS: dict[str, dict[str, frozenset[str]]] = {
    "src/orchestrator/workflow/commands/status_mutations.py": {
        # Mutations are made only to the deep copy used to derive one accepted
        # manual skip/progression batch.
        "handle_skip_manual_gate": frozenset(
            {
                "status",
                "pause_reason",
                "last_error",
                "current_step_index",
                "skipped",
                "skip_reason",
                "completed",
            }
        ),
        # Conditional same-status SQL writes reserve the current row and task
        # for the semantic fan-out start before event append.
        "handle_start_fan_out_parent": frozenset({"SQL status update"}),
    },
    "src/orchestrator/workflow/commands/attempt_and_fanout.py": {
        # Same-status CAS reservations guard the derived child rewind target.
        "handle_retry_fan_out_child": frozenset({"SQL status update"}),
    },
}
INITIAL_STATE_FILES = frozenset(
    {
        "src/orchestrator/state/factory.py",
        "src/orchestrator/db/projections/run_state.py",
        "src/orchestrator/db/projections/task_state.py",
    }
)

TASK_POLICY_FILE = "src/orchestrator/workflow/engine/transitions.py"
COPY_POLICY_INPUTS = {
    "decide_task_transition": "task",
    "decide_step_progression": "run",
    "decide_step_rewind": "run",
    "decide_recover_to_task": "run",
}
IN_MEMORY_ADAPTERS = {
    "_apply_task_decision_to_legacy_object": "decide_task_transition",
    "check_step_progression": "decide_step_progression",
    "check_run_completion": "decide_run_completion",
}
ACCEPTED_EVENT_FACTORIES = {
    TASK_POLICY_FILE: {
        "legacy_task_event_from_decision": "decision.accepted",
        "task_reverted_event_from_decision": "decision.accepted",
    },
    "src/orchestrator/workflow/legacy_policy.py": {
        "legacy_run_event_from_decision": "decision.accepted",
        "legacy_fan_out_reset_event_from_decision": "decision.accepted",
    },
}


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    code: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.code}: {self.detail}"


def _entity_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return None


def _is_lifecycle_target(node: ast.expr, known_entities: set[str]) -> bool:
    if not isinstance(node, ast.Attribute) or node.attr not in LIFECYCLE_FIELDS:
        return False
    entity = _entity_name(node.value)
    if entity is None:
        return False
    return (
        entity in known_entities
        or entity
        in {
            "candidate",
            "candidate_step",
            "candidate_next_step",
            "copy_task",
            "copy_step",
            "rewound_step",
            "rewound_task",
            "run",
            "task",
            "step",
            "child",
            "current_run",
            "current_task",
            "current_step",
            "target_run",
            "target_task",
            "target_step",
            "updated_run",
            "runtime_task",
            "workflow_run",
            "run_row",
            "task_row",
            "step_row",
        }
        or entity.endswith(("_run", "_task", "_step", "_run_row", "_task_row", "_step_row"))
    )


def _is_proven_copy_target(node: ast.Attribute, owner_function: str) -> bool:
    entity = _entity_name(node.value)
    return bool(
        entity is not None
        and (
            entity.startswith(("candidate", "copy_", "rewound_"))
            or (owner_function == "_reset_step_for_loop" and entity == "task")
        )
    )


def _has_explicit_copy(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    input_name: str,
    copy_name: str = "candidate",
) -> bool:
    return any(
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and statement.targets[0].id == copy_name
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Attribute)
        and statement.value.func.attr == "model_copy"
        and isinstance(statement.value.func.value, ast.Name)
        and statement.value.func.value.id == input_name
        and any(
            keyword.arg == "deep"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in statement.value.keywords
        )
        for statement in function.body
    )


def _copy_argument(node: ast.Call) -> bool:
    if not node.args:
        return False
    first = node.args[0]
    while isinstance(first, (ast.Attribute, ast.Subscript)):
        first = first.value
    return isinstance(first, ast.Name) and first.id.startswith(("candidate", "copy_", "rewound_"))


def _policy_copy_proofs(tree: ast.AST, relative: str) -> tuple[set[str], list[Violation]]:
    if relative != TASK_POLICY_FILE:
        return set(), []
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    trusted: set[str] = set()
    violations: list[Violation] = []
    for name, input_name in COPY_POLICY_INPUTS.items():
        function = functions.get(name)
        if function is None:
            continue
        if _has_explicit_copy(function, input_name):
            trusted.add(name)
        else:
            violations.append(Violation(relative, function.lineno, "unproven-policy-copy", name))
    callers: dict[str, list[tuple[str, ast.Call]]] = {}
    for caller_name, function in functions.items():
        for call in ast.walk(function):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
                callers.setdefault(call.func.id, []).append((caller_name, call))
    changed = True
    while changed:
        changed = False
        for name in functions:
            sites = callers.get(name, [])
            if (
                name.startswith("_")
                and name not in trusted
                and sites
                and all(caller in trusted and _copy_argument(call) for caller, call in sites)
            ):
                trusted.add(name)
                changed = True
    return trusted, violations


def _accepted_guard(function: ast.FunctionDef) -> bool:
    return any(
        isinstance(statement, ast.If)
        and any(
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, ast.Not)
            and isinstance(node.operand, ast.Attribute)
            and node.operand.attr == "accepted"
            and isinstance(node.operand.value, ast.Name)
            and node.operand.value.id == "decision"
            for node in ast.walk(statement.test)
        )
        and any(isinstance(node, ast.Raise) for body in statement.body for node in ast.walk(body))
        for statement in function.body
    )


def _event_status_comes_from_decision(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and ast.unparse(node) == "decision.task.status"


def _proven_adapters_and_factories(
    tree: ast.AST, relative: str
) -> tuple[set[str], set[str], list[Violation]]:
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    adapters: set[str] = set()
    factories: set[str] = set()
    violations: list[Violation] = []
    if relative == TASK_POLICY_FILE:
        for name, required_decision in IN_MEMORY_ADAPTERS.items():
            function = functions.get(name)
            if function is None:
                continue
            if required_decision in {
                call.func.id
                for call in ast.walk(function)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            }:
                adapters.add(name)
            else:
                violations.append(
                    Violation(relative, function.lineno, "adapter-bypasses-policy", name)
                )
    for name in ACCEPTED_EVENT_FACTORIES.get(relative, {}):
        function = functions.get(name)
        if function is None:
            continue
        if _accepted_guard(function):
            factories.add(name)
        else:
            violations.append(Violation(relative, function.lineno, "unguarded-event-factory", name))
    return adapters, factories, violations


def _targets(node: ast.expr) -> tuple[ast.expr, ...]:
    if isinstance(node, (ast.Tuple, ast.List)):
        return tuple(child for element in node.elts for child in _targets(element))
    return (node,)


def _graph_lifecycle_construction(node: ast.Call) -> bool:
    function = node.func
    function_name = (
        function.id
        if isinstance(function, ast.Name)
        else function.attr
        if isinstance(function, ast.Attribute)
        else None
    )
    if function_name in {"make_event", "event_factory", "EventEnvelope"}:
        if node.args and isinstance(node.args[0], ast.Constant):
            return node.args[0].value == "run_lifecycle_changed"
        return any(
            keyword.arg == "event_type"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "run_lifecycle_changed"
            for keyword in node.keywords
        )
    return False


class _BoundaryVisitor(ast.NodeVisitor):
    def __init__(
        self,
        relative: str,
        policy_copy_functions: set[str],
        in_memory_adapters: set[str],
        accepted_factories: set[str],
        semantic_task_event_handlers: set[str],
        manual_skip_copy_proven: bool,
    ) -> None:
        self.relative = relative
        self.violations: list[Violation] = []
        self.event_aliases = {name: name for name in EVENT_NAMES}
        self.module_aliases: dict[str, str] = {}
        self.model_aliases = {name: name for name in ("RunModel", "TaskModel", "StepModel")}
        self.sql_update_aliases = {"update", "sql_update"}
        self.sql_select_aliases = {"select"}
        self.entity_bindings: list[dict[str, str]] = [{}]
        self.query_result_bindings: list[dict[str, tuple[str, bool]]] = [{}]
        self.event_class_bindings: list[dict[str, str | None]] = [{}]
        self.function_names: list[str] = []
        self.policy_copy_functions = policy_copy_functions
        self.in_memory_adapters = in_memory_adapters
        self.accepted_factories = accepted_factories
        self.semantic_task_event_handlers = semantic_task_event_handlers
        self.manual_skip_copy_proven = manual_skip_copy_proven

    def _violate(self, node: ast.AST, code: str, detail: str) -> None:
        self.violations.append(Violation(self.relative, node.lineno, code, detail))

    def _module_name(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self.module_aliases.get(node.id)
        if isinstance(node, ast.Attribute):
            parent = self._module_name(node.value)
            return f"{parent}.{node.attr}" if parent is not None else None
        return None

    def _event_name(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            for bindings in reversed(self.event_class_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return self.event_aliases.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr in EVENT_NAMES:
            if self._module_name(node.value) in {
                "orchestrator.workflow",
                "orchestrator.workflow.events",
            }:
                return node.attr
        return None

    def _model_name(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self.model_aliases.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr in SQL_LIFECYCLE_FIELDS:
            if self._module_name(node.value) in {
                "orchestrator.db",
                "orchestrator.db.models",
            }:
                return node.attr
        return None

    def _is_sql_update_function(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.sql_update_aliases
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "update"
            and self._module_name(node.value) in {"sqlalchemy", "sqlalchemy.sql"}
        )

    def _is_sql_select_function(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.sql_select_aliases
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "select"
            and self._module_name(node.value) in {"sqlalchemy", "sqlalchemy.sql"}
        )

    def _selected_model(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Call):
            if node.args and self._is_sql_select_function(node.func):
                return self._model_name(node.args[0])
            if isinstance(node.func, ast.Attribute) and node.func.attr in SELECT_CHAIN_METHODS:
                return self._selected_model(node.func.value)
        return None

    def _literal_values(self, node: ast.expr) -> dict[str, ast.expr]:
        if isinstance(node, ast.Dict):
            return {
                key.value: value
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "dict"
        ):
            return {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        return {}

    def _sql_values(self, node: ast.Call) -> dict[str, ast.expr]:
        values = {
            keyword.arg: keyword.value for keyword in node.keywords if keyword.arg is not None
        }
        for argument in node.args:
            values.update(self._literal_values(argument))
        for keyword in node.keywords:
            if keyword.arg is None:
                values.update(self._literal_values(keyword.value))
        return values

    def _sql_update_model(self, node: ast.Call) -> str | None:
        if node.args and self._is_sql_update_function(node.func):
            return self._model_name(node.args[0])
        return None

    def _lifecycle_sql_update(self, node: ast.Call) -> str | None:
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "values":
            return None
        for descendant in ast.walk(node.func.value):
            if (
                isinstance(descendant, ast.Call)
                and (model := self._sql_update_model(descendant)) is not None
            ):
                if SQL_LIFECYCLE_FIELDS[model].intersection(self._sql_values(node)):
                    return model
        return None

    def _same_lifecycle_reservation(self, node: ast.Call, model: str) -> bool:
        if not isinstance(node.func, ast.Attribute):
            return False
        lifecycle_values = {
            field: value
            for field, value in self._sql_values(node).items()
            if field in SQL_LIFECYCLE_FIELDS[model]
        }
        conditions = [
            condition
            for call in ast.walk(node.func.value)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "where"
            for condition in call.args
        ]
        return bool(lifecycle_values) and all(
            any(
                isinstance(condition, ast.Compare)
                and len(condition.ops) == 1
                and isinstance(condition.ops[0], ast.Eq)
                and len(condition.comparators) == 1
                and isinstance(condition.left, ast.Attribute)
                and condition.left.attr == field
                and self._model_name(condition.left.value) == model
                and ast.dump(condition.comparators[0]) == ast.dump(assigned)
                for condition in conditions
            )
            for field, assigned in lifecycle_values.items()
        )

    def _annotation_model(self, annotation: ast.expr) -> str | None:
        return next(
            (model for item in ast.walk(annotation) if (model := self._model_name(item))),
            None,
        )

    def _bound_model(self, name: str) -> str | None:
        for bindings in reversed(self.entity_bindings):
            if name in bindings:
                return bindings[name]
        return None

    def _bound_query_result(self, name: str) -> tuple[str, bool] | None:
        for bindings in reversed(self.query_result_bindings):
            if name in bindings:
                return bindings[name]
        return None

    def _query_result_from_value(self, value: ast.expr) -> tuple[str, bool] | None:
        if isinstance(value, ast.Await):
            return self._query_result_from_value(value.value)
        if isinstance(value, ast.Name):
            return self._bound_query_result(value.id)
        if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
            return None
        if value.func.attr in {"execute", "scalars"} and value.args:
            model = self._selected_model(value.args[0])
            if model is not None:
                return model, value.func.attr == "scalars"
        if value.func.attr == "scalars" and isinstance(value.func.value, ast.Name):
            query = self._bound_query_result(value.func.value.id)
            if query is not None:
                return query[0], True
        return None

    def _model_from_value(self, value: ast.expr) -> str | None:
        if isinstance(value, ast.Await):
            return self._model_from_value(value.value)
        if isinstance(value, ast.Name):
            return self._bound_model(value.id)
        if not isinstance(value, ast.Call):
            return None
        if isinstance(value.func, ast.Attribute) and value.func.attr == "get" and value.args:
            return self._model_name(value.args[0])
        if isinstance(value.func, ast.Name) and value.func.id == "cast" and value.args:
            return self._model_name(value.args[0])
        if isinstance(value.func, ast.Attribute):
            if value.func.attr == "scalar" and value.args:
                return self._selected_model(value.args[0])
            query = self._query_result_from_value(value.func.value)
            if query is not None:
                model, scalar_result = query
                if value.func.attr in {"scalar_one", "scalar_one_or_none"}:
                    return model
                if scalar_result and value.func.attr in {"first", "one", "one_or_none"}:
                    return model
        return None

    def _record_binding(self, target: ast.expr, model: str | None) -> None:
        if not isinstance(target, ast.Name):
            return
        bindings = self.entity_bindings[-1]
        if model is None:
            bindings.pop(target.id, None)
        else:
            bindings[target.id] = model

    def _record_query_result_binding(
        self, target: ast.expr, query: tuple[str, bool] | None
    ) -> None:
        if not isinstance(target, ast.Name):
            return
        bindings = self.query_result_bindings[-1]
        if query is None:
            bindings.pop(target.id, None)
        else:
            bindings[target.id] = query

    def _record_event_class_binding(self, target: ast.expr, event: str | None) -> None:
        if isinstance(target, ast.Name):
            self.event_class_bindings[-1][target.id] = event

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name in {
                "orchestrator.workflow",
                "orchestrator.workflow.events",
                "orchestrator.db",
                "orchestrator.db.models",
                "sqlalchemy",
                "sqlalchemy.sql",
            }:
                binding = alias.asname or alias.name.split(".")[0]
                self.module_aliases[binding] = alias.name if alias.asname else binding
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name in EVENT_NAMES:
                self.event_aliases[alias.asname or alias.name] = alias.name
            if node.module == "orchestrator.workflow" and alias.name == "events":
                self.module_aliases[alias.asname or alias.name] = "orchestrator.workflow.events"
            if node.module == "orchestrator" and alias.name == "workflow":
                self.module_aliases[alias.asname or alias.name] = "orchestrator.workflow"
            if node.module == "orchestrator" and alias.name == "db":
                self.module_aliases[alias.asname or alias.name] = "orchestrator.db"
            if node.module == "sqlalchemy" and alias.name == "sql":
                self.module_aliases[alias.asname or alias.name] = "sqlalchemy.sql"
            if node.module in {"sqlalchemy", "sqlalchemy.sql"}:
                if alias.name == "update":
                    self.sql_update_aliases.add(alias.asname or alias.name)
                if alias.name == "select":
                    self.sql_select_aliases.add(alias.asname or alias.name)
            if node.module in {"orchestrator.db", "orchestrator.db.models"} and alias.name in {
                "RunModel",
                "TaskModel",
                "StepModel",
            }:
                self.model_aliases[alias.asname or alias.name] = alias.name
            if alias.name in GENERIC_SETTER_NAMES and self.relative != (
                "src/orchestrator/workflow/commands/status_mutations.py"
            ):
                self._violate(node, "public-generic-status-setter", alias.name)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name in GENERIC_SETTER_NAMES:
            self._violate(node, "public-generic-status-setter", node.name)
        if self.relative.startswith("src/orchestrator/workflow/commands/") and node.name.endswith(
            "Command"
        ):
            for statement in node.body:
                if not isinstance(statement, ast.AnnAssign) or not isinstance(
                    statement.target, ast.Name
                ):
                    continue
                field_name = statement.target.id
                lifecycle_status = field_name == "status" and any(
                    isinstance(item, ast.Name) and item.id in {"RunStatus", "TaskStatus"}
                    for item in ast.walk(statement.annotation)
                )
                if field_name in GENERIC_STATUS_FIELDS or lifecycle_status:
                    self._violate(
                        statement,
                        "public-generic-status-setter",
                        f"{node.name}.{field_name}",
                    )
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.function_names.append(node.name)
        self.entity_bindings.append({})
        self.query_result_bindings.append({})
        self.event_class_bindings.append({})
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            self._record_event_class_binding(ast.Name(id=argument.arg, ctx=ast.Store()), None)
            if argument.annotation is not None:
                model = self._annotation_model(argument.annotation)
                self._record_binding(ast.Name(id=argument.arg, ctx=ast.Store()), model)
        self.generic_visit(node)
        self.entity_bindings.pop()
        self.query_result_bindings.pop()
        self.event_class_bindings.pop()
        self.function_names.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name in GENERIC_SETTER_NAMES:
            self._violate(node, "public-generic-status-setter", node.name)
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if node.name in GENERIC_SETTER_NAMES:
            self._violate(node, "public-generic-status-setter", node.name)
        self._visit_function(node)

    def visit_Call(self, node: ast.Call) -> None:
        owner_function = self.function_names[-1] if self.function_names else ""
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in EVENT_FACTORY_METHODS
            and (event_name := self._event_name(node.func.value)) is not None
        ):
            accepted_history_decode = (
                self.relative == "src/orchestrator/workflow/signals/consumer.py"
                and owner_function == "_rebuild_projector"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "RunStatusChanged"
                and node.func.attr == "model_validate"
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "data"
                and not node.keywords
            )
            if not accepted_history_decode:
                self._violate(node, "unauthorized-transition-producer", event_name)
        call_name = (
            node.func.id
            if isinstance(node.func, ast.Name)
            else node.func.attr
            if isinstance(node.func, ast.Attribute)
            else ""
        )
        status_fields = STATUS_BEARING_EVENTS.get(call_name, frozenset())
        creation_fact = self.relative == "src/orchestrator/workflow/commands/run_lifecycle.py" and (
            owner_function in {"expand_run_snapshot_for_projection", "handle_create_run"}
        )
        for keyword in node.keywords:
            if (
                keyword.arg in status_fields
                and not creation_fact
                and owner_function not in self.policy_copy_functions
                and owner_function not in self.accepted_factories
                and not (
                    owner_function in self.semantic_task_event_handlers
                    and _event_status_comes_from_decision(keyword.value)
                )
            ):
                self._violate(
                    node,
                    "unauthorized-transition-producer",
                    f"{call_name}.{keyword.arg}",
                )
        if (
            self.relative != "src/orchestrator/graph/commands/lifecycle.py"
            and _graph_lifecycle_construction(node)
        ):
            self._violate(node, "unauthorized-graph-lifecycle-producer", "run_lifecycle_changed")
        direct_write_allowance = DIRECT_WRITE_OWNERS.get(self.relative, {}).get(
            owner_function, frozenset()
        )
        if owner_function == "handle_skip_manual_gate" and not self.manual_skip_copy_proven:
            direct_write_allowance = frozenset()
        sql_model = self._lifecycle_sql_update(node)
        if (
            self.relative not in INITIAL_STATE_FILES
            and sql_model is not None
            and not self._same_lifecycle_reservation(node, sql_model)
            and "SQL status update" not in direct_write_allowance
        ):
            self._violate(node, "unauthorized-lifecycle-write", "SQL status update")
        constructor = self._event_name(node.func)
        allowed = EVENT_OWNERS.get(self.relative, {}).get(owner_function, frozenset())
        if (
            constructor is not None
            and constructor not in allowed
            and owner_function not in self.policy_copy_functions
            and owner_function not in self.accepted_factories
        ):
            self._violate(node, "unauthorized-transition-producer", constructor)
        self.generic_visit(node)

    def _check_target(self, target: ast.expr) -> None:
        if self.relative in INITIAL_STATE_FILES:
            return
        owner_function = self.function_names[-1] if self.function_names else ""
        allowed_fields = DIRECT_WRITE_OWNERS.get(self.relative, {}).get(owner_function, frozenset())
        if owner_function == "handle_skip_manual_gate" and not self.manual_skip_copy_proven:
            allowed_fields = frozenset()
        for node in _targets(target):
            if (
                _is_lifecycle_target(
                    node,
                    {name for bindings in self.entity_bindings for name in bindings},
                )
                and isinstance(node, ast.Attribute)
                and node.attr not in allowed_fields
                and not (
                    owner_function in self.policy_copy_functions
                    and _is_proven_copy_target(node, owner_function)
                )
                and owner_function not in self.in_memory_adapters
            ):
                self._violate(node, "unauthorized-lifecycle-write", ast.unparse(node))

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._check_target(target)
        if self.relative.endswith("/__init__.py") and isinstance(node.value, (ast.List, ast.Tuple)):
            if any(
                isinstance(item, ast.Constant) and item.value in GENERIC_SETTER_NAMES
                for item in node.value.elts
            ):
                self._violate(node, "public-generic-status-setter", "__all__")
        self.generic_visit(node)
        model = self._model_from_value(node.value)
        query = self._query_result_from_value(node.value)
        event = self._event_name(node.value)
        for target in node.targets:
            self._record_binding(target, model)
            self._record_query_result_binding(target, query)
            self._record_event_class_binding(target, event)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._check_target(node.target)
        self.generic_visit(node)
        model = self._annotation_model(node.annotation)
        if model is None and node.value is not None:
            model = self._model_from_value(node.value)
        self._record_binding(node.target, model)
        self._record_query_result_binding(
            node.target,
            self._query_result_from_value(node.value) if node.value is not None else None,
        )
        self._record_event_class_binding(
            node.target, self._event_name(node.value) if node.value is not None else None
        )

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._check_target(node.target)
        self.generic_visit(node)


def check_transition_ownership_boundaries(
    root: Path, *, paths: tuple[Path, ...] | None = None
) -> list[Violation]:
    """Scan production Python sources, or explicit source fixtures in tests."""
    if paths is None:
        paths = tuple(sorted((root / PRODUCTION_ROOT).rglob("*.py")))
    violations: list[Violation] = []
    for path in paths:
        if not path.exists():
            continue
        relative = path.relative_to(root).as_posix()
        if not relative.startswith(PRODUCTION_ROOT):
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        policy_copy_functions, copy_violations = _policy_copy_proofs(tree, relative)
        in_memory_adapters, accepted_factories, proof_violations = _proven_adapters_and_factories(
            tree, relative
        )
        semantic_task_event_handlers = {
            function.name
            for function in tree.body
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
            and "decide_task_transition"
            in {
                call.func.id
                for call in ast.walk(function)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            }
            and _accepted_guard(function)
        }
        manual_skip = next(
            (
                function
                for function in tree.body
                if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
                and function.name == "handle_skip_manual_gate"
            ),
            None,
        )
        manual_skip_copy_proven = manual_skip is not None and _has_explicit_copy(
            manual_skip, "run", "run"
        )
        if (
            relative == "src/orchestrator/workflow/commands/status_mutations.py"
            and manual_skip is not None
            and not manual_skip_copy_proven
        ):
            violations.append(
                Violation(relative, manual_skip.lineno, "unproven-manual-copy", manual_skip.name)
            )
        if relative == "src/orchestrator/workflow/commands/step_gates.py":
            approval_handler = next(
                (
                    function
                    for function in tree.body
                    if isinstance(function, ast.AsyncFunctionDef)
                    and function.name == "handle_record_step_human_approval"
                ),
                None,
            )
            if approval_handler is not None and (
                not _accepted_guard(approval_handler)
                or not any(
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "decide_step_human_approval"
                    for call in ast.walk(approval_handler)
                )
            ):
                violations.append(
                    Violation(
                        relative,
                        approval_handler.lineno,
                        "unproven-step-approval",
                        approval_handler.name,
                    )
                )
        violations.extend(copy_violations)
        violations.extend(proof_violations)
        visitor = _BoundaryVisitor(
            relative,
            policy_copy_functions,
            in_memory_adapters,
            accepted_factories,
            semantic_task_event_handlers,
            manual_skip_copy_proven,
        )
        visitor.visit(tree)
        violations.extend(visitor.violations)
    return violations


if __name__ == "__main__":
    project_root = Path(__file__).resolve().parents[1]
    failures = check_transition_ownership_boundaries(project_root)
    for failure in failures:
        print(failure)
    if failures:
        sys.exit(1)
    print("transition ownership boundary: passed")
