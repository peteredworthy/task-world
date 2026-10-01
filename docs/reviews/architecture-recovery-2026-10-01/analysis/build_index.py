"""Compact structural index of task-world Python code.

Output: index.json with per-module records:
  defs: [{q, kind, line, end, bases, decorators, params}]
  imports: [{mod, name, asname, line, local}]  (local = inside function)
  calls: [{in, callee, line}]   callee = dotted text of func expr
  attrs_w: attribute assignments {in, target, line}
  strs: selected string literal hits (status/enum-ish, patch targets)
  routes / cli / sql / patches / cfg
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
OUT = Path(sys.argv[2])
DIRS = ["src/orchestrator", "scripts", "tests"]


def dotted(n: ast.AST) -> str:
    if isinstance(n, ast.Name):
        return n.id
    if isinstance(n, ast.Attribute):
        return f"{dotted(n.value)}.{n.attr}"
    if isinstance(n, ast.Call):
        return dotted(n.func) + "()"
    if isinstance(n, ast.Subscript):
        return dotted(n.value) + "[]"
    return "?"


def modname(p: Path) -> str:
    rel = p.relative_to(ROOT)
    parts = list(rel.with_suffix("").parts)
    if parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


class V(ast.NodeVisitor):
    def __init__(self, mod: str, rec: dict):
        self.mod = mod
        self.rec = rec
        self.stack: list[str] = []
        self.fdepth = 0

    def q(self) -> str:
        return ".".join(self.stack) or "<module>"

    def _def(self, node, kind):
        decos = [dotted(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list]
        d = {"q": ".".join(self.stack + [node.name]), "kind": kind, "line": node.lineno,
             "end": getattr(node, "end_lineno", node.lineno), "decorators": decos}
        if isinstance(node, ast.ClassDef):
            d["bases"] = [dotted(b) for b in node.bases]
            d["fields"] = [t.target.id for t in node.body
                           if isinstance(t, ast.AnnAssign) and isinstance(t.target, ast.Name)]
        else:
            a = node.args
            d["params"] = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
            # decorator args for routes/cli
            for deco in node.decorator_list:
                if isinstance(deco, ast.Call):
                    fn = dotted(deco.func)
                    tail = fn.split(".")[-1]
                    if tail in {"get", "post", "put", "delete", "patch", "websocket", "api_route"} and deco.args:
                        if isinstance(deco.args[0], ast.Constant):
                            self.rec["routes"].append({"fn": d["q"], "method": tail, "path": deco.args[0].value,
                                                       "router": fn.rsplit(".", 1)[0], "line": node.lineno})
                    if tail in {"command", "group"}:
                        name = deco.args[0].value if deco.args and isinstance(deco.args[0], ast.Constant) else node.name
                        self.rec["cli"].append({"fn": d["q"], "name": name, "via": fn, "line": node.lineno})
                    if tail in {"on_event", "subscribe", "register", "handler", "listens_for"}:
                        self.rec["handlers"].append({"fn": d["q"], "via": fn, "line": node.lineno})
        self.rec["defs"].append(d)
        self.stack.append(node.name)
        isf = kind != "class"
        self.fdepth += isf
        self.generic_visit(node)
        self.fdepth -= isf
        self.stack.pop()

    def visit_ClassDef(self, n):
        self._def(n, "class")

    def visit_FunctionDef(self, n):
        self._def(n, "def")

    def visit_AsyncFunctionDef(self, n):
        self._def(n, "async")

    def visit_Import(self, n):
        for a in n.names:
            self.rec["imports"].append({"mod": a.name, "name": None, "as": a.asname, "line": n.lineno,
                                        "local": self.fdepth > 0})

    def visit_ImportFrom(self, n):
        base = n.module or ""
        if n.level:
            pkg = self.mod.split(".")
            if not self.rec["is_pkg"]:
                pkg = pkg[:-1]
            pkg = pkg[: len(pkg) - (n.level - 1)]
            base = ".".join(pkg + ([n.module] if n.module else []))
        for a in n.names:
            self.rec["imports"].append({"mod": base, "name": a.name, "as": a.asname, "line": n.lineno,
                                        "local": self.fdepth > 0})

    def visit_Call(self, n):
        callee = dotted(n.func)
        self.rec["calls"].append([self.q(), callee, n.lineno])
        tail = callee.split(".")[-1]
        # patches / mocks
        if tail in {"patch", "setattr", "object"} and ("patch" in callee or "monkeypatch" in callee or "mock" in callee):
            tgt = n.args[0] if n.args else None
            txt = tgt.value if isinstance(tgt, ast.Constant) else dotted(tgt) if tgt is not None else None
            attr = n.args[1].value if len(n.args) > 1 and isinstance(n.args[1], ast.Constant) else None
            self.rec["patches"].append([self.q(), callee, txt, attr, n.lineno])
        # sql
        if tail in {"text", "execute", "exec_driver_sql", "executescript"}:
            arg = n.args[0] if n.args else None
            s = None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                s = arg.value[:160]
            elif isinstance(arg, ast.Call):
                s = dotted(arg.func)
            self.rec["sql"].append([self.q(), callee, s, n.lineno])
        self.generic_visit(n)

    def visit_Assign(self, n):
        for t in n.targets:
            if isinstance(t, ast.Attribute):
                self.rec["attrw"].append([self.q(), dotted(t), n.lineno])
        self.generic_visit(n)

    def visit_Compare(self, n):
        # config / mode branching: x.execution_mode == "graph", status == RunStatus.X
        l = dotted(n.left)
        for c in n.comparators:
            r = dotted(c) if not isinstance(c, ast.Constant) else repr(c.value)
            self.rec["cmp"].append([self.q(), l, r, n.lineno])
        self.generic_visit(n)


def main():
    idx = {}
    for d in DIRS:
        for p in sorted((ROOT / d).rglob("*.py")):
            if "__pycache__" in p.parts or "node_modules" in p.parts:
                continue
            try:
                src = p.read_text(encoding="utf-8")
                tree = ast.parse(src)
            except Exception as e:  # noqa: BLE001
                print("PARSE FAIL", p, e, file=sys.stderr)
                continue
            mod = modname(p)
            rec = {"path": str(p.relative_to(ROOT)), "loc": src.count("\n") + 1,
                   "is_pkg": p.name == "__init__.py", "defs": [], "imports": [], "calls": [],
                   "patches": [], "sql": [], "attrw": [], "cmp": [], "routes": [], "cli": [], "handlers": []}
            V(mod, rec).visit(tree)
            idx[mod] = rec
    OUT.write_text(json.dumps(idx))
    print(len(idx), "modules")


main()
