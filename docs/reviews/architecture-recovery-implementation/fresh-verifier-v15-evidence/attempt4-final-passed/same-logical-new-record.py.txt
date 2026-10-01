import asyncio,json,tempfile,hashlib
from pathlib import Path
from httpx import ASGITransport,AsyncClient
from orchestrator.api import create_app
from orchestrator.db import create_engine,init_db,RunModel
from orchestrator.graph_runtime import GraphEventStore,GraphController
from tests.integration.test_graph_api import _save_manual_graph_run,_routine,_event,_verification_report_accepted,FakeClock,_RunSeedIdGenerator
async def main():
 root=Path(tempfile.mkdtemp(prefix='v15-environment-',dir='/private/tmp'));engine=create_engine(str(root/'test.db'));await init_db(engine);app=create_app(db_path=str(root/'test.db'),auth_disabled=True,spawn_agents=False,artifact_project_root=root,routine_dirs=[]);run='v15-modern-environment';region='step-1/task-1';await _save_manual_graph_run(app,run)
 async with app.state.session_factory() as s:
  row=await s.get(RunModel,run);row.routine_embedded=_routine().model_dump(mode='json',by_alias=True)
  store=GraphEventStore(s);await store.append_events(run,0,[_event('run_lifecycle_changed',{'to_state':'active'}),_event('node_created',{'node_id':'old-worker','kind':'worker','state':'completed','task_region_id':region,'attempt_number':3,'max_attempts':3}),_event('output_record_accepted',{'record_id':'old-candidate','record_kind':'output','record_type':'candidate','producer_node_id':'old-worker','port':'candidate','schema':'ImplementationCandidate','candidate_id':'old-candidate','task_region_id':region,'attempt_number':3,'value':{'summary':'old'}}),_event('node_created',{'node_id':'old-verifier','kind':'verifier','state':'completed','task_region_id':region,'attempt_number':9,'max_attempts':9}),_verification_report_accepted(node_id='old-verifier',candidate_id='old-candidate',record_id='old-report',outcome='passed',value={'outcome':'passed','grades':[{'requirement_id':'req-1','grade':'A','reason':'old grade'}]}),_event('verification_passed',{'verifier_node_id':'old-verifier','candidate_id':'old-candidate','task_region_id':region,'record_id':'old-report','value':{'outcome':'passed'}}),_event('node_created',{'node_id':'current-worker','kind':'worker','role':'builder','state':'running','task_region_id':region,'attempt_number':2,'max_attempts':5}),_event('lease_granted',{'node_id':'current-worker','lease_id':'lease','generation':1,'execution_id':'exec','base_snapshot_id':'S0'})]);await s.commit()
 controller=GraphController(app.state.session_factory,FakeClock(),_RunSeedIdGenerator(run),auto_dispatch=False)
 callback=await controller.handle_command(run,await controller.current_position(run),'submit_callback',{'node_id':'current-worker','execution_id':'exec','lease_id':'lease','lease_generation':1,'base_snapshot_id':'S0','observed_graph_position':await controller.current_position(run),'complete_node':False,'idempotency_key':'current-worker-candidate','payload_hash':'typed-probe','payload':{'output_records':[{'record_id':'current-candidate','record_kind':'output','record_type':'candidate','producer_node_id':'current-worker','port':'candidate','schema':'ImplementationCandidate','candidate_id':'old-candidate','task_region_id':region,'attempt_number':2,'value':{'summary':'new current candidate'}}]}})
 assert any(e.event_type=='callback_accepted' for e in callback.events),[e.model_dump(mode='json') for e in callback.events]
 async with app.state.session_factory() as s:
  store=GraphEventStore(s);await store.append_events(run,await store.current_position(run),[_event('node_created',{'node_id':'current-check','kind':'check','state':'completed','task_region_id':region}),_event('output_record_accepted',{'record_id':'check-result','record_kind':'output','record_type':'check_result','producer_node_id':'current-check','port':'check_result','schema':'CheckResult','task_region_id':region,'candidate_id':'old-candidate','attempt_number':2,'value':{'status':'failed','classification':'tool_unavailable','command_id':'check','command_text':'check','command':{'cmd':'check'},'worktree_path':'.','base_snapshot_id':'S0','execution_id':'exec-check','exit_code':127,'duration_ms':1,'stdout_tail':'','stderr_tail':'not found','stdout_truncated':False,'stderr_truncated':False,'timeout_seconds':60,'environment_policy':{}}})]);await s.commit()
 async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as c:
  response=await c.get('/api/runs/'+run);t=response.json()['steps'][0]['tasks'][0];assert response.status_code==200 and t['graph_state']=='blocked_environment',t
  assert (t['current_attempt'],t['max_attempts'],t['grade_summary'][0]['grade'])==(2,5,None),t
  assert t['graph_disposition'] is None and 'old grade' not in t['graph_blockers'],t
  async with app.state.session_factory() as s:
   store=GraphEventStore(s);await store.rebuild_read_models(run);await store.rebuild_archival_views(run);await s.commit()
  rebuilt=await c.get('/api/runs/'+run);assert response.json()['steps']==rebuilt.json()['steps']
  nodes={}
  for node in ['old-verifier','current-worker','current-check']:
   detail=await c.get('/api/runs/'+run+'/graph/nodes/'+node+'?payload_mode=full');assert detail.status_code==200;nodes[node]=detail.json()
  print(json.dumps({'scope':'Retained old report -> actual newer worker callback accepts distinct exact record/current-candidate with same logical old-candidate; old report hidden -> retained current environmental check, publicAPI and both owner rebuilds. No full planner/check subprocess claim.','root':str(root),'body':response.json(),'rebuilt':rebuilt.json(),'full_nodes':nodes,'callback_events':[e.model_dump(mode='json') for e in callback.events]},indent=2))
 await engine.dispose()
asyncio.run(main())
