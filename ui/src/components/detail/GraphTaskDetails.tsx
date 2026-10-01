import { useState } from 'react';
import { useTask } from '../../hooks/useApi';
import type { NodeDetailResponse } from '../../types';

export function GraphNodeDetails({ node }: { node: NodeDetailResponse }) {
  const [showPrompt, setShowPrompt] = useState(false);
  return <div className="space-y-3 text-sm">
    {node.truncated && <p role="status" className="text-text-muted">Execution evidence is partial; bounded records may omit older details.</p>}
    {node.usage_summary && Object.keys(node.usage_summary).length ? <section>
      <h4 className="font-semibold">Recorded node usage</h4>
      {typeof node.usage_summary.tokens === 'number' && <p>{node.usage_summary.tokens} input and output tokens</p>}
      {typeof node.usage_summary.actions === 'number' && <p>{node.usage_summary.actions} actions</p>}
      {typeof node.usage_summary.duration_ms === 'number' && <p>{node.usage_summary.duration_ms} ms</p>}
      {typeof node.usage_summary.actions_for_node_kind === 'number' && <p>{node.usage_summary.actions_for_node_kind} actions across this node kind</p>}
      {typeof node.usage_summary.duration_ms_for_node_kind === 'number' && <p>{node.usage_summary.duration_ms_for_node_kind} ms across this node kind</p>}
    </section> : <p className="text-text-muted">No model usage has been recorded for this node.</p>}
    <p>Execution: {node.node_id} · {node.role ?? node.kind} · {node.state ?? 'Unavailable'}</p>
    {node.active_lease?.state === 'active' && <p className="text-text-muted">An agent currently owns this execution.</p>}
    <section><h4 className="font-semibold">Inputs</h4>{Object.entries(node.input_ports).map(([port, ids]) => <div key={port}><p>{port}</p>{ids.map(id => <p key={id}>{id}</p>)}</div>)}</section>
    <section><h4 className="font-semibold">Accepted outputs</h4>{node.output_records.length ? node.output_records.map((record, index) => <pre key={String(record.record_id ?? index)} className="overflow-auto whitespace-pre-wrap text-xs">{JSON.stringify(record, null, 2)}</pre>) : <p className="text-text-muted">No accepted outputs in this view.</p>}</section>
    <section><h4 className="font-semibold">Files and snapshots</h4>{node.file_state_records.length ? node.file_state_records.map((record, index) => <pre key={String(record.record_id ?? index)} className="overflow-auto whitespace-pre-wrap text-xs">{JSON.stringify(record, null, 2)}</pre>) : <p className="text-text-muted">File evidence is unavailable for this execution.</p>}</section>
    <button type="button" className="text-accent-purple" onClick={() => setShowPrompt(!showPrompt)}>View prompt context</button>
    {showPrompt && <section><p className="text-text-muted">The exact historical prompt text was not retained. This graph view shows its recorded context.</p>{node.prompt_summary ? <pre className="overflow-auto whitespace-pre-wrap text-xs">{JSON.stringify(node.prompt_summary, null, 2)}</pre> : <p role="status">Prompt context unavailable.</p>}</section>}
    <section><h4 className="font-semibold">Execution history</h4>{node.events.map(event => <p key={event.event_id} className="text-xs text-text-muted">{event.position}: {event.event_type}</p>)}</section>
  </div>;
}

export function GraphTaskDetails({ runId, taskId, stepId }: { runId: string; taskId: string; stepId?: string }) {
  const query = useTask(runId, taskId, stepId);
  if (query.isLoading) return <p role="status">Loading graph task detail…</p>;
  if (query.error) return <p role="alert">{query.error.message}</p>;
  if (!query.data?.graph_detail) return <p role="status">Graph task detail unavailable.</p>;
  const graph = query.data.graph_detail;
  return <div className="space-y-4">
    <p className="text-sm text-text-muted">{graph.taskRegionId}</p>
    {graph.partial && <p role="status">This graph view is partial. More executions may be available.</p>}
    <section><h4 className="font-semibold">Requirements</h4>{!graph.requirementsAvailable && <p role="status">Requirements are unavailable in the retained routine.</p>}{query.data.checklist.map(item => <p key={item.req_id} className="text-sm">{item.req_id}: {item.desc}</p>)}</section>
    {graph.nodes.length ? graph.nodes.map(node => <GraphNodeDetails key={node.node_id} node={node} />) : <p role="status">No execution detail is available yet.</p>}
  </div>;
}
