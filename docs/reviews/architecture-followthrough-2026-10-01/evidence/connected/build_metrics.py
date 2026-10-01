from __future__ import annotations
import ast, datetime, gzip, hashlib, json
from collections import Counter
from pathlib import Path

root=Path.cwd()
out=root/'docs/reviews/architecture-followthrough-2026-10-01/evidence/connected'
types={'Run','RunModel','GraphProjection','ExecutionAttemptValue'}
files={str(p.relative_to(root)):p.read_bytes() for p in sorted((root/'src/orchestrator').rglob('*.py'))}
params=[]; imports=[]; routing_calls=[]
class Scan(ast.NodeVisitor):
 def __init__(self,path): self.path=path; self.scope=[]
 def visit_ClassDef(self,node):
  self.scope.append(node.name); self.generic_visit(node); self.scope.pop()
 def visit_FunctionDef(self,node):
  self.scope.append(node.name)
  for arg in [*node.args.posonlyargs,*node.args.args,*node.args.kwonlyargs]:
   if arg.annotation is None: continue
   typ=ast.unparse(arg.annotation)
   if typ not in types: continue
   attrs=sorted({x.attr for x in ast.walk(node) if isinstance(x,ast.Attribute) and isinstance(x.value,ast.Name) and x.value.id==arg.arg})
   forwards=[{'line':x.lineno,'callee':ast.unparse(x.func)} for x in ast.walk(node) if isinstance(x,ast.Call) and any(isinstance(a,ast.Name) and a.id==arg.arg for a in [*x.args,*[k.value for k in x.keywords]])]
   params.append({'path':self.path,'function':'.'.join(self.scope),'line':arg.lineno,'type':typ,'parameter':arg.arg,'direct_attributes':attrs,'forwarded_to':forwards})
  self.generic_visit(node); self.scope.pop()
 visit_AsyncFunctionDef=visit_FunctionDef
 def visit_ImportFrom(self,node):
  for a in node.names:
   if a.name in types: imports.append({'path':self.path,'line':node.lineno,'symbol':a.name,'module':node.module})
 def visit_Call(self,node):
  if isinstance(node.func,ast.Attribute) and node.func.attr in {'for_run','root_for','_repo_path_for','collect_after_delete'}:
   routing_calls.append({'path':self.path,'function':'.'.join(self.scope),'line':node.lineno,'callee':ast.unparse(node.func),'call':ast.unparse(node)})
  self.generic_visit(node)
for p,b in files.items(): Scan(p).visit(ast.parse(b))
old=json.loads(gzip.decompress((root/'docs/reviews/architecture-recovery-2026-10-01/analysis/extended-facts.json.gz').read_bytes()))
old_params=[{'path':m['path'],**p} for m in old.values() if m['path'].startswith('src/') for p in m['parameters'] if p['type'] in types]
summary={}
for t in sorted(types):
 ps=[p for p in params if p['type']==t]
 summary[t]={'exact_parameters':len(ps),'functions':len({(p['path'],p['function']) for p in ps}),'files':len({p['path'] for p in ps}),'no_direct_attribute_read':sum(not p['direct_attributes'] for p in ps),'forwards_full_object':sum(bool(p['forwarded_to']) for p in ps),'direct_import_sites':sum(i['symbol']==t for i in imports),'direct_import_files':len({i['path'] for i in imports if i['symbol']==t}),'prior_parameters':sum(p['type']==t for p in old_params)}
selected={'src/orchestrator/graph/callbacks.py','src/orchestrator/graph/commands/callbacks.py','src/orchestrator/graph/commands/schedule.py','src/orchestrator/graph/commands/lifecycle.py','src/orchestrator/graph/scheduler.py','src/orchestrator/graph/projections.py','src/orchestrator/graph/projection_queries.py','src/orchestrator/graph/projection_models.py','src/orchestrator/graph/contracts.py','src/orchestrator/artifacts/resolution.py','src/orchestrator/artifacts/gc.py','src/orchestrator/workflow/service.py','src/orchestrator/workflow/graph_driver.py','src/orchestrator/db/access/repositories.py','src/orchestrator/api/routers/graph.py','src/orchestrator/api/routers/runs.py','src/orchestrator/graph_runtime/completion.py','src/orchestrator/graph_runtime/lifecycle_view.py'}
result={'captured_at':datetime.datetime.now(datetime.UTC).isoformat(),'method':'Exact annotation AST inventory; nested lexical bodies included, no alias/type resolution; object forwarding is syntactic, not resolved field propagation. Current working source can change during builders.','summary':summary,'parameters':params,'imports':imports,'routing_calls':routing_calls,'source_manifest':{p:hashlib.sha256(b).hexdigest() for p,b in files.items()},'archived_source_files':sorted(selected)}
out.mkdir(parents=True,exist_ok=True)
(out/'object-flow.json').write_text(json.dumps(result,indent=2)+'\n')
(out/'source-snapshot.json.gz').write_bytes(gzip.compress(json.dumps({p:files[p].decode() for p in sorted(selected)},sort_keys=True).encode(),mtime=0))
print(json.dumps(summary,indent=2))
print('routing calls',len(routing_calls))
from orchestrator.state import Run
from orchestrator.db import RunModel
print('Run fields',len(Run.model_fields),'RunModel columns',len(RunModel.__table__.columns))
