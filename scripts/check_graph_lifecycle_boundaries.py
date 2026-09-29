#!/usr/bin/env python3
"""Reject graph execution dependencies on the legacy run lifecycle.

This is deliberately a small source boundary, not a data-flow proof. Graph-only
modules cannot call legacy lifecycle mutations or inspect workflow-row status.
The shared signal consumer also dispatches graph lifecycle obligations.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path


GRAPH_WORKFLOW_PREFIX = "src/orchestrator/workflow/graph"
GRAPH_RUNTIME_PREFIX = "src/orchestrator/graph_runtime/"
# The compatibility view reads historical workflow-row status only to refuse
# missing graph history; it never uses that row to authorize graph execution.
HISTORICAL_VIEW_FILE = "src/orchestrator/graph_runtime/lifecycle_view.py"
# Disposable qualification fixtures deliberately create legacy and graph runs
# together. They are not production graph admission or lifecycle policy.
NON_PRODUCTION_GRAPH_FIXTURES = frozenset(
    {"src/orchestrator/graph_runtime/joined_reliable_plan_driver.py"}
)
CONSUMER_FILE = "src/orchestrator/workflow/signals/consumer.py"
LEGACY_SERVICE_FILE = "src/orchestrator/workflow/service.py"
STARTUP_FILE = "src/orchestrator/api/app.py"
SHARED_API_PREFIX = "src/orchestrator/api/"
SHARED_CLI_PREFIX = "src/orchestrator/cli/"
LEGACY_LIFECYCLE_METHODS = frozenset(
    {
        "apply_start_run",
        "apply_resume_run",
        "apply_pause_run",
        "apply_cancel_run",
        "apply_complete_run",
        "apply_fail_run",
    }
)
REOPEN_MARKER = "GRAPH_OPERATOR_REOPEN_PAUSE_REASON"


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    code: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.code}"


def _is_graph_only(relative: str) -> bool:
    return (relative.startswith(GRAPH_WORKFLOW_PREFIX) and relative.endswith(".py")) or (
        relative.startswith(GRAPH_RUNTIME_PREFIX) and relative not in NON_PRODUCTION_GRAPH_FIXTURES
    )


def _is_shared_surface(relative: str) -> bool:
    return relative in {CONSUMER_FILE, LEGACY_SERVICE_FILE} or relative.startswith(
        (SHARED_API_PREFIX, SHARED_CLI_PREFIX)
    )


def _is_graph_mode_test(node: ast.expr) -> bool:
    return "execution_mode" in ast.unparse(node) and "graph" in ast.unparse(node)


def _graph_branch(node: ast.If) -> tuple[list[ast.stmt], list[ast.stmt]] | None:
    """Return graph and legacy bodies for recognized mode selection."""
    test = node.test
    if (
        isinstance(test, ast.Call)
        and isinstance(test.func, ast.Name)
        and test.func.id == "_is_graph_run"
    ):
        return node.body, node.orelse
    if (
        isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and isinstance(test.operand, ast.Call)
        and isinstance(test.operand.func, ast.Name)
        and test.operand.func.id == "_is_graph_run"
    ):
        return node.orelse, node.body
    if not _is_graph_mode_test(node.test) or not isinstance(node.test, ast.Compare):
        return None
    if len(node.test.ops) != 1 or len(node.test.comparators) != 1:
        return None
    comparator = node.test.comparators[0]
    if not isinstance(comparator, ast.Constant) or comparator.value != "graph":
        return None
    if isinstance(node.test.ops[0], ast.Eq):
        return node.body, node.orelse
    if isinstance(node.test.ops[0], ast.NotEq):
        return node.orelse, node.body
    return None


def _graph_branch_violations(relative: str, tree: ast.AST) -> list[Violation]:
    violations: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        branches = _graph_branch(node)
        if branches is None:
            continue
        graph_body, _ = branches
        for statement in graph_body:
            for descendant in ast.walk(statement):
                if isinstance(descendant, ast.Attribute):
                    if descendant.attr in LEGACY_LIFECYCLE_METHODS:
                        violations.append(
                            Violation(relative, descendant.lineno, "graph-legacy-mutation")
                        )
                    elif (
                        descendant.attr in {"status", "pause_reason"}
                        and isinstance(descendant.value, ast.Name)
                        and descendant.value.id
                        in {"run", "current_run", "workflow_run", "RunModel"}
                    ):
                        code = (
                            "graph-workflow-status"
                            if descendant.attr == "status"
                            else "graph-workflow-pause-reason"
                        )
                        violations.append(Violation(relative, descendant.lineno, code))
                elif isinstance(descendant, ast.Name) and descendant.id in {
                    "RunStatusChanged",
                    "UpdateRunStatusCommand",
                }:
                    violations.append(
                        Violation(relative, descendant.lineno, "graph-legacy-transition")
                    )
    return violations


def _check_graph_only(relative: str, tree: ast.AST) -> list[Violation]:
    violations: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in LEGACY_LIFECYCLE_METHODS:
            violations.append(Violation(relative, node.lineno, "graph-legacy-mutation"))
        elif (
            isinstance(node, (ast.Name, ast.alias))
            and (node.id if isinstance(node, ast.Name) else node.name) == "RunStatus"
        ):
            violations.append(Violation(relative, node.lineno, "graph-workflow-status"))
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "status"
            and isinstance(node.value, ast.Name)
            and node.value.id in {"run", "current_run", "workflow_run", "RunModel"}
            and not (relative == HISTORICAL_VIEW_FILE and node.value.id == "RunModel")
        ):
            violations.append(Violation(relative, node.lineno, "graph-workflow-status"))
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "pause_reason"
            and isinstance(node.value, ast.Name)
            and node.value.id in {"run", "current_run", "workflow_run"}
        ):
            violations.append(Violation(relative, node.lineno, "graph-workflow-pause-reason"))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in {"run", "current_run", "workflow_run"}
            and isinstance(node.args[1], ast.Constant)
        ):
            if node.args[1].value == "status":
                violations.append(Violation(relative, node.lineno, "graph-workflow-status"))
            elif node.args[1].value == "pause_reason":
                violations.append(Violation(relative, node.lineno, "graph-workflow-pause-reason"))
        elif (
            isinstance(node, (ast.Name, ast.alias))
            and (node.id if isinstance(node, ast.Name) else node.name) == REOPEN_MARKER
        ):
            violations.append(Violation(relative, node.lineno, "graph-reopen-marker"))
    return violations


def _check_consumer(relative: str, tree: ast.AST) -> list[Violation]:
    violations = _check_reopen_marker(relative, tree) + _graph_branch_violations(relative, tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef) or node.name != "_handle_resume":
            continue
        for branch in ast.walk(node):
            if not isinstance(branch, ast.If):
                continue
            graph_parts = _graph_branch(branch)
            if graph_parts is None:
                continue
            graph_body, _ = graph_parts
            if not any(
                isinstance(descendant, ast.Attribute) and descendant.attr == "arm_graph_run"
                for statement in graph_body
                for descendant in ast.walk(statement)
            ):
                continue
            selection_lines = [
                descendant.lineno
                for statement in graph_body
                for descendant in ast.walk(statement)
                if isinstance(descendant, ast.Attribute)
                and descendant.attr == "apply_graph_runner_selection"
            ]
            arm_lines = [
                descendant.lineno
                for statement in graph_body
                for descendant in ast.walk(statement)
                if isinstance(descendant, ast.Attribute) and descendant.attr == "arm_graph_run"
            ]
            if not selection_lines or min(selection_lines) > min(arm_lines):
                violations.append(
                    Violation(relative, branch.lineno, "graph-resume-runner-before-dispatch")
                )
    return violations


def _check_startup_retention(relative: str, tree: ast.AST) -> list[Violation]:
    violations = _check_reopen_marker(relative, tree) + _graph_branch_violations(relative, tree)
    for node in ast.walk(tree):
        if (
            not isinstance(node, ast.AsyncFunctionDef)
            or node.name != "cleanup_startup_worktrees_once"
        ):
            continue
        reads_lifecycle = any(
            isinstance(descendant, ast.Name) and descendant.id == "read_graph_lifecycle_view"
            for descendant in ast.walk(node)
        )
        reads_compatibility_status = any(
            isinstance(descendant, ast.Attribute)
            and isinstance(descendant.value, ast.Name)
            and descendant.value.id == "row"
            and descendant.attr in {"status", "pause_reason", "completed_at"}
            for descendant in ast.walk(node)
        )
        if not reads_lifecycle or reads_compatibility_status:
            violations.append(Violation(relative, node.lineno, "graph-retention-needs-lifecycle"))
    return violations


def _check_reopen_marker(relative: str, tree: ast.AST) -> list[Violation]:
    return [
        Violation(relative, node.lineno, "graph-reopen-marker")
        for node in ast.walk(tree)
        if isinstance(node, (ast.Name, ast.alias))
        and (node.id if isinstance(node, ast.Name) else node.name) == REOPEN_MARKER
    ]


def check_graph_lifecycle_boundaries(
    root: Path, *, paths: tuple[Path, ...] | None = None
) -> list[Violation]:
    if paths is None:
        paths = (
            *tuple(sorted(root.joinpath("src/orchestrator/workflow").glob("graph*.py"))),
            *tuple(sorted(root.joinpath(GRAPH_RUNTIME_PREFIX).glob("*.py"))),
            root / CONSUMER_FILE,
            root / LEGACY_SERVICE_FILE,
            *tuple(sorted(root.joinpath(SHARED_API_PREFIX).rglob("*.py"))),
            *tuple(sorted(root.joinpath(SHARED_CLI_PREFIX).rglob("*.py"))),
        )
    violations: list[Violation] = []
    for path in paths:
        if not path.exists():
            continue
        relative = path.relative_to(root).as_posix()
        if not _is_graph_only(relative) and not _is_shared_surface(relative):
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        if _is_graph_only(relative):
            violations.extend(_check_graph_only(relative, tree))
        elif relative == STARTUP_FILE:
            violations.extend(_check_startup_retention(relative, tree))
        else:
            violations.extend(_check_consumer(relative, tree))
    return sorted(set(violations), key=lambda item: (item.path, item.line, item.code))


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    violations = check_graph_lifecycle_boundaries(root)
    for violation in violations:
        print(violation, file=sys.stderr)
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
