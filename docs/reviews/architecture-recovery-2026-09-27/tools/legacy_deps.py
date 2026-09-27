"""Who still depends on the legacy modules? Resolves imports through barrels.

Usage (from repo root):
    uv run python docs/reviews/architecture-recovery-2026-09-27/tools/legacy_deps.py [--tests] [--names]

Reads LEGACY_PREFIXES below (edit as waves proceed). For every legacy module,
prints non-legacy importers after resolving `from orchestrator.<pkg> import X`
to the module that actually defines X (following __init__ re-exports).
Also prints a leaf order: legacy modules that no *other legacy* module needs.
"""

from __future__ import annotations

import ast
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path.cwd()
LEGACY_PREFIXES = (
    "orchestrator.workflow.engine",
    "orchestrator.workflow.legacy_policy",
    "orchestrator.workflow.commands",
    "orchestrator.workflow.delegation",
    "orchestrator.workflow.agent",
    "orchestrator.workflow.artifacts",
    "orchestrator.workflow.completion",
    "orchestrator.workflow.signals.runtime",
    "orchestrator.workflow.signals.handlers",
    "orchestrator.runners.executor",
    "orchestrator.runners.execution",
    "orchestrator.api.mcp.server",
    "orchestrator.api.mcp.tools",
    "orchestrator.api.mcp.clarification_tools",
    "orchestrator.db.projections.run_lifecycle",
    "orchestrator.db.projections.task_state",
    "orchestrator.state.session",
    "orchestrator.executor",
    "orchestrator.app",
)


def modname(p: Path) -> str:
    parts = list(p.relative_to(ROOT).with_suffix("").parts)
    if parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


files: dict[str, Path] = {}
for d in ("src/orchestrator", "tests", "scripts"):
    for p in (ROOT / d).rglob("*.py"):
        if "__pycache__" not in p.parts:
            files[modname(p)] = p
trees = {m: ast.parse(p.read_text(encoding="utf-8")) for m, p in files.items()}


def abs_from(m: str, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    pkg = m.split(".")
    if files[m].name != "__init__.py":
        pkg = pkg[:-1]
    pkg = pkg[: len(pkg) - (node.level - 1)]
    return ".".join(pkg + ([node.module] if node.module else []))


# name origin table: (module, name) -> defining module (follows re-exports)
reexport: dict[tuple[str, str], str] = {}
for m, t in trees.items():
    for n in t.body:
        if isinstance(n, ast.ImportFrom):
            src = abs_from(m, n)
            for a in n.names:
                reexport[(m, a.asname or a.name)] = f"{src}.{a.name}" if f"{src}.{a.name}" in files else src


def origin(mod: str, name: str | None, depth: int = 0) -> str:
    if name is None:
        return mod
    if f"{mod}.{name}" in files:
        return f"{mod}.{name}"
    nxt = reexport.get((mod, name))
    if nxt is None or depth > 10:
        return mod
    if nxt in files and nxt != mod and (nxt, name) in reexport:
        return origin(nxt, name, depth + 1)
    return nxt


def is_legacy(m: str) -> bool:
    return any(m == p or m.startswith(p + ".") for p in LEGACY_PREFIXES)


users: dict[str, set[str]] = defaultdict(set)
names_used: dict[tuple[str, str], set[str]] = defaultdict(set)
for m, t in trees.items():
    for n in ast.walk(t):
        if isinstance(n, ast.ImportFrom):
            src = abs_from(m, n)
            for a in n.names:
                o = origin(src, a.name)
                if o != m:
                    users[o].add(m)
                    names_used[(o, m)].add(a.name)
        elif isinstance(n, ast.Import):
            for a in n.names:
                users[a.name].add(m)

show_tests = "--tests" in sys.argv
show_names = "--names" in sys.argv
legacy = sorted(m for m in files if is_legacy(m) and m.startswith("orchestrator"))
blocking = 0
for m in legacy:
    ext = sorted(u for u in users[m] if not is_legacy(u) and files.get(u, Path()).name != "__init__.py")
    src_ext = [u for u in ext if u.startswith("orchestrator") or u.startswith("scripts")]
    test_ext = [u for u in ext if u.startswith("tests")]
    blocking += len(src_ext)
    if src_ext or (show_tests and test_ext):
        print(f"{m}")
        for u in src_ext:
            extra = f"  names={sorted(names_used[(m, u)])}" if show_names else ""
            print(f"    src  {u}{extra}")
        if show_tests:
            print(f"    tests: {len(test_ext)} files")

print(f"\nnon-legacy production importers of legacy modules: {blocking}")
legacy_needs = {m: {u for u in users[m] if is_legacy(u) and u != m} for m in legacy}
leaves = [m for m in legacy if not legacy_needs[m] and not any(
    not is_legacy(u) and u.startswith("orchestrator") and files.get(u, Path()).name != "__init__.py" for u in users[m])]
print("leaf legacy modules (no importer outside barrels):")
for m in leaves:
    print("   ", m)
