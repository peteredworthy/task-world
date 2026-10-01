"""Bounded recovery index: syntax evidence, never a complete dynamic call graph.

Run from repository root using uv run python. Reads source and raw Git metadata;
does not run Git, connect to the application database, or import application code.
"""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import gzip
import json
from pathlib import Path
import re
import zlib

ROOT = Path.cwd()
OUT = Path(__file__).resolve().parent
index_path = OUT / "structural-index.json"
INDEX = json.loads(index_path.read_text() if index_path.exists() else gzip.decompress(index_path.with_suffix('.json.gz').read_bytes()))


def save(name, value):
    (OUT / name).write_text(json.dumps(value, separators=(",", ":")))


def expression(node):
    return ast.unparse(node) if node is not None else None


class Facts(ast.NodeVisitor):
    def __init__(self, module):
        self.module = module
        self.scope = []
        self.fields = []
        self.parameters = []
        self.injected = []
        self.registrations = []
        self.flags = []

    def visit_ClassDef(self, node):
        self.scope.append(node.name)
        for child in node.body:
            if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                name = child.target.id
                self.fields.append({"owner": ".".join(self.scope), "name": name,
                    "type": expression(child.annotation), "default": expression(child.value),
                    "line": child.lineno, "identity_candidate": bool(re.search(r"(^id$|_id$|_ids$|_sha$|_name$|^name$|^key$)", name))})
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node):
        self.scope.append(node.name)
        for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
            if arg.annotation is None:
                continue
            annotation = expression(arg.annotation)
            uses = sorted({n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name) and n.value.id == arg.arg})
            passed = []
            for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
                if any(isinstance(a, ast.Name) and a.id == arg.arg for a in call.args + [k.value for k in call.keywords]):
                    passed.append({"callee": expression(call.func), "line": call.lineno})
            self.parameters.append({"function": ".".join(self.scope), "parameter": arg.arg,
                "type": annotation, "line": arg.lineno, "direct_attributes": uses,
                "forwarded_to": passed, "warning": "Nested lexical bodies included; no alias or interprocedural field propagation."})
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        name = expression(node.func)
        tail = name.rsplit(".", 1)[-1]
        if tail in {"Depends", "Security"}:
            self.injected.append({"scope": ".".join(self.scope), "expression": expression(node), "line": node.lineno})
        if tail in {"include_router", "add_command", "mount", "add_listener", "add_exception_handler", "create_task", "register", "register_agent", "register_agent_factory"}:
            self.registrations.append({"scope": ".".join(self.scope), "expression": expression(node), "line": node.lineno})
        self.generic_visit(node)

    def visit_If(self, node):
        text = expression(node.test)
        if any(s in text for s in ("config", "enabled", "execution_mode", "maintenance", "spawn_agents", "feature", "getenv", "environ")):
            self.flags.append({"scope": ".".join(self.scope), "test": text, "line": node.lineno})
        self.generic_visit(node)


extra = {}
defs = {m: {d["q"]: d for d in r["defs"]} for m, r in INDEX.items()}
bindings = {}
for module, rec in INDEX.items():
    mapping = defaultdict(set)
    for imp in rec["imports"]:
        local = imp["as"] or imp["name"] or imp["mod"].split(".")[0]
        target = imp["mod"] + "." + imp["name"] if imp["name"] else (imp["mod"] if imp["as"] else imp["mod"].split(".")[0])
        mapping[local].add(target)
    bindings[module] = mapping
    facts = Facts(module)
    facts.visit(ast.parse((ROOT / rec["path"]).read_text()))
    extra[module] = {"path": rec["path"], "fields": facts.fields, "parameters": facts.parameters,
        "dependency_injection": facts.injected, "registrations": facts.registrations, "config_branches": facts.flags}


def resolve(full, visited=None):
    visited = set() if visited is None else visited
    if full in visited:
        return set()
    if len(visited) > 15:
        return set()
    visited = visited | {full}
    parts = full.split(".")
    for pos in range(len(parts)-1, 0, -1):
        module, symbol = ".".join(parts[:pos]), ".".join(parts[pos:])
        if symbol in defs.get(module, {}):
            return {full}
        head, *tail = symbol.split(".")
        if head in bindings.get(module, {}):
            result = set()
            for target in bindings[module][head]:
                result |= resolve(target + ("." + ".".join(tail) if tail else ""), visited)
            return result
    return set()


edges, unresolved, test_links = [], Counter(), []
for module, rec in INDEX.items():
    for caller, callee, line in rec["calls"]:
        candidates = set()
        if callee.startswith("self.") and "." in caller:
            candidates |= resolve(module + "." + caller.rsplit(".",1)[0] + "." + callee[5:])
        candidates |= resolve(module + "." + callee)
        if len(candidates) == 1:
            target = next(iter(candidates))
            edge = {"from": module + "." + caller, "to": target, "path": rec["path"], "line": line,
                "kind": "constructor" if any(target == m + "." + q and d["kind"] == "class" for m in [target.rsplit('.',1)[0]] for q,d in defs.get(m,{}).items()) else "lexically_resolved_call"}
            edges.append(edge)
            if rec["path"].startswith("tests/") and target.startswith("orchestrator."):
                test_links.append(edge)
        else:
            unresolved[module] += 1
save("extended-facts.json", extra)
save("symbol-edges.json", {"method": "Potential lexical targets only; local imports pooled by module. Instance dispatch, callbacks, aliases and reflection are unresolved. No edge proves execution.", "edges": edges, "unresolved_calls_by_module": unresolved})
save("test-symbol-links.json", test_links)

# Reuse earlier history as attributed evidence. Refresh only raw local metadata.
head = (ROOT / ".git/HEAD").read_text().strip()
head_sha = (ROOT / ".git" / head.removeprefix("ref: ")).read_text().strip()
commits = []
pending = [head_sha]
seen = set()
while pending and len(seen) < 12:
    sha = pending.pop(0)
    if sha in seen:
        continue
    seen.add(sha)
    path = ROOT / ".git/objects" / sha[:2] / sha[2:]
    if not path.exists():
        commits.append({"sha": sha, "detail": "Not a loose object; use attributed earlier cached history."})
        continue
    raw = zlib.decompress(path.read_bytes()).split(b"\0", 1)[1].decode()
    headers, message = raw.split("\n\n", 1)
    parents = re.findall(r"^parent (\w+)$", headers, re.M)
    stamp = re.search(r"^committer .* (\d+) ([+-]\d{4})$", headers, re.M)
    commits.append({"sha": sha, "parents": parents, "subject": message.splitlines()[0],
        "committed_at_utc": datetime.fromtimestamp(int(stamp[1]), timezone.utc).isoformat() if stamp else None})
    pending.extend(parents)
save("lineage.json", {"head": head_sha, "method": "Raw loose commit objects read directly; no Git command. Earlier file-level history is inherited evidence, not refreshed.", "commits": commits,
    "prior_history": "../../architecture-recovery-2026-09-29/analysis/history-index.json"})
make = (ROOT / "Makefile").read_text()
referenced = sorted(set(re.findall(r"tests/[\w/.-]+\.py", make)))
missing = [p for p in referenced if not (ROOT/p).exists()]
save("tooling-references.json", {"make_test_file_references": len(referenced), "missing_files": missing})
print(json.dumps({"symbol_edges": len(edges), "test_symbol_links": len(test_links), "parameters": sum(len(r['parameters']) for r in extra.values()), "missing_make_paths": missing, "head":head_sha}))
