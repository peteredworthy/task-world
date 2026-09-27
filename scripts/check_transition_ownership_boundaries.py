#!/usr/bin/env python3
"""Reject lifecycle decisions and writes outside their designated owners.

The accepted event classes remain public for decoding historical events. This
check restricts *production* event construction and mutable status writes; it
does not ask replay projectors to rerun contemporary command policy.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


PRODUCTION_ROOT = "src/orchestrator/"
EVENT_NAMES = frozenset(
    {
        "RunStatusChanged",
        "TaskStatusChanged",
        "StepSkipped",
        "StepIndexRewound",
        "RunStepBackward",
        "RunStepAdvanced",
        "TaskReverted",
        "FanOutChildrenReset",
        "FanOutChildRetried",
        "StepCompleted",
        "StepRepeated",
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
ANY_SCOPED_ENTITY = "<any scoped ORM entity>"
SQL_LIFECYCLE_FIELDS: dict[str, frozenset[str]] = {
    "RunModel": frozenset({"status", "pause_reason", "last_error", "current_step_index"}),
    "TaskModel": frozenset(
        {"status", "current_attempt", "pending_action_type", "pending_clarification_id"}
    ),
    "StepModel": frozenset({"completed", "skipped", "skip_reason", "human_approval"}),
}
SQL_LIFECYCLE_TABLE_FIELDS = {
    "runs": SQL_LIFECYCLE_FIELDS["RunModel"],
    "tasks": SQL_LIFECYCLE_FIELDS["TaskModel"],
    "steps": SQL_LIFECYCLE_FIELDS["StepModel"],
}
# Scoped ORM relationships. The target is the mapped entity reached by the
# attribute; collection relationships need element provenance for indexing and
# iteration. Keep this aligned with the Run/Step/Task mappings in db/orm/models.py.
ORM_RELATIONSHIPS: dict[str, dict[str, tuple[str, bool]]] = {
    "RunModel": {"steps": ("StepModel", True)},
    "StepModel": {"run": ("RunModel", False), "tasks": ("TaskModel", True)},
    "TaskModel": {"step": ("StepModel", False)},
}
SQL_TOKEN = re.compile(
    r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|"
    r"`(?:``|[^`])*`|\[[^\]]*\]|[A-Za-z_][A-Za-z0-9_]*|:[A-Za-z_][A-Za-z0-9_]*|\d+|[=,().;]|\S",
    re.DOTALL,
)
SELECT_CHAIN_METHODS = frozenset(
    {
        # These return a query/select with the same selected-value shape.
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
        "yield_per",
        "execution_options",
        "from_statement",
        "slice",
        "select_from",
        "with_for_update",
        "populate_existing",
        "union",
        "union_all",
        "intersect",
        "intersect_all",
        "except_",
        "except_all",
        "prefix_with",
        "enable_assertions",
    }
)
SQL_UPDATE_CHAIN_METHODS = frozenset(
    {
        "where",
        "filter",
        "filter_by",
        "values",
        "ordered_values",
        "returning",
        "execution_options",
        "prefix_with",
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
    "src/orchestrator/workflow/service.py": {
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
    "decide_transition_conditions": "run",
}
RETIRED_TRANSITION_ADAPTERS = frozenset(
    {
        "_apply_task_decision_to_legacy_object",
        "check_step_progression",
        "check_run_completion",
        "transition_to_building",
        "transition_to_verifying",
        "transition_to_recovering",
        "transition_to_pending_clarification",
        "transition_from_clarification",
        "transition_to_pending_approval",
        "transition_from_approval",
        "transition_after_verification",
        "transition_force_accept",
    }
)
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


@dataclass(frozen=True)
class _SqlUpdate:
    model: str
    conditions: tuple[ast.expr, ...] = ()


@dataclass(frozen=True)
class _QueryRows:
    models: tuple[str | None, ...]
    shape: Literal["row", "model", "mapping"]

    @property
    def first_model(self) -> str | None:
        return self.models[0] if self.models else None


def _literal_sql_lifecycle_write(sql: str) -> str | None:
    """Recognize literal SQL write sinks for scoped legacy tables."""
    tokens: list[str] = []
    for match in SQL_TOKEN.finditer(sql):
        token = match.group()
        if token.startswith(("--", "/*")):
            continue
        if token.startswith("'"):
            tokens.append("<string>")
        elif token.startswith(('"', "`", "[")):
            tokens.append(token[1:-1].lower())
        else:
            tokens.append(token.lower())
    if len(tokens) < 4:
        return None
    operation_index = 0
    if tokens[0] == "with":
        depth = 0
        for index, token in enumerate(tokens):
            if token == "(":
                depth += 1
            elif token == ")":
                depth -= 1
            elif depth == 0 and token in {"update", "insert", "replace"}:
                operation_index = index
                break
    if tokens[operation_index] in {"insert", "replace"}:
        try:
            table_index = tokens.index("into", operation_index + 1) + 1
        except ValueError:
            return None
        table = tokens[table_index]
        if len(tokens) > table_index + 2 and tokens[table_index + 1] == ".":
            table = tokens[table_index + 2]
        return f"raw SQL INSERT {table}" if table in SQL_LIFECYCLE_TABLE_FIELDS else None
    if tokens[operation_index] != "update":
        return None
    table_index = operation_index + 1
    if tokens[table_index] == "or" and len(tokens) > table_index + 2:
        table_index += 2
    table = tokens[table_index]
    if len(tokens) > table_index + 2 and tokens[table_index + 1] == ".":
        table = tokens[table_index + 2]
    fields = SQL_LIFECYCLE_TABLE_FIELDS.get(table)
    if fields is None:
        return None
    try:
        set_index = tokens.index("set", table_index + 1)
    except ValueError:
        return None
    assignments: list[list[str]] = []
    assignment: list[str] = []
    depth = 0
    for token in tokens[set_index + 1 :]:
        if depth == 0 and token in {"where", "returning", ";"}:
            break
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        if token == "," and depth == 0:
            assignments.append(assignment)
            assignment = []
        else:
            assignment.append(token)
    assignments.append(assignment)
    for assignment in assignments:
        if "=" not in assignment:
            continue
        equal_index = assignment.index("=")
        left = assignment[:equal_index]
        right = assignment[equal_index + 1 :]
        if left[:1] == ["("] and left[-1:] == [")"]:
            tuple_fields = {token for token in left[1:-1] if token != ","}
            protected = tuple_fields.intersection(fields)
            if protected:
                return f"raw SQL {table}.{sorted(protected)[0]}"
            continue
        if not left or len(left) not in {1, 3} or (len(left) == 3 and left[1] != "."):
            continue
        field = left[-1]
        if field not in fields:
            continue
        # A literal self-assignment reserves the row without changing this field.
        if right == [field] or (len(right) == 3 and right[1:] == [".", field]):
            continue
        return f"raw SQL {table}.{field}"
    return None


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
    seen: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        retired_name: str | None = None
        if isinstance(node, ast.alias) and node.name in RETIRED_TRANSITION_ADAPTERS:
            retired_name = node.name
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in RETIRED_TRANSITION_ADAPTERS:
                retired_name = node.name
        elif isinstance(node, ast.Name) and node.id in RETIRED_TRANSITION_ADAPTERS:
            retired_name = node.id
        elif isinstance(node, ast.Attribute) and node.attr in RETIRED_TRANSITION_ADAPTERS:
            retired_name = node.attr
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in RETIRED_TRANSITION_ADAPTERS
        ):
            retired_name = node.value
        if retired_name is not None and (node.lineno, retired_name) not in seen:
            seen.add((node.lineno, retired_name))
            violations.append(
                Violation(relative, node.lineno, "retired-transition-adapter", retired_name)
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
        self.sql_insert_aliases: set[str] = set()
        self.sql_select_aliases = {"select"}
        self.sql_text_aliases: set[str] = set()
        self.sql_aliased_aliases: set[str] = set()
        self.entity_bindings: list[dict[str, str | None]] = [{}]
        self.query_result_bindings: list[dict[str, _QueryRows | None]] = [{}]
        self.collection_bindings: list[dict[str, _QueryRows | None]] = [{}]
        self.partition_bindings: list[dict[str, _QueryRows | None]] = [{}]
        self.row_bindings: list[dict[str, _QueryRows | None]] = [{}]
        self.model_instance_bindings: list[dict[str, tuple[str, frozenset[str] | None] | None]] = [
            {}
        ]
        self.event_class_bindings: list[dict[str, str | None]] = [{}]
        self.sql_update_bindings: list[dict[str, _SqlUpdate | None]] = [{}]
        self.sql_query_bindings: list[dict[str, str | None]] = [{}]
        self.mapping_bindings: list[dict[str, ast.expr | None]] = [{}]
        self.literal_sql_bindings: list[dict[str, str | None]] = [{}]
        self.sql_text_bindings: list[dict[str, str | None]] = [{}]
        self.sql_text_expression_bindings: list[dict[str, bool]] = [{}]
        self.table_bindings: list[dict[str, str | None]] = [{}]
        self.select_statement_bindings: list[dict[str, tuple[str | None, ...] | None]] = [{}]
        self.iterated_key_bindings: list[dict[str, frozenset[str] | None]] = [{}]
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
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr == "alias":
                return self._model_name(node.func.value)
            element = self._call_argument(node, 0, "element")
            if isinstance(node.func, ast.Name) and node.func.id in self.sql_aliased_aliases:
                return self._model_name(element) if element is not None else None
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "aliased"
                and self._module_name(node.func.value) == "sqlalchemy.orm"
            ):
                return self._model_name(element) if element is not None else None
        if isinstance(node, ast.Name):
            for bindings in reversed(self.table_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return self.model_aliases.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr == "__table__":
            return self._model_name(node.value)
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

    def _is_sql_insert_function(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.sql_insert_aliases
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "insert"
            and self._module_name(node.value)
            in {
                "sqlalchemy",
                "sqlalchemy.sql",
                "sqlalchemy.dialects.sqlite",
                "sqlalchemy.dialects.postgresql",
            }
        )

    def _lifecycle_sql_insert(self, node: ast.Call) -> str | None:
        if self._is_sql_insert_function(node.func):
            target = self._call_argument(node, 0, "table")
            return self._model_name(target) if target is not None else None
        if isinstance(node.func, ast.Attribute) and node.func.attr == "insert":
            return self._model_name(node.func.value)
        return None

    def _is_sql_select_function(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.sql_select_aliases
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "select"
            and self._module_name(node.value) in {"sqlalchemy", "sqlalchemy.sql"}
        )

    def _is_sql_text_function(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.sql_text_aliases
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "text"
            and self._module_name(node.value) in {"sqlalchemy", "sqlalchemy.sql"}
        )

    def _literal_sql(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._literal_sql(node.left)
            right = self._literal_sql(node.right)
            return left + right if left is not None and right is not None else None
        if isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    parts.append(part.value)
                elif isinstance(part, ast.FormattedValue) and part.format_spec is None:
                    value = self._literal_sql(part.value)
                    if value is None:
                        return None
                    parts.append(value)
                else:
                    return None
            return "".join(parts)
        if isinstance(node, ast.Name):
            for bindings in reversed(self.literal_sql_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return None
        if isinstance(node, ast.Call) and node.args and self._is_sql_text_function(node.func):
            return self._literal_sql(node.args[0])
        return None

    def _sql_text_literal(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            for bindings in reversed(self.sql_text_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return None
        if isinstance(node, ast.Call) and node.args and self._is_sql_text_function(node.func):
            return self._literal_sql(node.args[0])
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"bindparams", "columns", "execution_options"}
        ):
            return self._sql_text_literal(node.func.value)
        return None

    def _is_sql_text_expression(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            for bindings in reversed(self.sql_text_expression_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return False
        if isinstance(node, ast.Call):
            if self._is_sql_text_function(node.func):
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "bindparams",
                "columns",
                "execution_options",
            }:
                return self._is_sql_text_expression(node.func.value)
        return False

    def _literal_raw_sql_write(self, node: ast.Call) -> str | None:
        if not isinstance(node.func, ast.Attribute):
            return None
        if node.func.attr == "exec_driver_sql":
            statement = self._call_argument(node, 0, "statement")
            if statement is None:
                return None
            sql = self._literal_sql(statement)
        elif node.func.attr == "execute":
            statement = self._call_argument(node, 0, "statement")
            if statement is None or not self._is_sql_text_expression(statement):
                return None
            sql = self._sql_text_literal(statement)
        else:
            return None
        return _literal_sql_lifecycle_write(sql) if sql is not None else "unresolved raw SQL"

    def _selected_models(self, node: ast.expr) -> tuple[str | None, ...] | None:
        if isinstance(node, ast.Name):
            for bindings in reversed(self.select_statement_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return None
        if isinstance(node, ast.Call):
            if node.args and self._is_sql_select_function(node.func):
                return tuple(self._model_name(argument) for argument in node.args)
            if isinstance(node.func, ast.Attribute) and node.func.attr == "query":
                return tuple(self._model_name(argument) for argument in node.args)
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "with_only_columns",
                "with_entities",
            }:
                return tuple(self._model_name(argument) for argument in node.args)
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "add_columns",
                "add_entity",
            }:
                previous = self._selected_models(node.func.value)
                return (
                    (*previous, *(self._model_name(argument) for argument in node.args))
                    if previous is not None
                    else None
                )
            if isinstance(node.func, ast.Attribute) and node.func.attr in SELECT_CHAIN_METHODS:
                return self._selected_models(node.func.value)
        return None

    def _selected_model(self, node: ast.expr) -> str | None:
        models = self._selected_models(node)
        return models[0] if models else None

    def _field_key(self, node: ast.expr, model: str) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "c"
            and self._model_name(node.value.value) == model
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            return node.slice.value
        if isinstance(node, ast.Attribute):
            column_owner = node.value
            if isinstance(column_owner, ast.Attribute) and column_owner.attr == "c":
                column_owner = column_owner.value
            if self._model_name(column_owner) == model:
                return node.attr
        return None

    def _bound_mapping(self, name: str) -> ast.expr | None:
        for bindings in reversed(self.mapping_bindings):
            if name in bindings:
                return bindings[name]
        return None

    def _literal_values(
        self, node: ast.expr, model: str, seen: frozenset[int] = frozenset()
    ) -> dict[str, ast.expr] | None:
        if id(node) in seen:
            return None
        seen = seen | {id(node)}
        if isinstance(node, ast.Name):
            bound = self._bound_mapping(node.id)
            return self._literal_values(bound, model, seen) if bound is not None else None
        if isinstance(node, ast.Dict):
            values: dict[str, ast.expr] = {}
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None:
                    nested = self._literal_values(value, model, seen)
                    if nested is None:
                        return None
                    values.update(nested)
                elif (field := self._field_key(key, model)) is not None:
                    values[field] = value
                else:
                    return None
            return values
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "dict"
        ):
            if len(node.args) > 1:
                return None
            values = self._literal_values(node.args[0], model, seen) if node.args else {}
            if values is None:
                return None
            values.update({keyword.arg: keyword.value for keyword in node.keywords if keyword.arg})
            for keyword in node.keywords:
                if keyword.arg is None:
                    nested = self._literal_values(keyword.value, model, seen)
                    if nested is None:
                        return None
                    values.update(nested)
            return values
        return None

    def _sql_values(self, node: ast.Call, model: str) -> dict[str, ast.expr] | None:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "ordered_values":
            ordered: dict[str, ast.expr] = {}
            for pair in node.args:
                if not isinstance(pair, (ast.Tuple, ast.List)) or len(pair.elts) != 2:
                    return None
                field = self._field_key(pair.elts[0], model)
                if field is None:
                    return None
                ordered[field] = pair.elts[1]
            return ordered
        values = {
            keyword.arg: keyword.value for keyword in node.keywords if keyword.arg is not None
        }
        for argument in node.args:
            nested = self._literal_values(argument, model)
            if nested is None:
                return None
            values.update(nested)
        for keyword in node.keywords:
            if keyword.arg is None:
                nested = self._literal_values(keyword.value, model)
                if nested is None:
                    return None
                values.update(nested)
        return values

    def _sql_update_info(self, node: ast.expr) -> _SqlUpdate | None:
        if isinstance(node, ast.Name):
            for bindings in reversed(self.sql_update_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return None
        if not isinstance(node, ast.Call):
            return None
        if self._is_sql_update_function(node.func):
            target = self._call_argument(node, 0, "table")
            model = self._model_name(target) if target is not None else None
            return _SqlUpdate(model) if model is not None else None
        if isinstance(node.func, ast.Attribute) and node.func.attr == "update":
            model = self._model_name(node.func.value)
            return _SqlUpdate(model) if model is not None else None
        if isinstance(node.func, ast.Attribute) and node.func.attr in SQL_UPDATE_CHAIN_METHODS:
            previous = self._sql_update_info(node.func.value)
            if previous is not None and node.func.attr == "where":
                return _SqlUpdate(previous.model, (*previous.conditions, *node.args))
            return previous
        return None

    def _lifecycle_sql_update(self, node: ast.Call) -> str | None:
        if not isinstance(node.func, ast.Attribute) or node.func.attr not in {
            "values",
            "ordered_values",
        }:
            return None
        update = self._sql_update_info(node.func.value)
        if update is not None:
            values = self._sql_values(node, update.model)
            if values is None or SQL_LIFECYCLE_FIELDS[update.model].intersection(values):
                return update.model
        return None

    def _same_lifecycle_reservation(self, node: ast.Call, model: str) -> bool:
        if not isinstance(node.func, ast.Attribute):
            return False
        values = self._sql_values(node, model)
        if values is None:
            return False
        lifecycle_values = {
            field: value for field, value in values.items() if field in SQL_LIFECYCLE_FIELDS[model]
        }
        update = self._sql_update_info(node.func.value)
        conditions = update.conditions if update is not None else ()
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

    def _sql_query_model(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            for bindings in reversed(self.sql_query_bindings):
                if node.id in bindings:
                    return bindings[node.id]
            return None
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return None
        if node.func.attr == "query" and node.args:
            return self._model_name(node.args[0])
        if node.func.attr == "with_entities" and len(node.args) == 1:
            return self._model_name(node.args[0])
        if node.func.attr in SELECT_CHAIN_METHODS:
            return self._sql_query_model(node.func.value)
        return None

    def _bulk_values(self, node: ast.expr, model: str) -> dict[str, ast.expr] | None:
        if isinstance(node, (ast.List, ast.Tuple)):
            values: dict[str, ast.expr] = {}
            for item in node.elts:
                nested = self._literal_values(item, model)
                if nested is None:
                    return None
                values.update(nested)
            return values
        return self._literal_values(node, model)

    def _call_argument(self, node: ast.Call, position: int, keyword: str) -> ast.expr | None:
        if len(node.args) > position:
            return node.args[position]
        return next((item.value for item in node.keywords if item.arg == keyword), None)

    def _bulk_lifecycle_write(self, node: ast.Call) -> str | None:
        if not isinstance(node.func, ast.Attribute):
            return None
        model: str | None = None
        payload: ast.expr | None = None
        if node.func.attr == "bulk_update_mappings":
            mapper = self._call_argument(node, 0, "mapper")
            model = self._model_name(mapper) if mapper is not None else None
            payload = self._call_argument(node, 1, "mappings")
        elif node.func.attr == "execute":
            statement = self._call_argument(node, 0, "statement")
            update = self._sql_update_info(statement) if statement is not None else None
            model = update.model if update is not None else None
            payload = self._call_argument(node, 1, "params")
        elif node.func.attr == "update":
            model = self._sql_query_model(node.func.value)
            payload = node.args[0] if node.args else None
        if model is None or payload is None:
            return None
        values = self._bulk_values(payload, model)
        return model if values is None or SQL_LIFECYCLE_FIELDS[model].intersection(values) else None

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

    def _known_entity_names(self) -> set[str]:
        effective: dict[str, str | None] = {}
        for bindings in self.entity_bindings:
            effective.update(bindings)
        return {name for name, model in effective.items() if model is not None}

    def _bound_query_result(self, name: str) -> _QueryRows | None:
        for bindings in reversed(self.query_result_bindings):
            if name in bindings:
                return bindings[name]
        return None

    def _result_model_at(
        self, models: tuple[str | None, ...], index: ast.expr | None
    ) -> str | None:
        position = 0 if index is None else index.value if isinstance(index, ast.Constant) else None
        if not isinstance(position, int) or not -len(models) <= position < len(models):
            return None
        return models[position]

    def _query_result_from_value(self, value: ast.expr) -> _QueryRows | None:
        if isinstance(value, ast.Await):
            return self._query_result_from_value(value.value)
        if isinstance(value, ast.Name):
            return self._bound_query_result(value.id)
        if isinstance(value, ast.Attribute) and value.attr == "t":
            return self._query_result_from_value(value.value)
        if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
            return None
        if value.func.attr in {"execute", "scalars"}:
            statement = self._call_argument(value, 0, "statement")
            models = self._selected_models(statement) if statement is not None else None
            if models is not None and any(model is not None for model in models):
                if value.func.attr == "scalars":
                    model = models[0]
                    return _QueryRows((model,), "model") if model is not None else None
                return _QueryRows(models, "row")
        if value.func.attr in {"with_entities", "add_entity"}:
            models = self._selected_models(value)
            if models is not None and any(model is not None for model in models):
                return _QueryRows(models, "model" if len(models) == 1 else "row")
        if value.func.attr in {"unique", "yield_per", "tuples"}:
            return self._query_result_from_value(value.func.value)
        if value.func.attr in {"scalars", "mappings", "columns"}:
            query = self._query_result_from_value(value.func.value)
            if query is not None:
                if value.func.attr == "scalars":
                    model = self._result_model_at(
                        query.models, self._call_argument(value, 0, "index")
                    )
                    return _QueryRows((model,), "model") if model is not None else None
                if value.func.attr == "columns":
                    selected = tuple(
                        self._result_model_at(query.models, selector)
                        if isinstance(selector, ast.Constant)
                        else self._model_name(selector)
                        for selector in value.args
                    )
                    return _QueryRows(selected, "row") if any(selected) else None
                return _QueryRows(query.models, "mapping")
        return None

    def _collection_rows(self, value: ast.expr) -> _QueryRows | None:
        """Return the scoped model and whether a SQLAlchemy collection yields models."""
        if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Slice):
            return self._collection_rows(value.value)
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            if value.func.id in {"reversed", "iter", "sorted"} and len(value.args) == 1:
                return self._iterable_rows(value.args[0])
            if value.func.id == "filter" and len(value.args) == 2:
                return self._iterable_rows(value.args[1])
        if isinstance(value, ast.Attribute):
            source = self._model_from_value(value.value)
            relation = ORM_RELATIONSHIPS.get(source or "", {}).get(value.attr)
            if relation is not None and relation[1]:
                return _QueryRows((relation[0],), "model")
        if isinstance(value, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            if len(value.generators) != 1:
                return None
            generator = value.generators[0]
            if not (
                isinstance(generator.target, ast.Name)
                and isinstance(value.elt, ast.Name)
                and value.elt.id == generator.target.id
            ):
                return None
            query = self._iterable_rows(generator.iter)
            return query if query is not None and query.shape == "model" else None
        if isinstance(value, ast.Name):
            for bindings in reversed(self.collection_bindings):
                if value.id in bindings:
                    return bindings[value.id]
            return None
        if not isinstance(value, ast.Call):
            return None
        if (
            isinstance(value.func, ast.Attribute)
            and value.func.attr == "values"
            and isinstance(value.func.value, ast.Attribute)
            and value.func.value.attr == "identity_map"
            and not value.args
            and not value.keywords
        ):
            # IdentityMap can hold several mapped classes, so protect every
            # scoped lifecycle field on values returned from it.
            return _QueryRows((ANY_SCOPED_ENTITY,), "model")
        if isinstance(value.func, ast.Name) and value.func.id in {"list", "tuple"}:
            if len(value.args) != 1 or value.keywords:
                return None
            return self._query_result_from_value(value.args[0]) or self._collection_rows(
                value.args[0]
            )
        if isinstance(value.func, ast.Attribute) and value.func.attr == "copy":
            return (
                self._collection_rows(value.func.value)
                if not value.args and not value.keywords
                else None
            )
        if not isinstance(value.func, ast.Attribute):
            return None
        if value.func.attr not in {"all", "fetchall", "fetchmany"}:
            return None
        query = self._query_result_from_value(value.func.value)
        if query is not None:
            return query
        model = self._sql_query_model(value.func.value) if value.func.attr == "all" else None
        return _QueryRows((model,), "model") if model is not None else None

    def _partition_rows(self, value: ast.expr) -> _QueryRows | None:
        if isinstance(value, ast.Name):
            for bindings in reversed(self.partition_bindings):
                if value.id in bindings:
                    return bindings[value.id]
            return None
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "partitions"
        ):
            return self._query_result_from_value(value.func.value)
        return None

    def _materialized_row(self, value: ast.expr) -> _QueryRows | None:
        if isinstance(value, ast.Await):
            return self._materialized_row(value.value)
        if isinstance(value, ast.Name):
            for bindings in reversed(self.row_bindings):
                if value.id in bindings:
                    return bindings[value.id]
            return None
        if isinstance(value, ast.Subscript):
            collection = self._collection_rows(value.value)
            if (
                collection is not None
                and collection.shape in {"row", "mapping"}
                and not isinstance(value.slice, ast.Slice)
            ):
                return collection
            return None
        if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
            return None
        if value.func.attr not in {"one", "one_or_none", "first", "fetchone"}:
            return None
        query = self._query_result_from_value(value.func.value)
        return query if query is not None and query.shape in {"row", "mapping"} else None

    def _constructed_model_fields(
        self, value: ast.expr
    ) -> tuple[str, frozenset[str] | None] | None:
        if isinstance(value, ast.Name):
            for bindings in reversed(self.model_instance_bindings):
                if value.id in bindings:
                    return bindings[value.id]
            return None
        if not isinstance(value, ast.Call):
            return None
        model = self._model_name(value.func)
        if model is None:
            return None
        values = self._sql_values(value, model)
        return model, frozenset(values) if values is not None else None

    def _merge_lifecycle_write(self, node: ast.Call) -> str | None:
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "merge":
            return None
        payload = self._call_argument(node, 0, "instance")
        constructed = self._constructed_model_fields(payload) if payload is not None else None
        if constructed is None:
            return None
        model, fields = constructed
        return model if fields is None or SQL_LIFECYCLE_FIELDS[model].intersection(fields) else None

    def _model_from_value(self, value: ast.expr) -> str | None:
        if isinstance(value, ast.Await):
            return self._model_from_value(value.value)
        if isinstance(value, ast.Name):
            return self._bound_model(value.id)
        if isinstance(value, ast.Attribute):
            row = self._materialized_row(value.value)
            if row is not None and value.attr in row.models:
                return value.attr
            source = self._model_from_value(value.value)
            relation = ORM_RELATIONSHIPS.get(source or "", {}).get(value.attr)
            return relation[0] if relation is not None and not relation[1] else None
        if isinstance(value, ast.Subscript):
            mapping = (
                self._bound_mapping(value.value.id)
                if isinstance(value.value, ast.Name)
                else value.value
            )
            if isinstance(mapping, ast.DictComp) and not isinstance(value.slice, ast.Slice):
                if len(mapping.generators) == 1:
                    generator = mapping.generators[0]
                    if (
                        isinstance(generator.target, ast.Name)
                        and isinstance(mapping.value, ast.Name)
                        and mapping.value.id == generator.target.id
                    ):
                        query = self._iterable_rows(generator.iter)
                        if query is not None and query.shape == "model":
                            return query.first_model
            collection = self._collection_rows(value.value)
            if (
                collection is not None
                and collection.shape == "model"
                and not isinstance(value.slice, ast.Slice)
            ):
                return collection.first_model
            row = self._materialized_row(value.value)
            if row is not None and isinstance(value.slice, ast.Constant):
                if row.shape == "row" and isinstance(value.slice.value, int):
                    index = value.slice.value
                    return (
                        row.models[index] if -len(row.models) <= index < len(row.models) else None
                    )
                if row.shape == "mapping" and value.slice.value in row.models:
                    return value.slice.value if isinstance(value.slice.value, str) else None
            return None
        if not isinstance(value, ast.Call):
            return None
        if isinstance(value.func, ast.Name) and value.func.id == "next" and value.args:
            query = self._query_result_from_value(value.args[0])
            return query.first_model if query is not None and query.shape == "model" else None
        if isinstance(value.func, ast.Attribute) and value.func.attr in {"get", "get_one"}:
            entity = self._call_argument(value, 0, "entity")
            model = self._model_name(entity) if entity is not None else None
            return model if model is not None else self._sql_query_model(value.func.value)
        if isinstance(value.func, ast.Name) and value.func.id == "cast" and value.args:
            return self._model_name(value.args[0])
        if isinstance(value.func, ast.Attribute):
            if value.func.attr == "pop":
                collection = self._collection_rows(value.func.value)
                if collection is not None and collection.shape == "model":
                    return collection.first_model
            if value.func.attr == "scalar":
                statement = self._call_argument(value, 0, "statement")
                model = self._selected_model(statement) if statement is not None else None
                if model is not None:
                    return model
                query = self._query_result_from_value(value.func.value)
                return query.first_model if query is not None else None
            if value.func.attr in {"one", "one_or_none", "first"}:
                query_model = self._sql_query_model(value.func.value)
                if query_model is not None:
                    return query_model
            query = self._query_result_from_value(value.func.value)
            if query is not None:
                model, shape = query.first_model, query.shape
                if value.func.attr in {"scalar_one", "scalar_one_or_none"}:
                    return model
                if shape == "model" and value.func.attr in {"first", "one", "one_or_none"}:
                    return model
        return None

    def _mapping_iteration_keys(self, node: ast.expr) -> frozenset[str] | None:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return None
        if node.func.attr != "items" or node.args or node.keywords:
            return None
        keys: set[str] = set()
        for model in SQL_LIFECYCLE_FIELDS:
            values = self._literal_values(node.func.value, model)
            if values is not None:
                keys.update(values)
        return frozenset(keys) if keys else None

    def _setattr_keys(self, node: ast.expr) -> frozenset[str] | None:
        literal = self._literal_sql(node)
        if literal is not None:
            return frozenset({literal})
        if isinstance(node, ast.Name):
            for bindings in reversed(self.iterated_key_bindings):
                if node.id in bindings:
                    return bindings[node.id]
        return None

    def _record_binding(self, target: ast.expr, model: str | None) -> None:
        if not isinstance(target, ast.Name):
            return
        self.entity_bindings[-1][target.id] = model

    def _record_query_result_binding(self, target: ast.expr, query: _QueryRows | None) -> None:
        if not isinstance(target, ast.Name):
            return
        bindings = self.query_result_bindings[-1]
        bindings[target.id] = query

    def _record_collection_binding(self, target: ast.expr, collection: _QueryRows | None) -> None:
        if not isinstance(target, ast.Name):
            return
        bindings = self.collection_bindings[-1]
        bindings[target.id] = collection

    def _record_partition_binding(self, target: ast.expr, partition: _QueryRows | None) -> None:
        if isinstance(target, ast.Name):
            self.partition_bindings[-1][target.id] = partition

    def _record_row_binding(self, target: ast.expr, row: _QueryRows | None) -> None:
        if isinstance(target, ast.Name):
            self.row_bindings[-1][target.id] = row

    def _record_model_instance_binding(
        self, target: ast.expr, instance: tuple[str, frozenset[str] | None] | None
    ) -> None:
        if not isinstance(target, ast.Name):
            return
        bindings = self.model_instance_bindings[-1]
        bindings[target.id] = instance

    def _record_event_class_binding(self, target: ast.expr, event: str | None) -> None:
        if isinstance(target, ast.Name):
            self.event_class_bindings[-1][target.id] = event

    def _record_sql_bindings(self, target: ast.expr, value: ast.expr | None) -> None:
        if not isinstance(target, ast.Name):
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                self.mapping_bindings[-1][target.value.id] = None
            return
        self.sql_update_bindings[-1][target.id] = (
            self._sql_update_info(value) if value is not None else None
        )
        self.sql_query_bindings[-1][target.id] = (
            self._sql_query_model(value) if value is not None else None
        )
        self.literal_sql_bindings[-1][target.id] = (
            self._literal_sql(value) if value is not None else None
        )
        self.sql_text_bindings[-1][target.id] = (
            self._sql_text_literal(value) if value is not None else None
        )
        self.sql_text_expression_bindings[-1][target.id] = (
            self._is_sql_text_expression(value) if value is not None else False
        )
        self.table_bindings[-1][target.id] = self._model_name(value) if value is not None else None
        self.select_statement_bindings[-1][target.id] = (
            self._selected_models(value) if value is not None else None
        )
        self.iterated_key_bindings[-1][target.id] = (
            self._setattr_keys(value) if value is not None else None
        )
        if isinstance(value, (ast.Dict, ast.DictComp)) or (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "dict"
        ):
            self.mapping_bindings[-1][target.id] = value
        elif isinstance(value, ast.Name):
            self.mapping_bindings[-1][target.id] = self._bound_mapping(value.id)
        else:
            self.mapping_bindings[-1][target.id] = None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name in {
                "orchestrator.workflow",
                "orchestrator.workflow.events",
                "orchestrator.db",
                "orchestrator.db.models",
                "sqlalchemy",
                "sqlalchemy.sql",
                "sqlalchemy.orm",
                "sqlalchemy.dialects.sqlite",
                "sqlalchemy.dialects.postgresql",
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
            if node.module == "sqlalchemy" and alias.name == "orm":
                self.module_aliases[alias.asname or alias.name] = "sqlalchemy.orm"
            if node.module in {"sqlalchemy", "sqlalchemy.sql"}:
                if alias.name == "update":
                    self.sql_update_aliases.add(alias.asname or alias.name)
                if alias.name == "insert":
                    self.sql_insert_aliases.add(alias.asname or alias.name)
                if alias.name == "select":
                    self.sql_select_aliases.add(alias.asname or alias.name)
                if alias.name == "text":
                    self.sql_text_aliases.add(alias.asname or alias.name)
            if node.module in {"sqlalchemy.dialects.sqlite", "sqlalchemy.dialects.postgresql"}:
                if alias.name == "insert":
                    self.sql_insert_aliases.add(alias.asname or alias.name)
            if node.module == "sqlalchemy.orm" and alias.name == "aliased":
                self.sql_aliased_aliases.add(alias.asname or alias.name)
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
        self.collection_bindings.append({})
        self.partition_bindings.append({})
        self.row_bindings.append({})
        self.model_instance_bindings.append({})
        self.event_class_bindings.append({})
        self.sql_update_bindings.append({})
        self.sql_query_bindings.append({})
        self.mapping_bindings.append({})
        self.literal_sql_bindings.append({})
        self.sql_text_bindings.append({})
        self.sql_text_expression_bindings.append({})
        self.table_bindings.append({})
        self.select_statement_bindings.append({})
        self.iterated_key_bindings.append({})
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            self._record_event_class_binding(ast.Name(id=argument.arg, ctx=ast.Store()), None)
            self.entity_bindings[-1][argument.arg] = None
            self.query_result_bindings[-1][argument.arg] = None
            self.sql_update_bindings[-1][argument.arg] = None
            self.sql_query_bindings[-1][argument.arg] = None
            self.mapping_bindings[-1][argument.arg] = None
            self.literal_sql_bindings[-1][argument.arg] = None
            self.sql_text_bindings[-1][argument.arg] = None
            self.sql_text_expression_bindings[-1][argument.arg] = False
            self.table_bindings[-1][argument.arg] = None
            self.select_statement_bindings[-1][argument.arg] = None
            self.iterated_key_bindings[-1][argument.arg] = None
            self.collection_bindings[-1][argument.arg] = None
            self.partition_bindings[-1][argument.arg] = None
            self.row_bindings[-1][argument.arg] = None
            self.model_instance_bindings[-1][argument.arg] = None
            if argument.annotation is not None:
                model = self._annotation_model(argument.annotation)
                self._record_binding(ast.Name(id=argument.arg, ctx=ast.Store()), model)
        self.generic_visit(node)
        self.entity_bindings.pop()
        self.query_result_bindings.pop()
        self.collection_bindings.pop()
        self.partition_bindings.pop()
        self.row_bindings.pop()
        self.model_instance_bindings.pop()
        self.event_class_bindings.pop()
        self.sql_update_bindings.pop()
        self.sql_query_bindings.pop()
        self.mapping_bindings.pop()
        self.literal_sql_bindings.pop()
        self.sql_text_bindings.pop()
        self.sql_text_expression_bindings.pop()
        self.table_bindings.pop()
        self.select_statement_bindings.pop()
        self.iterated_key_bindings.pop()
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
        sql_model = (
            self._lifecycle_sql_update(node)
            or self._bulk_lifecycle_write(node)
            or self._merge_lifecycle_write(node)
            or self._lifecycle_sql_insert(node)
        )
        if (
            self.relative not in INITIAL_STATE_FILES
            and sql_model is not None
            and not self._same_lifecycle_reservation(node, sql_model)
        ):
            self._violate(node, "unauthorized-lifecycle-write", "SQL status update")
        if self.relative not in INITIAL_STATE_FILES and (
            raw_sql_write := self._literal_raw_sql_write(node)
        ):
            self._violate(node, "unauthorized-lifecycle-write", raw_sql_write)
        if (
            self.relative not in INITIAL_STATE_FILES
            and isinstance(node.func, ast.Name)
            and node.func.id == "setattr"
            and len(node.args) >= 3
        ):
            model = self._model_from_value(node.args[0])
            keys = self._setattr_keys(node.args[1])
            candidates = keys if keys is not None else LIFECYCLE_FIELDS
            allowed_fields = DIRECT_WRITE_OWNERS.get(self.relative, {}).get(
                owner_function, frozenset()
            )
            if owner_function == "handle_skip_manual_gate" and not self.manual_skip_copy_proven:
                allowed_fields = frozenset()
            known_entities = self._known_entity_names()
            for field in candidates:
                target = ast.Attribute(value=node.args[0], attr=field, ctx=ast.Store())
                protected = (
                    field in SQL_LIFECYCLE_FIELDS[model]
                    if model in SQL_LIFECYCLE_FIELDS
                    else _is_lifecycle_target(target, known_entities)
                )
                if protected and field not in allowed_fields:
                    self._violate(node, "unauthorized-lifecycle-write", f"setattr {field}")
                    break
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
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "update"
            and isinstance(node.func.value, ast.Name)
            and self._bound_mapping(node.func.value.id) is not None
        ):
            self.mapping_bindings[-1][node.func.value.id] = None

    def _check_target(self, target: ast.expr) -> None:
        if self.relative in INITIAL_STATE_FILES:
            return
        owner_function = self.function_names[-1] if self.function_names else ""
        allowed_fields = DIRECT_WRITE_OWNERS.get(self.relative, {}).get(owner_function, frozenset())
        if owner_function == "handle_skip_manual_gate" and not self.manual_skip_copy_proven:
            allowed_fields = frozenset()
        for node in _targets(target):
            model = self._model_from_value(node.value) if isinstance(node, ast.Attribute) else None
            if (
                (
                    node.attr in SQL_LIFECYCLE_FIELDS[model]
                    if model in SQL_LIFECYCLE_FIELDS and isinstance(node, ast.Attribute)
                    else _is_lifecycle_target(
                        node,
                        self._known_entity_names(),
                    )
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
        row = self._materialized_row(node.value)
        for target in node.targets:
            self._record_binding(target, model)
            if row is not None and row.shape == "row":
                self._bind_row_elements(target, row)
            self._record_query_result_binding(target, query)
            self._record_collection_binding(target, self._collection_rows(node.value))
            self._record_partition_binding(target, self._partition_rows(node.value))
            self._record_row_binding(target, row)
            self._record_model_instance_binding(target, self._constructed_model_fields(node.value))
            self._record_event_class_binding(target, event)
            self._record_sql_bindings(target, node.value)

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
        self._record_collection_binding(
            node.target, self._collection_rows(node.value) if node.value is not None else None
        )
        self._record_partition_binding(
            node.target, self._partition_rows(node.value) if node.value is not None else None
        )
        self._record_row_binding(
            node.target, self._materialized_row(node.value) if node.value is not None else None
        )
        self._record_model_instance_binding(
            node.target,
            self._constructed_model_fields(node.value) if node.value is not None else None,
        )
        self._record_event_class_binding(
            node.target, self._event_name(node.value) if node.value is not None else None
        )
        self._record_sql_bindings(node.target, node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._check_target(node.target)
        self.generic_visit(node)
        if isinstance(node.target, ast.Name):
            name = node.target.id
            previous = self._literal_sql(node.target)
            suffix = self._literal_sql(node.value)
            self.literal_sql_bindings[-1][name] = (
                previous + suffix
                if isinstance(node.op, ast.Add) and previous is not None and suffix is not None
                else None
            )
            self.sql_text_bindings[-1][name] = None
            self.sql_text_expression_bindings[-1][name] = False
            self.sql_update_bindings[-1][name] = None
            self.sql_query_bindings[-1][name] = None
            self.mapping_bindings[-1][name] = None
            self.table_bindings[-1][name] = None
            self.select_statement_bindings[-1][name] = None
            self.iterated_key_bindings[-1][name] = None
            self.collection_bindings[-1][name] = None
            self.partition_bindings[-1][name] = None
            self.row_bindings[-1][name] = None
            self.query_result_bindings[-1][name] = None
            self.model_instance_bindings[-1][name] = None

    def _iterable_rows(self, value: ast.expr) -> _QueryRows | None:
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "zip"
            and value.args
            and not value.keywords
        ):
            models = tuple(
                query.first_model
                if (query := self._iterable_rows(item)) is not None and query.shape == "model"
                else None
                for item in value.args
            )
            return _QueryRows(models, "row") if any(models) else None
        query = self._query_result_from_value(value) or self._collection_rows(value)
        if query is not None:
            return query
        model = self._sql_query_model(value)
        return _QueryRows((model,), "model") if model is not None else None

    def _bind_row_elements(self, target: ast.expr, row: _QueryRows) -> None:
        if not isinstance(target, (ast.Tuple, ast.List)) or len(target.elts) != len(row.models):
            return
        for item, model in zip(target.elts, row.models, strict=True):
            if model is not None:
                self._record_binding(item, model)

    def _bind_iteration_target(self, target: ast.expr, query: _QueryRows) -> None:
        if query.shape == "model":
            if (model := query.first_model) is not None:
                self._record_binding(target, model)
        elif query.shape == "row":
            self._record_row_binding(target, query)
            self._bind_row_elements(target, query)
        elif query.shape == "mapping":
            self._record_row_binding(target, query)

    def _bind_iterable_target(self, target: ast.expr, iterable: ast.expr) -> None:
        if (query := self._iterable_rows(iterable)) is not None:
            self._bind_iteration_target(target, query)
        if (partition := self._partition_rows(iterable)) is not None:
            self._record_collection_binding(target, partition)

    def _visit_comprehension(
        self, generators: list[ast.comprehension], elements: tuple[ast.expr, ...]
    ) -> None:
        self.entity_bindings.append({})
        self.row_bindings.append({})
        self.collection_bindings.append({})
        self.partition_bindings.append({})
        self.query_result_bindings.append({})
        self.model_instance_bindings.append({})
        self.sql_query_bindings.append({})
        self.mapping_bindings.append({})
        self.table_bindings.append({})
        self.select_statement_bindings.append({})
        self.iterated_key_bindings.append({})
        try:
            for generator in generators:
                self.visit(generator.iter)
                for item in ast.walk(generator.target):
                    if not isinstance(item, ast.Name):
                        continue
                    name = item.id
                    self.entity_bindings[-1][name] = None
                    self.row_bindings[-1][name] = None
                    self.collection_bindings[-1][name] = None
                    self.partition_bindings[-1][name] = None
                    self.query_result_bindings[-1][name] = None
                    self.model_instance_bindings[-1][name] = None
                    self.sql_query_bindings[-1][name] = None
                    self.mapping_bindings[-1][name] = None
                    self.table_bindings[-1][name] = None
                    self.select_statement_bindings[-1][name] = None
                    self.iterated_key_bindings[-1][name] = None
                self._bind_iterable_target(generator.target, generator.iter)
                keys = self._mapping_iteration_keys(generator.iter)
                if (
                    keys is not None
                    and isinstance(generator.target, (ast.Tuple, ast.List))
                    and len(generator.target.elts) == 2
                    and isinstance(generator.target.elts[0], ast.Name)
                ):
                    self.iterated_key_bindings[-1][generator.target.elts[0].id] = keys
                for condition in generator.ifs:
                    self.visit(condition)
            for element in elements:
                self.visit(element)
        finally:
            self.iterated_key_bindings.pop()
            self.select_statement_bindings.pop()
            self.table_bindings.pop()
            self.mapping_bindings.pop()
            self.sql_query_bindings.pop()
            self.model_instance_bindings.pop()
            self.query_result_bindings.pop()
            self.partition_bindings.pop()
            self.collection_bindings.pop()
            self.row_bindings.pop()
            self.entity_bindings.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, (node.elt,))

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, (node.elt,))

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, (node.elt,))

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, (node.key, node.value))

    def _visit_iteration(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        target = node.target
        iterable = node.iter
        if (
            isinstance(node.iter, ast.Call)
            and isinstance(node.iter.func, ast.Name)
            and node.iter.func.id == "enumerate"
            and len(node.iter.args) in {1, 2}
            and isinstance(target, (ast.Tuple, ast.List))
            and len(target.elts) == 2
        ):
            target = target.elts[1]
            iterable = node.iter.args[0]
        self._bind_iterable_target(target, iterable)
        keys = self._mapping_iteration_keys(node.iter)
        if (
            keys is not None
            and isinstance(node.target, (ast.Tuple, ast.List))
            and len(node.target.elts) == 2
            and isinstance(node.target.elts[0], ast.Name)
        ):
            self.iterated_key_bindings[-1][node.target.elts[0].id] = keys
        for statement in node.body:
            self.visit(statement)
        for statement in node.orelse:
            self.visit(statement)

    def visit_For(self, node: ast.For) -> None:
        self._visit_iteration(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_iteration(node)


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
        for function in (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        ):
            if (
                relative == "src/orchestrator/api/routers/runs.py"
                and function.name != "_run_to_response"
                and any(
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "GateType"
                    and node.attr == "HUMAN_APPROVAL"
                    for node in ast.walk(function)
                )
            ):
                violations.append(
                    Violation(
                        relative,
                        function.lineno,
                        "caller-owned-gate-eligibility",
                        function.name,
                    )
                )
            if (
                relative == "src/orchestrator/runners/runtime/monitor.py"
                and function.name == "on_agent_died"
                and any(
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "RunStatus"
                    and node.attr in {"ACTIVE", "PAUSED", "STOPPING"}
                    for node in ast.walk(function)
                )
            ):
                violations.append(
                    Violation(
                        relative,
                        function.lineno,
                        "caller-owned-run-legality",
                        function.name,
                    )
                )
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
