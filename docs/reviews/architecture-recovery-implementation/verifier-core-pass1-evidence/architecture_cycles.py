import ast
import json
import sys
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "facts", Path("docs/reviews/architecture-recovery-2026-09-29/analysis/analyze_structure.py")
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
out = []
for root in sys.argv[1:]:
    files = {}
    for p in (Path(root) / "src/orchestrator").rglob("*.py"):
        parts = list(p.relative_to(Path(root) / "src").with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        files[".".join(parts)] = p
    eager = {n: set() for n in files}
    potential = {n: set() for n in files}
    for name, path in files.items():
        tree = ast.parse(path.read_text())
        facts = mod.ExtraFacts()
        facts.visit(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            context = facts.import_context[node.lineno]
            if context["type_only"]:
                continue
            if isinstance(node, ast.Import):
                targets = [a.name for a in node.names]
            else:
                parent = name if path.name == "__init__.py" else name.rsplit(".", 1)[0]
                prefix = (
                    ".".join(parent.split(".")[: len(parent.split(".")) - node.level + 1])
                    if node.level
                    else ""
                )
                base = (
                    ".".join(x for x in (prefix, node.module) if x)
                    if node.level
                    else node.module or ""
                )
                targets = [base] + [base + "." + a.name for a in node.names]
            for target in targets:
                if target in files and target != name:
                    potential[name].add(target)
                    if not context["local"]:
                        eager[name].add(target)
    out.append(
        {
            "root": root,
            "eager_edges": sum(map(len, eager.values())),
            "eager_cycles": [c for c in mod.components(eager) if len(c) > 1],
            "largest_potential_cycle": len(mod.components(potential)[0]),
        }
    )
print(json.dumps(out, indent=2))
