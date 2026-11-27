import { useState } from 'react';
import { Spinner } from '../Spinner';
import { formatDuration, formatTokens } from '../../lib/format';
import { ApiError } from '../../api/client';
import { useRunEvidenceDigest } from '../../hooks/useApi';
import type { RunEvidenceDigestResponse } from '../../types';

function formatCost(value: number | null): string {
  if (value === null) return '—';
  if (value === 0) return '$0.00';
  if (value < 0.001) return '<$0.001';
  if (value < 1) return `$${value.toFixed(4)}`;
  return `$${value.toFixed(2)}`;
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded border border-border bg-bg-elevated/50 px-3 py-2">
      <div className="text-[11px] uppercase tracking-wide text-text-muted">{label}</div>
      <div className="mt-1 text-sm font-medium text-text-primary">{value}</div>
    </div>
  );
}

function NodeRow({ node }: { node: RunEvidenceDigestResponse['representative_nodes'][number] }) {
  return (
    <li className="rounded border border-border bg-bg-elevated/50 px-3 py-2">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate font-mono text-sm text-text-primary">{node.node_id}</div>
          <div className="mt-1 text-xs text-text-secondary">
            {node.title ?? 'Untitled'}
            {node.role ? ` · ${node.role}` : ''}
            {node.state ? ` · ${node.state}` : ''}
          </div>
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1 text-[11px] text-text-muted">
          {node.blockers.length > 0 && (
            <span className="rounded border border-status-failed/35 bg-status-failed/10 px-1.5 py-0.5 text-status-failed">
              {node.blockers.length} blocker{node.blockers.length === 1 ? '' : 's'}
            </span>
          )}
          {node.evidence_summary === null && (
            <span className="rounded border border-border bg-bg-card px-1.5 py-0.5">
              evidence hidden
            </span>
          )}
        </div>
      </div>
      {node.evidence_summary && (
        <p className="mt-2 text-xs text-text-muted">{node.evidence_summary}</p>
      )}
      {node.blockers.length > 0 && (
        <p className="mt-2 text-xs text-text-secondary">{node.blockers.join(' · ')}</p>
      )}
    </li>
  );
}

interface RunEvidenceDigestProps {
  runId: string | undefined;
  enabled?: boolean;
}

