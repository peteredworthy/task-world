import ast,json,sys
from collections import Counter,defaultdict
from pathlib import Path
R=Path("/Users/peter/code/task-world/src/orchestrator")
PARAMS={"run","run_model","task","task_model","projection","attempt","node","lease"}
IDF=lambda a: a.endswith("_id") or a in {"id","generation","execution_mode","status","state"}
res=defaultdict(list)
for p in R.rglob("*.py"):
    if "__pycache__" in p.parts: continue
    t=ast.parse(p.read_text())
    for fn in ast.walk(t):
        if not isinstance(fn,(ast.FunctionDef,ast.AsyncFunctionDef)): continue
        ps={a.arg:a for a in fn.args.args+fn.args.kwonlyargs}
        for name in PARAMS & set(ps):
            ann=ast.unparse(ps[name].annotation) if ps[name].annotation else "?"
            attrs=Counter(); passed=0; methods=Counter()
            for n in ast.walk(fn):
                if isinstance(n,ast.Attribute) and isinstance(n.value,ast.Name) and n.value.id==name:
                    attrs[n.attr]+=1
                if isinstance(n,ast.Call):
                    if isinstance(n.func,ast.Attribute) and isinstance(n.func.value,ast.Name) and n.func.value.id==name:
                        methods[n.func.attr]+=1
                    for a in list(n.args)+[k.value for k in n.keywords]:
                        if isinstance(a,ast.Name) and a.id==name: passed+=1
            res[(name,ann)].append({"fn":f"{p.relative_to(R)}:{fn.lineno}:{fn.name}","attrs":dict(attrs),"methods":dict(methods),"passed":passed})
out={}
for (name,ann),fs in sorted(res.items(),key=lambda x:-len(x[1])):
    if len(fs)<8: continue
    idonly=sum(1 for f in fs if f["attrs"] and all(IDF(a) for a in f["attrs"]) and not f["methods"])
    passonly=sum(1 for f in fs if not f["attrs"] and f["passed"])
    few=sum(1 for f in fs if f["attrs"] and len(f["attrs"])<=2)
    allattr=Counter(a for f in fs for a in f["attrs"])
    print(f"{name}: {ann}  consumers={len(fs)} id/status-only={idonly} pass-through-only={passonly} <=2attrs={few}")
    print("    top attrs:",allattr.most_common(12))
    out[f"{name}:{ann}"]=fs
json.dump(out,open("drag.json","w"))
