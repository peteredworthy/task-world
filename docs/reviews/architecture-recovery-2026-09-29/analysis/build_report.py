"""Join independent evidence into a portable, source-grounded presentation dataset."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from render_presentation import render


ROOT = Path.cwd()
OUT = Path(__file__).resolve().parent


def read(name: str):
    return json.loads((OUT / name).read_text())


def evidence(row: dict) -> dict:
    path = row.get('path') or row.get('file')
    if not path and row.get('location'):
        path, rest = row['location'].split(':', 1)
        row = {**row, 'line': int(re.match(r'\d+', rest).group())}
    line = row.get('line') or row.get('lines', [1])[0]
    end = row.get('end') or min(max(row.get('lines', [line])), line + 14)
    if end == line:
        end = line + 5
    full = ROOT / path
    snippet = row.get('snippet', '')
    if full.exists() and full.suffix not in {'.json'}:
        lines = full.read_text().splitlines()
        snippet = '\n'.join(f'{i + 1:>4}  {lines[i]}' for i in range(max(0, line - 1), min(len(lines), end)))
    return {'path': path, 'line': line, 'end': end, 'symbol': row.get('symbol', ''), 'note': row.get('note') or row.get('evidence', ''), 'snippet': snippet, 'exists': full.exists()}


def main() -> None:
    findings = read('root-evidence.json')['findings']
    life = read('lifecycle-evidence.json')
    life_overrides = {
        'LIFE-01': ('Completed-run decision admission relies on the surrounding invariants', 'LATENT RISK', 'MEDIUM', 'DERIVED', '11 Hidden State Machines', 'INVARIANT GAP', None),
        'LIFE-02': ('The agreed pause behavior is not yet represented in the API contract', 'STABILITY BLOCKER', 'HIGH', 'CONTRADICTED', '11 Hidden State Machines', 'NONE / MECHANICAL', None),
        'LIFE-03': ('Empty-database restore can re-ingest history that cleanup retired', 'STABILITY BLOCKER', 'HIGH', 'OBSERVED', '6 Dead-Code Resurrection Risk', 'INVARIANT GAP', 'When restoring from history, should deleted legacy runs stay deleted while their records remain available for audit?'),
        'LIFE-04': ('A historical row marker still affects failed-run explanations', 'LATENT RISK', 'HIGH', 'OBSERVED', '14 Hidden Contract Load', 'CONTRACT GAP', 'Do retained historical runs still need the old reopen-marker explanation?'),
        'LIFE-05': ('A legacy finalization example has no identified consumer', 'LATENT RISK', 'HIGH', 'ORPHANED', '5 Ghost Path Overlap', 'NONE / MECHANICAL', None),
    }
    for item in life['findings']:
        name, scope, confidence, status, category, gap, question = life_overrides[item['id']]
        findings.append({'id':item['id'],'name':name,'category':category,'scope':scope,'confidence':confidence,'status':status,'concept':item['concept'],'symptom':item['symptom'],'why':item['causal_explanation'],'paths':item['affected_paths'],'competing':[item['competing_or_ghost_path']],'gap':gap,'missing':item['resolution_gap_exact_question'],'question':question,'automatable':'PARTIAL' if item['id'] in {'LIFE-01','LIFE-03','LIFE-04'} else 'YES','evidence':item['evidence']})
    # The normal production completion probe invalidated the apparent exploit.
    f = next(row for row in findings if row['id'] == 'LIFE-01')
    f['symptom'] = 'A future change to completion invariants could expose a missing local completed-state guard.'
    f['why'] = 'record_decision rejects failed/cancelled runs but omits completed, unlike recorded D11. Independent pure production-command probes found that complete rejects open decision nodes with pending_node, and decisions on completed targets reject as terminal. Thus the local omission exists, but a normally reachable completed/open-decision counterexample was not demonstrated. Do not broaden callback rejection: D2 deliberately permits late read-only evidence.'
    f['missing'] = 'D11 already specifies rejection. Confirm the invariant-dependent protection remains under future completion changes and pin the local admission contract. No new product answer is needed.'

    ui = read('ui-identity-evidence.json')
    ui_overrides = {
        'UI-IDENTITY-01': ('Stopping still stops activity polling in one UI path', 'LATENT RISK', 'CONTRADICTED', '1 Decision Scatter', 'NONE / MECHANICAL', None),
        'UI-IDENTITY-03': ('Bare task IDs collapse distinct step/task clarification owners', 'STABILITY BLOCKER', 'CONTRADICTED', '8 Identity Drift Risk', 'IDENTITY GAP', 'Should T-01 in two different steps share questions and answers, or should each step be independent?'),
        'UI-IDENTITY-04': ('The API reports unavailable summaries while the UI shows empty space', 'STABILITY BLOCKER', 'OBSERVED', '14 Hidden Contract Load', 'BEHAVIOR GAP', 'Should a run show an explicit progress-unavailable message when its old graph history cannot produce a task summary?'),
        'UI-IDENTITY-05': ('Graph progress loses retry and revision meaning in task summaries', 'STABILITY BLOCKER', 'OBSERVED', '3 Competing Paths', 'BEHAVIOR GAP', 'During a revision or an environment blockage, what progress and retry information should the run view show?'),
    }
    for item in ui['findings']:
        if item['id'] not in ui_overrides:
            continue
        name, scope, status, category, gap, question = ui_overrides[item['id']]
        findings.append({'id':item['id'],'name':name,'category':category,'scope':scope,'confidence':'HIGH','status':status,'concept':item['title'],'symptom':item['derived'],'why':item['derived'],'paths':[row['live_path'] for row in item['evidence'] if row.get('live_path')],'competing':[],'gap':gap,'missing':item['resolution_gap'],'question':question,'automatable':'PARTIAL' if question else 'YES','evidence':item['evidence'],'test_evidence':item.get('tests',[])})
    f = next(row for row in findings if row['id'] == 'UI-IDENTITY-01')
    f['symptom'] = 'Activity stops refreshing while a run is still stopping. The list slows to 60 seconds while detail keeps polling every 10 seconds.'
    f['why'] = 'The UI shares a terminal set containing stopping with useActivity and useRuns, while useRun and the backend exclude it. This produces different refresh policies for the same run. D3 already says stopping means in progress. D4 defers UI work, so this is known migration exposure rather than an unanswered product rule.'
    f['missing'] = 'D3 answers the meaning of stopping and D4 defers UI work. Record which final events must remain visible during the planned graph UI migration.'
    f = next(row for row in findings if row['id'] == 'UI-IDENTITY-03')
    f['symptom'] = 'Two tasks in different steps with the same task ID cannot independently ask a pending question.'
    f['why'] = 'A fresh disposable probe compiled S-01/T-01 and S-02/T-01 into distinct worker nodes, persisted the graph to real SQLite, and called the production clarification writer. The first request succeeded. The second raised ClarificationConflictError because lookup uses T-01 alone. Answer carry-forward uses the same bare key, and pending badges also match by it. The probe covers the writer boundary, not a running agent or browser.'
    f['evidence'].append({'path':'docs/reviews/architecture-recovery-2026-09-29/analysis/identity-probe.json','line':1,'symbol':'Independent compiled-graph / SQLite probe','note':json.dumps(read('identity-probe.json'),indent=2)})

    contracts = read('contracts-tests-evidence.json')
    for index, item in enumerate(contracts['findings'], 1):
        identifier = f'CONTRACT-{index:02d}'
        question = item.get('minimal_human_question')
        if index in (1,2,4):
            question = None
        findings.append({'id':identifier,'name':item['finding_name'],'category':{'Rule Copies':'2 Rule Copies','Hidden State Machines':'11 Hidden State Machines','Hidden Contract Load':'14 Hidden Contract Load','Test Evidence Quality':'12 Test Evidence Quality'}[item['category']],'scope':item['scope'],'confidence':item['confidence'],'status':item['status'],'concept':item['concept'],'symptom':item.get('observed_symptom') or item.get('observed symptom'),'why':item['why_this_creates_regressions'],'paths':item['affected_live_paths'],'competing':item['competing_or_ghost_paths'],'gap':item['resolution_gap']['class'],'missing':item['resolution_gap']['question'],'question':question,'automatable':item['automatable'],'evidence':item['detection_evidence']})

    findings.append({'id':'STRUCT-08','name':'Current task-detail controls still request retired endpoints','category':'3 Competing Paths','scope':'STABILITY BLOCKER','confidence':'HIGH','status':'OBSERVED','concept':'UI task detail during graph migration','symptom':'Expanding a task card or opening its prompt can issue a request to an API endpoint that no longer exists.','why':'TaskDetailCard still calls useTask when expanded, and InspectorPanel does so for its selected task. The hooks use api.getTask/getTaskPrompt URLs under /api/runs/{run_id}/tasks/{task_id}. The backend removal intentionally deleted those routes. An independent real ASGI route probe returned 404 for both URLs and verified neither route pattern is registered. The graph node-detail API is live, but the retained task UI still has the old request path. D4 explicitly defers UI rework, so the transition is intentional and its user-visible contract is unfinished.','paths':['Expanded TaskDetailCard -> useTask -> api.getTask','InspectorPanel -> task detail/prompt hooks','TaskFilesPanel -> useTask'],'competing':['Live graph node-detail endpoints','Retained UI task-detail endpoints that return 404'],'gap':'CONTRACT GAP','missing':'D4 establishes the deferred UI migration. Recover the task-detail information and actions that operators still need before replacing or retiring these controls.','question':'Which details must remain available when an operator expands a graph task, including prompts, retry evidence and files?','automatable':'PARTIAL','evidence':[{'path':'ui/src/components/detail/TaskDetailCard.tsx','line':497,'end':519,'symbol':'Expanded task detail query'},{'path':'ui/src/hooks/useApi.ts','line':446,'end':454,'symbol':'useTask'},{'path':'ui/src/api/client.ts','line':480,'end':494,'symbol':'Retained task and prompt requests'},{'path':'ui/src/components/detail/InspectorPanel.tsx','line':337,'end':343,'symbol':'Inspector task detail query'},{'path':'docs/reviews/architecture-recovery-2026-09-29/analysis/route-probe.json','line':1,'symbol':'Real ASGI route probe','note':json.dumps(read('route-probe.json'),indent=2)}]})
    for finding in findings:
        finding['evidence'] = [evidence(row) for row in finding['evidence']]
        finding['reachability'] = 'ORPHANED' if finding['status']=='ORPHANED' else 'LIVE VIA SPECIAL CASE' if finding['id'] in {'LIFE-03','LIFE-04','UI-IDENTITY-04','CONTRACT-03'} else 'LIVE'

    summary = read('structure-summary.json')
    index = read('structural-index.json')
    # A false positive from HTTP client.patch is removed from the mock indicator.
    summary['metrics']['actual_test_patch_sites'] = 2
    summary['metrics']['actual_test_patch_files'] = 1
    modules = [{**row,'symbols':[{key:definition[key] for key in ('q','kind','line','end')} for definition in index[row['name']]['defs']],'routes':index[row['name']]['routes'],'cli':index[row['name']]['cli']} for row in summary['modules']]
    history = read('history-index.json')
    report = {
        'title':'Architecture recovery','subtitle':'Orchestrator: current contracts and risks to safe change','date':'29 September 2026','commit':'f86279751f862dece78d26a4b99095e4dca4d061','captured_at':datetime.now(timezone.utc).isoformat(),
        'scope':'Read-only recovery of current backend, UI, tests and bounded Git lineage. No production refactoring, database mutation, server restart, or paid model execution.',
        'findings':findings,'metrics':summary['metrics'],'packages':summary['packages'],'matrix':summary['matrix'],'modules':modules,'edges':summary['edge_evidence'],'potential_cycles':summary['potential_cycles'],'eager_cycles':summary['eager_cycles'],'object_parameters':summary['object_parameters'],'runtime':read('runtime-snapshot.json'),
        'method':summary['method'],'ui_metrics':{'files':188,'lines':33908,'test_files':33,'test_declarations':220},
        'prior_findings':life['prior_findings_status'],'decisions':life['recorded_decisions'],'representative_tests':contracts['representative_test_evidence'],
        'proofs':[{'name':'Duplicate task clarification ownership','type':'Real SQLite + production writer','outcome':'First request accepted. Distinct region with the same T-01 conflicts.','boundary':'Compiler and graph clarification writer; no live agent/API/browser.'},{'name':'Retired UI task routes','type':'Real ASGI router','outcome':'Task detail and prompt URLs return 404. Neither pattern is registered.','boundary':'Backend route registration and GET request; browser selection not exercised.'},{'name':'Completed/open decision counterexample','type':'Pure production commands','outcome':'Completion rejects open decision nodes. Completed targets reject new decisions.','boundary':'The probe did not establish a reachable post-completion mutation bug.'},{'name':'Existing targeted regression tests','type':'Pytest, real models / API / SQLite / scripted runner','outcome':'3 selected tests passed. Clarification case required --run-slow.','boundary':'Budget schema, stale-summary list/detail, clarification retry/verifier carry-forward. Full gate not rerun for this read-only report.'}],
        'lineage':[{'date':'25 Sep','title':'Lifecycle owners separate','detail':'Graph policy, obligations and finalization begin moving away from legacy row mutation.','sha':'d89e7809a'},{'date':'26 Sep','title':'Transition ownership closes','detail':'Owner boundaries gain permanent checks. The flat attempt model remains.','sha':'603619991'},{'date':'27 Sep','title':'Clarifications move to graph events','detail':'Questions and answers become node-owned graph evidence. Bare task keys still link later prompts.','sha':'042a4a3b2'},{'date':'27–29 Sep','title':'Legacy execution and rows retire','detail':'The engine, routes and step/task/attempt ORM tables are removed. D4 keeps the UI migration deferred.','sha':'70d61b3fc'},{'date':'29 Sep','title':'Historical readback exposes gaps','detail':'Live integration finds missing worktrees and stale summaries. Metadata stays available; the UI still omits the availability flag.','sha':'f96eb366b'}],
        'history_window':{'commits':len(history),'oldest':history[-1]['date'],'newest':history[0]['date']},
        'limitations':['Import reachability is a module-load upper bound. It does not prove function execution or dead code. Dynamic runner discovery and subprocess -m entry points were manually checked.','Call targets are syntactic and not resolved through arbitrary attributes, reflection or every dependency-injection path.','Semantic test classification is sampled at important boundaries. Definition counts are not behavioral coverage or parameterized test counts.','Live API GET probes could not connect. Runtime inventory in the old ledger is historical evidence, not a current measurement.','A bounded 180-commit history window supports lineage. External plugins, all archived journals and every fallback were not inventoried.','All fifteen failure classes were assessed with explicit residual gaps. This is a current evidence recovery, not proof that every architectural defect has been found.'],
        'coverage':[{'category':'1 Decision Scatter','finding':'STRUCT-06','result':'11 identical terminal-node sets across 7 modules; UI stopping policy differs.'},{'category':'2 Rule Copies','finding':'CONTRACT-01','result':'Runner-start bounds agree in two independent schemas. Branch names remain derived at 5 Git sites.'},{'category':'3 Competing Paths','finding':'STRUCT-08','result':'Graph APIs and retained task UI diverge. ORM and raw SQL usages serve distinct maintenance/transaction roles, not proven equivalent implementations.'},{'category':'4 Contradictory Needs Hidden Behind Shared Code','finding':'STRUCT-02','result':'Submission ports differ in ownership and access to private executor state.'},{'category':'5 Ghost Path Overlap','finding':'STRUCT-03','result':'Unused detector registry and legacy finalization example overlap live responsibilities.'},{'category':'6 Dead-Code Resurrection Risk','finding':'LIFE-03','result':'Retained journals can re-enter empty-database bootstrap; actual archive replay outcome remains untested.'},{'category':'7 Load-Bearing Accidents','finding':'STRUCT-01','result':'Broad public barrels, deferred imports and compatibility summaries carry important contracts.'},{'category':'8 Identity Drift Risk','finding':'UI-IDENTITY-03','result':'Step/task regions differ; clarification lookup collapses them to bare task ID. Writer collision reproduced.'},{'category':'9 Missing Reference Objects / Object Drag','finding':'STRUCT-05','result':'Broad projection input measured. Identity-only consumption has not been established.'},{'category':'10 Hydration Boundary Confusion','finding':'STRUCT-05','result':'Repository now loads run metadata without nested legacy rows. Projection is immutable, not lazy ORM state. No current lazy-hydration defect found in bounded audit.'},{'category':'11 Hidden State Machines','finding':'CONTRACT-02','result':'Six attempt tags share 81 fields. Normal command and reducer guards provide protections.'},{'category':'12 Test Evidence Quality','finding':'STRUCT-07','result':'Wiring, transport ingress, command acceptance and real-process proof are distinguished.'},{'category':'13 Test Architecture Mismatch','finding':'STRUCT-05','result':'Large projections/fixture graphs can obscure narrow rule inputs. Broad setup alone is not proof of an incorrect boundary.'},{'category':'14 Hidden Contract Load','finding':'STRUCT-04','result':'HTTP status depends on prose; task UI assumes attempts; process ownership has a deliberate scope limit.'},{'category':'15 Architectural Lineage','finding':'LIFE-04','result':'Legacy removal has explicit decisions and commits. Some compatibility read horizons remain unknown.'}],
        'indicators':[{'name':'Decision Scatter','fact':'11 copies of one terminal-node set in 7 modules. All copies agree today.','kind':'Measured'},{'name':'Rule Copies','fact':'Two schemas independently cap runner starts at 16. Five Git sites derive the same run branch name.','kind':'Observed'},{'name':'Competing Paths','fact':'Native graph state and UI task summaries carry different meanings. Runner ingress and durable admission are intentionally distinct.','kind':'Observed'},{'name':'Ghost Path Overlap','fact':'Three unused detector-registry functions and one legacy finalization example have no identified in-repository consumer.','kind':'Bounded reachability'},{'name':'Dead-Code Resurrection Risk','fact':'Empty-DB bootstrap consumes retained journals. Retired-aggregate policy is not applied there.','kind':'Observed path; replay unknown'},{'name':'Load-Bearing Accident Risk','fact':'635 graph exports, 45 direct production importers, a 64-module potential import component.','kind':'Measured potential dependencies'},{'name':'Identity Drift Risk','fact':'Two distinct step/task regions with bare T-01 reproduce a pending-question collision at the real writer.','kind':'Probe observed'},{'name':'Object Drag','fact':'397 GraphProjection parameters in 395 functions. 244 have no direct field access; indirect reads remain uncounted.','kind':'Measured; identity-only unknown'},{'name':'Hidden Contract Load','fact':'One HTTP status rule reads error prose. Submission coordination reaches private execution resources.','kind':'Observed'},{'name':'State-Machine Ambiguity','fact':'81 attempt fields, 55 nullable, 6 state tags. Transition guards protect normal event admission.','kind':'Observed; invariant mapping pending'},{'name':'Behavioral Test Coverage','fact':'4,870 Python test definitions and 220 UI test declarations are structural counts. Semantic coverage is unquantified.','kind':'Counts; sampled semantic audit'},{'name':'Architectural Lineage Ambiguity','fact':'Legacy removal and deferred UI work have recorded owner decisions. Compatibility retention and restore policy need evidence.','kind':'Mixed: explicit / unknown'}],
    }
    (OUT / 'report.json').write_text(json.dumps(report, ensure_ascii=False, separators=(',',':')))
    render(report)
    print(json.dumps({'findings':len(findings),'blockers':sum(row['scope']=='STABILITY BLOCKER' for row in findings),'html_bytes':(OUT.parent/'architecture-recovery.html').stat().st_size,'missing_evidence_paths':[row['path'] for finding in findings for row in finding['evidence'] if not row['exists']]},indent=2))


if __name__ == '__main__':
    main()
