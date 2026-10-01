import { useState } from 'react';
import { useGraphNodeDetail, useRunTrace } from '../../hooks/useApi';
import type { RunTraceExecution, RunTraceResponse } from '../../types';
import { GraphNodeDetails } from './GraphTaskDetails';

function ExecutionEvidence({ runId, nodeId }: { runId: string; nodeId: string }) {
  const node = useGraphNodeDetail(runId, nodeId, 'full');
  if (node.isLoading) return <p role="status">Loading node evidence…</p>;
  if (node.error) return <p role="alert">{node.error.message}</p>;
  if (!node.data) return <p role="status">Node evidence unavailable.</p>;
  return <section className="mt-3 border-t border-border pt-3">
    <p className="mb-3 text-text-muted">Current node evidence may include other executions of this node. The execution receipt above identifies this history entry.</p>
    <GraphNodeDetails node={node.data} />
  </section>;
}

function ExecutionRow({ execution, runId }: { execution: RunTraceExecution; runId: string }) {
  const [expanded, setExpanded] = useState(false);
  return <li className="rounded-lg border border-border p-4 text-sm">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div>
        <p className="font-semibold text-text-primary">{execution.task_title ?? execution.node_title ?? execution.node_id}</p>
        <p className="text-text-muted">{execution.step_title ?? execution.step_id ?? 'Step unavailable'} · {execution.role ?? execution.kind ?? 'Role unavailable'}</p>
      </div>
      <span className="rounded bg-bg-tertiary px-2 py-1 text-xs">{execution.disposition ?? execution.latest_event_type.replace(/^runner_/, '').replaceAll('_', ' ')}</span>
    </div>
    <dl className="mt-3 grid gap-1 text-xs text-text-muted">
      <div><dt className="inline">Execution: </dt><dd className="inline break-all">{execution.execution_id}</dd></div>
      <div><dt className="inline">Node: </dt><dd className="inline break-all">{execution.node_id}</dd></div>
      <div><dt className="inline">Started: </dt><dd className="inline">{new Date(execution.started_at).toLocaleString()} · position {execution.started_position}</dd></div>
      <div><dt className="inline">Latest recorded boundary: </dt><dd className="inline">{execution.latest_event_type} · position {execution.latest_position} · {new Date(execution.observed_at).toLocaleString()}</dd></div>
    </dl>
    {execution.usage ? <section className="mt-3 text-xs text-text-muted">
      <p>{execution.usage.complete ? 'Recorded usage' : 'Partial recorded usage'} · {execution.usage.model ?? `${execution.usage.recorded_models} models`}</p>
      <p>{execution.usage.input_tokens} input · {execution.usage.output_tokens} output · {execution.usage.cache_read_tokens} cache read · {execution.usage.cache_write_tokens} cache write tokens</p>
      <p>{execution.usage.duration_ms} ms · {execution.usage.num_actions} actions · {execution.usage.cost_usd === null ? 'Cost unavailable' : `$${execution.usage.cost_usd.toFixed(6)} recorded cost`}</p>
    </section> : <p className="mt-3 text-xs text-text-muted">No model usage has been recorded for this execution.</p>}
    <button type="button" className="mt-3 text-accent-purple" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{expanded ? 'Hide current node evidence' : 'View current node evidence'}</button>
    {expanded && <ExecutionEvidence runId={runId} nodeId={execution.node_id} />}
  </li>;
}

export function RunExecutionHistory({ pages }: { pages: RunTraceResponse[] }) {
  const first = pages[0];
  if (!first) return <p role="status">Graph execution history unavailable.</p>;
  if (first.availability === 'unavailable') return <p role="status">{first.unavailable_reason ?? 'Graph execution history unavailable.'}</p>;
  const executions = [...new Map(pages.flatMap(page => page.executions).map(execution => [execution.execution_id, execution])).values()];
  return <section className="space-y-4">
    <div><h2 className="text-sm font-semibold text-text-primary">Graph execution history</h2>
      <p className="text-xs text-text-muted">{executions.length} recorded runner executions shown, newest first. Finalized execution receipts do not imply that a task or the run passed verification.</p>
      <p className="text-xs text-text-muted">Historical prompts and tool transcripts are unavailable in this view. Usage appears when recorded by the runner.</p>
    </div>
    {executions.length ? <ol className="space-y-3">{executions.map(execution => <ExecutionRow key={execution.execution_id} execution={execution} runId={first.run_id} />)}</ol> : <p role="status">No graph runner executions have been recorded.</p>}
  </section>;
}

export function RunTraceExplorer({ runId, runStatus }: { runId: string; runStatus?: string }) {
  const query = useRunTrace(runId, runStatus);
  if (query.isLoading) return <p role="status">Loading graph execution history…</p>;
  if (query.error && !query.data) return <p role="alert">{query.error.message}</p>;
  return <div className="space-y-4">
    <RunExecutionHistory pages={query.data?.pages ?? []} />
    {query.error && <p role="alert">Could not load more execution history: {query.error.message}</p>}
    {query.hasNextPage && <button type="button" className="text-sm text-accent-purple" disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>{query.isFetchingNextPage ? 'Loading older executions…' : 'Load older executions'}</button>}
  </div>;
}
