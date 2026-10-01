"""Module + symbol reachability over index.json.

Module reachability: import closure (incl. function-local imports) from
production entry points. Symbol refs: name-token reference counts across
src/scripts vs tests (heuristic; catches dynamic use by name only).
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

H = Path(__file__).parent
idx = json.loads((H / "index.json").read_text())
ROOT = Path("/Users/peter/code/task-world")

ENTRY = ["orchestrator.cli.main", "scripts.serve", "scripts.worker", "orchestrator.api.app"]

mods = set(idx)


def resolve(m: str, name: str | None) -> list[str]:
    out = []
    if name and f"{m}.{name}" in mods:
        out.append(f"{m}.{name}")
    # walk up to nearest module
    parts = m.split(".")
    while parts:
        c = ".".join(parts)
        if c in mods:
            out.append(c)
            break
        parts.pop()
    return out


edges = defaultdict(set)
for m, r in idx.items():
    for im in r["imports"]:
        for t in resolve(im["mod"], im["name"]):
            if t != m:
                edges[m].add(t)
        # parent packages execute __init__
    parts = m.split(".")
    for i in range(1, len(parts)):
        p = ".".join(parts[:i])
        if p in mods:
            edges[m].add(p)

# dynamic imports: importlib.import_module("x") / string module refs
dyn = defaultdict(set)
for m, r in idx.items():
    for q, callee, line in r["calls"]:
        if callee.endswith("import_module"):
            dyn[m].add(line)

seen = set()
stack = [e for e in ENTRY if e in mods]
while stack:
    m = stack.pop()
    if m in seen:
        continue
    seen.add(m)
    stack.extend(edges[m] - seen)

src_mods = [m for m in mods if idx[m]["path"].startswith("src/")]
unreach = sorted(m for m in src_mods if m not in seen)
json.dump({"reachable": sorted(seen), "unreachable_src": unreach, "dyn_import_sites": {k: sorted(v) for k, v in dyn.items()}},
          open(H / "reach.json", "w"), indent=1)
print("src modules", len(src_mods), "reachable", len([m for m in src_mods if m in seen]))
print("UNREACHABLE src modules:")
for m in unreach:
    # who imports it?
    importers = [k for k, v in edges.items() if m in v]
    ti = [k for k in importers if k.startswith("tests")]
    si = [k for k in importers if not k.startswith("tests")]
    print(f"  {m} loc={idx[m]['loc']} src_importers={si[:4]} test_importers={len(ti)}")
print("dynamic import sites:", {k: v for k, v in dyn.items() if not k.startswith("tests")})

# --- symbol reference counts (top-level + class-level names) ---
tok = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
src_counts = Counter()
test_counts = Counter()
for m, r in idx.items():
    text = (ROOT / r["path"]).read_text(encoding="utf-8")
    c = Counter(tok.findall(text))
    (test_counts if r["path"].startswith("tests") else src_counts).update(c)

rows = []
for m in src_mods:
    for d in idx[m]["defs"]:
        name = d["q"].split(".")[-1]
        depth = d["q"].count(".")
        if depth > 1 or name.startswith("__"):
            continue
        rows.append((m, d["q"], d["kind"], d["line"], d["end"] - d["line"] + 1, src_counts[name], test_counts[name]))
json.dump(rows, open(H / "symrefs.json", "w"))
# symbols referenced only once in src (their own def) — candidate orphan
orph = [r for r in rows if r[5] <= 1 and not any(dd in ("router", "app") for dd in [])]
print("\nsymbols whose name appears once in src/scripts (def only):", len(orph))
big = sorted(orph, key=lambda r: -r[4])[:60]
for r in big:
    print(f"  {r[0]}:{r[3]} {r[1]} ({r[2]}, {r[4]} lines) tests_refs={r[6]}")
