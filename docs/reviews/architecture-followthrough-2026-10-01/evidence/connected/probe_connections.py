"""Diagnostic combinations at public command + durable projection boundaries.
The initial topology/lease events are injected fixture history, not a compiled
routine or an end-to-end runner. No live DB or model is involved.
"""
import asyncio,json,tempfile
from pathlib import Path
from orchestrator.db import create_engine,create_session_factory,init_db
from orchestrator.graph import Actor,ActorKind,EventEnvelope,FakeClock,GraphCommandContext,SequentialIdGenerator,apply_command,initial_projection,reduce_event,input_bindings_view,node_states_view,leases_view
from orchestrator.graph_runtime import GraphEventStore
from tests.unit.graph_test_utils import canonical_event_payload
from tests.unit.test_graph_commands import _callback_payload

async def scenario(name,expired=False,replacement=False):
 clock=FakeClock(); ids=SequentialIdGenerator(); events=[]
 def add(kind,payload):
  events.append(EventEnvelope(event_id=f'{name}-seed-{len(events)+1}',run_id=name,position=len(events)+1,event_type=kind,schema_version=1,actor=Actor(kind=ActorKind.CONTROLLER),timestamp=clock.now(),payload=canonical_event_payload(kind,payload)))
 add('run_lifecycle_changed',{'to_state':'active'})
 add('node_created',{'node_id':'worker-1','kind':'worker','state':'running'})
 add('lease_granted',{'node_id':'worker-1','lease_id':'lease-1','generation':1,'execution_id':'exec-1','base_snapshot_id':'S0'})
 add('node_created',{'node_id':'verifier-1','kind':'verifier','state':'planned'})
 add('edge_created',{'edge_id':'candidate-edge','from_node_id':'worker-1','from_port':'candidate','to_node_id':'verifier-1','to_port':'candidate_under_test','required':True})
 if expired:
  add('lease_expired',{'node_id':'worker-1','lease_id':'lease-1','generation':1,'execution_id':'exec-1','reason':'lease_expired_without_callback'})
  add('node_state_changed',{'node_id':'worker-1','new_state':'failed','trigger':'lease_expired_without_callback','reason':'lease_expired_without_callback'})
 if replacement:
  add('lease_granted',{'node_id':'worker-1','lease_id':'lease-2','generation':2,'execution_id':'exec-2','base_snapshot_id':'S0'})
  add('node_state_changed',{'node_id':'worker-1','new_state':'running'})
 def command(kind,payload):
  p=initial_projection()
  for e in events:p=reduce_event(p,e)
  new=apply_command(p,events,kind,payload,GraphCommandContext(run_id=name,current_graph_position=events[-1].position),clock,ids)
  events.extend(new); return new
 cb=command('submit_callback',_callback_payload())
 scheduled=command('schedule_tick',{'base_snapshot_id':'S0'})
 with tempfile.TemporaryDirectory(prefix='connected-probe-') as temp:
  engine=create_engine(Path(temp)/'probe.db'); await init_db(engine); sessions=create_session_factory(engine)
  try:
   async with sessions() as session:
    store=GraphEventStore(session)
    await store.append_events(name,0,events); await session.commit()
   async with sessions() as session:
    p,_,position=await GraphEventStore(session).load_projection_with_tail(name)
    bound=list(input_bindings_view(p).get('verifier-1',{}).get('candidate_under_test').record_ids) if input_bindings_view(p).get('verifier-1',{}).get('candidate_under_test') else []
    row={'case':name,'callback_outcome':cb[0].event_type,'reason':cb[0].payload.get('reason'),'producer_state':node_states_view(p)['worker-1'],'consumer_state':node_states_view(p)['verifier-1'],'bound_records':bound,'consumer_granted':any(e.event_type=='lease_granted' and e.payload['node_id']=='verifier-1' for e in scheduled),'persisted_position':position,'active_leases':sum(v.state=='active' for v in leases_view(p).values())}
    expected=not replacement
    assert row['consumer_granted']==expected,row
    assert bool(bound)==expected,row
    assert row['callback_outcome']==('callback_accepted' if expected else 'callback_rejected_stale'),row
    return row
  finally:await engine.dispose()
async def main():
 rows=[await scenario('ordinary-completion'),await scenario('uncontested-expiry',expired=True),await scenario('contested-expiry',expired=True,replacement=True)]
 print(json.dumps({'boundary':'public apply_command → real SQLite GraphEventStore append → fresh-session projection load','limits':'Seeded topology/lease history; no compiled routine, HTTP transport, managed runner or paid model. Assertions test intended behavior.','cases':rows},indent=2))
asyncio.run(main())