export function RunEvidenceDigest({ runId, enabled = true }: RunEvidenceDigestProps) {
  const [pagination, setPagination] = useState<{ runId: string | undefined; offsets: number[] }>({ runId, offsets: [0] });
  const offsets = pagination.runId === runId ? pagination.offsets : [0];
  const offset = offsets[offsets.length - 1];
  const { data, isLoading, error } = useRunEvidenceDigest(runId, {
    enabled,
    include_node_evidence: false,
    pending_actions_offset: offset,
  });

  if (!enabled || !runId) {
    return null;
  }

  if (isLoading) {
    return (
      <section className="mb-6 rounded-lg border border-border bg-bg-card p-4">
        <div className="flex items-center gap-2 text-sm text-text-secondary">
          <Spinner />
          <span>Loading Run Evidence Digest…</span>
        </div>
      </section>
    );
  }

  if (error) {
    const message = error instanceof ApiError ? error.message : 'Failed to load run evidence digest.';
    return (
      <section className="mb-6 rounded-lg border border-status-failed/30 bg-status-failed/5 p-4">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-text-primary">
          Run Evidence Digest
        </h2>
        <p className="mt-2 text-sm text-status-failed">{message}</p>
      </section>
    );
  }

  if (!data) {
    return null;
  }

  const factsUnavailable = data.graph_facts_status === 'unavailable' && data.status !== 'draft';
  const graphLabel = data.is_graph_backed ? 'Graph-backed' : data.status === 'draft' ? 'Graph not started' : 'Graph evidence unavailable';
  const otherBlockers = data.blockers.filter((blocker) => !blocker.startsWith('pending_action:'));
  const blockerPreview = otherBlockers.slice(0, 4);
  const hiddenEvidence = data.representative_nodes.some((node) => node.evidence_summary === null);

  return (
    <section className="mb-6 rounded-lg border border-border bg-bg-card p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold uppercase tracking-wide text-text-primary">
            Run Evidence Digest
          </h2>
          <p className="mt-1 text-xs text-text-secondary">
            Compact readback of run status, blockers, scheduler state, and cost/runtime metrics.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="rounded border border-border bg-bg-elevated px-2 py-1 text-text-muted">
            {data.status}
          </span>
          <span className="rounded border border-border bg-bg-elevated px-2 py-1 text-text-muted">
            {graphLabel}
          </span>
        </div>
      </div>

      <div className="mt-4 grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
        <Stat label="Other blockers" value={factsUnavailable ? 'Unavailable' : otherBlockers.length.toString()} />
        <Stat label="Scheduler" value={factsUnavailable ? 'Unavailable' : `${data.scheduler.blocked_count} blocked / ${data.scheduler.ready_count} ready`} />
        <Stat label="Nodes" value={factsUnavailable ? 'Unavailable' : data.representative_nodes.length.toString()} />
        <Stat label="Runtime" value={formatDuration(data.metrics.total_duration_ms)} />
      </div>

      <div className="mt-3 grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
        <Stat label="Tokens read" value={formatTokens(data.metrics.total_tokens_read)} />
        <Stat label="Tokens write" value={formatTokens(data.metrics.total_tokens_write)} />
        <Stat label="Tokens cache" value={formatTokens(data.metrics.total_tokens_cache)} />
        <Stat label="Cost" value={formatCost(data.metrics.estimated_cost_usd)} />
      </div>

      <div className="mt-4" aria-label="Needs Input">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-text-muted">Needs Input</h3>
        {data.pending_action_count == null || data.pending_actions == null ? (
          <p className="mt-2 text-sm text-text-muted italic">Pending action information is unavailable.</p>
        ) : data.pending_action_count === 0 ? (
          <p className="mt-2 text-sm text-text-muted italic">No actions require input.</p>
        ) : (
          <>
            <p className="mt-2 text-sm text-text-secondary">{data.pending_action_count} action{data.pending_action_count === 1 ? ' requires' : 's require'} input</p>
            <ul className="mt-2 space-y-1" aria-label="Pending actions">
              {data.pending_actions.map((action, index) => (
                <li key={`${offset}-${index}`} className="rounded border border-border bg-bg-elevated/50 px-3 py-2 text-xs text-text-secondary">
                  <div className="font-medium text-text-primary">{action.action_type === 'approval' ? 'Approval' : action.action_type === 'clarification' ? 'Clarification' : action.action_type}</div>
                  <dl className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
                    {action.task_id && <div><dt className="inline">Task: </dt><dd className="inline font-mono break-all">{action.task_id}</dd></div>}
                    {action.step_id && <div><dt className="inline">Step: </dt><dd className="inline font-mono break-all">{action.step_id}</dd></div>}
                    {action.clarification_request_id && <div><dt className="inline">Request: </dt><dd className="inline font-mono break-all">{action.clarification_request_id}</dd></div>}
                  </dl>
                </li>
              ))}
            </ul>
            {(offsets.length > 1 || data.pending_actions_next_offset != null) && (
              <nav aria-label="Pending action pages" className="mt-2 flex items-center gap-3 text-xs">
                <button type="button" disabled={offsets.length === 1} onClick={() => setPagination({ runId, offsets: offsets.slice(0, -1) })} className="text-accent-purple disabled:opacity-50">Previous pending actions</button>
                <span aria-live="polite">Page {offsets.length}</span>
                <button type="button" disabled={data.pending_actions_next_offset == null} onClick={() => { if (data.pending_actions_next_offset != null) setPagination({ runId, offsets: [...offsets, data.pending_actions_next_offset] }); }} className="text-accent-purple disabled:opacity-50">Next pending actions</button>
              </nav>
            )}
          </>
        )}
      </div>

      <div className="mt-4 grid gap-4 lg:grid-cols-2">
        <div>
          <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-text-muted">
            Other blockers
          </div>
          {otherBlockers.length === 0 ? (
            <p className="text-sm text-text-muted italic">{factsUnavailable || data.pending_action_count == null || data.pending_actions == null ? 'Blocker information is unavailable.' : data.pending_action_count > 0 ? 'No other blockers reported.' : 'No blockers reported.'}</p>
          ) : (
            <ul className="space-y-1">
              {blockerPreview.map((blocker) => (
                <li key={blocker} className="rounded border border-border bg-bg-elevated/50 px-3 py-2 text-xs text-text-secondary">
                  {blocker}
                </li>
              ))}
              {otherBlockers.length > blockerPreview.length && (
                <li className="px-3 py-1 text-xs text-text-muted">
                  and {otherBlockers.length - blockerPreview.length} more
                </li>
              )}
            </ul>
          )}
        </div>

        <div>
          <div className="mb-2 flex items-center justify-between gap-3">
            <div className="text-xs font-semibold uppercase tracking-wide text-text-muted">
              Representative nodes
            </div>
            <div className="text-xs text-text-muted">
              {data.scheduler.graph_event_count} graph events
            </div>
          </div>
          {data.representative_nodes.length === 0 ? (
            <p className="text-sm text-text-muted italic">
              {data.is_graph_backed ? 'No representative nodes available yet.' : data.status === 'draft' ? 'Graph execution has not started.' : 'Graph evidence is unavailable.'}
            </p>
          ) : (
            <>
              {hiddenEvidence && (
                <p className="mb-2 text-xs text-text-muted">
                  Raw node evidence is hidden in this digest view.
                </p>
              )}
              <ul className="space-y-2">
                {data.representative_nodes.map((node) => (
                  <NodeRow key={node.node_id} node={node} />
                ))}
              </ul>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
