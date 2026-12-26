"""Reject use of Python mocking frameworks in files supplied by pre-commit."""

import ast
import sys
from collections.abc import Iterator
from pathlib import Path

MOCK_MODULES = ("unittest.mock", "mock", "pytest_mock", "asynctest", "flexmock", "mockito")
FIXTURES = frozenset(
    {"monkeypatch", "mocker", "class_mocker", "module_mocker", "package_mocker", "session_mocker"}
)


def banned_module(name: str) -> bool:
    return any(name == module or name.startswith(module + ".") for module in MOCK_MODULES)


def violations(source: str) -> Iterator[tuple[int, str]]:
    """Find imports, qualified access and pytest's implicit fixture injection."""
    tree = ast.parse(source)
    modules = {"unittest": "unittest", "pytest": "pytest"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("unittest", "pytest"):
                    modules[alias.asname or alias.name] = alias.name

    findings: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            if isinstance(node, ast.ImportFrom) and node.level:
                continue
            prefix = node.module + "." if isinstance(node, ast.ImportFrom) and node.module else ""
            for alias in node.names:
                name = prefix + alias.name
                if banned_module(name) or name in {
                    "pytest.MonkeyPatch",
                    "_pytest.monkeypatch.MonkeyPatch",
                }:
                    findings.add((alias.lineno, name))
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            name = f"{modules.get(node.value.id)}.{node.attr}"
            if name in {"unittest.mock", "pytest.MonkeyPatch"}:
                findings.add((node.lineno, name))
        elif isinstance(node, ast.arg) and node.arg in FIXTURES:
            findings.add((node.lineno, node.arg))
        elif isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Name):
                call = function.id
            elif isinstance(function, ast.Attribute):
                call = function.attr
            else:
                continue
            for arg in node.args:
                if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                    continue
                if call in {"getfixturevalue", "usefixtures"} and arg.value in FIXTURES:
                    findings.add((arg.lineno, arg.value))
                if call in {"__import__", "import_module"} and banned_module(arg.value):
                    findings.add((arg.lineno, arg.value))

    yield from sorted(findings)


def main(paths: list[str]) -> int:
    failed = False
    for path in paths:
        try:
            for line, name in violations(Path(path).read_text(encoding="utf-8-sig")):
                print(
                    f"{path}:{line}: {name} is a mocking tool. Inject a real dependency "
                    "or an explicit test implementation.",
                    file=sys.stderr,
                )
                failed = True
        except (OSError, UnicodeError, SyntaxError) as error:
            print(f"{path}: cannot check Python source: {error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
