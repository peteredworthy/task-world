"""Validate the recovery artifact and compact generated indexes, without app I/O."""
from __future__ import annotations

from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
import re

ROOT = Path.cwd()
OUT = Path(__file__).resolve().parent
REPORT = OUT.parent / 'README.md'


def read_json(name):
    path = OUT / name
    return json.loads(path.read_bytes() if path.exists() else gzip.decompress(path.with_suffix('.json.gz').read_bytes()))


def main():
    errors = []
    checks = {}
    for path in OUT.glob('*.json'):
        json.loads(path.read_text())
    for path in OUT.glob('*.json.gz'):
        json.loads(gzip.decompress(path.read_bytes()))
    text = REPORT.read_text()
    required = ['Category','Scope','Confidence','Status','Concept','Observed symptom',
        'Detection evidence','Why this creates regressions','Affected live paths',
        'Competing or ghost paths','Resolution gap','Minimal human question','Automatable']
    findings = []
    for match in re.finditer(r'^### (F\d+ — [^\n]+)\n(.*?)(?=^### F\d+|^## |\Z)', text, re.M|re.S):
        name, body = match.groups()
        fields = dict(re.findall(r'^\*\*([^*]+):\*\* (.*?)(?=^\*\*[^*]+:\*\*|\Z)',body,re.M|re.S))
        missing = set(required)-fields.keys()
        if missing:
            errors.append(f'{name}: missing {sorted(missing)}')
        findings.append({'id':name.split(' — ')[0],'name':name.split(' — ',1)[1],
            **{k.lower().replace(' ','_'):v.strip() for k,v in fields.items()}})
    if len(findings)!=9:
        errors.append(f'Expected nine findings, got {len(findings)}')
    for f in findings:
        for key, valid in [('scope', ['STABILITY BLOCKER','LATENT RISK','ENHANCEMENT']),
            ('confidence',['HIGH','MEDIUM','LOW']), ('status',['OBSERVED','DERIVED','LIKELY INTENT','CONTRADICTED','ORPHANED','UNKNOWN']),
            ('automatable',['YES','PARTIAL','NO'])]:
            if not any(f.get(key,'').startswith(v) for v in valid):
                errors.append(f'{f["id"]}: invalid {key}')
    (OUT/'findings.json').write_text(json.dumps({'report':'../README.md','findings':findings},indent=2))
    links=[]
    for doc in [REPORT, OUT/'README.md']:
        for target in re.findall(r'\]\(([^)]+)\)',doc.read_text()):
            if '://' in target or target.startswith('#'):
                continue
            target=target.strip('<>')
            parts=target.rsplit(':',1)
            line=int(parts[-1]) if len(parts)==2 and parts[-1].isdigit() else None
            local=parts[0] if line is not None else target
            path=Path(local) if local.startswith('/') else doc.parent/local
            if not path.exists():
                errors.append(f'missing linked file: {target}')
            elif line is not None and not 1<=line<=len(path.read_text().splitlines()):
                errors.append(f'line outside file: {target}')
            links.append(target)
    manifest=read_json('source-manifest.json')
    ui=read_json('ui-structural-index.json')
    for record in manifest+ui:
        path=ROOT/record['path']
        if hashlib.sha256(path.read_bytes()).hexdigest()!=record['sha256']:
            errors.append('source drift: '+record['path'])
    checks['source_files_unchanged']=len(manifest)+len(ui)
    checks['linked_files_and_line_bounds']=len(links)
    checks['finding_count']=len(findings)
    checks['scopes']=dict(Counter(f['scope'].split('.')[0] for f in findings))
    checks['agent_probe_assertions']=all(read_json('agent-binding-probe.json')['checks'].values())
    readback=read_json('readback-probe.json')
    checks['readback_diagnostic_consistent']=(readback['graph_outcome_completed'] and readback['detail']['task_count']==1
        and readback['event_counts']['runner_execution_finalized']==2 and not readback['trace']['attempts']
        and readback['digest']['run_summary']['task_count']==0)
    # Match sampled test references to refreshed syntax definitions, not names from old reports.
    index=read_json('structural-index.json')
    by_path={r['path']:r for r in index.values()}
    for case in read_json('contracts-evidence.json')['test_evidence']:
        file, _, symbol = case['test'].partition('::')
        if not any(d['q'].split('.')[-1]==symbol for d in by_path.get(file,{}).get('defs',[])):
            errors.append('unresolved sampled test: '+case['test'])
    checks['named_test_samples']=len(read_json('contracts-evidence.json')['test_evidence'])
    for k in ['agent_probe_assertions','readback_diagnostic_consistent']:
        if not checks[k]: errors.append(k+' failed')
    # Gzip is deterministic and remains ordinary machine-readable JSON.
    compacted=[]
    for path in sorted(OUT.glob('*.json')):
        if path.stat().st_size>400_000:
            data=json.dumps(json.loads(path.read_bytes()),separators=(',',':')).encode()
            compressed=gzip.compress(data,mtime=0)
            path.with_suffix('.json.gz').write_bytes(compressed)
            path.unlink()
            compacted.append({'path':path.name+'.gz','json_bytes':len(data),'gzip_bytes':len(compressed)})
    result={'status':'passed' if not errors else 'failed','checks':checks,'errors':errors,'compacted':compacted,
        'limitations':'Checks link existence/ranges and recorded evidence consistency, not semantic truth of every source claim.'}
    (OUT/'report-validation.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result,indent=2))
    if errors:raise SystemExit(1)


if __name__=='__main__':
    main()
