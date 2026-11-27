import { afterEach, describe, expect, it } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { RunEvidenceDigest } from '../RunEvidenceDigest';
import type { RunEvidenceDigestResponse } from '../../../types';

afterEach(() => {
  cleanup();
});

function renderDigest(runId: string, digest?: RunEvidenceDigestResponse, nextPage?: RunEvidenceDigestResponse) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });

  if (digest) {
    queryClient.setQueryData(['runEvidenceDigest', runId, undefined, false, 0], digest);
    if (nextPage) queryClient.setQueryData(['runEvidenceDigest', runId, undefined, false, 2], nextPage);
  }

  return render(
    <QueryClientProvider client={queryClient}>
      <RunEvidenceDigest runId={runId} />
    </QueryClientProvider>,
  );
}

function makeDigest(overrides: Partial<RunEvidenceDigestResponse> = {}): RunEvidenceDigestResponse {
  return {
    run_id: 'run-1',
    status: 'paused',

    is_graph_backed: true,
    generated_at: '2026-01-01T00:00:00Z',
    run_summary: {
      structure_available: true,
      routine_id: 'routine-1',
      repo_name: 'repo-1',
      current_step_index: 0,
      step_count: 1,
      task_count: 2,
      task_status_counts: { pending_user_action: 1, completed: 1 },
      pause_reason: 'manual_gate',
      last_error: 'Graph paused for inspection',
    },
    pending_action_count: 0,
    pending_actions: [],
    pending_actions_truncated: false,
    pending_actions_next_offset: null,
    blockers: [
      'pause_reason:manual_gate',
      'scheduler:waiting_resources:node-b:resource_conflict:write:write',
    ],
    scheduler: {
      graph_event_count: 7,
      ready_count: 0,
      blocked_count: 0,
      waiting_resource_count: 1,
      waiting_gate_count: 0,
      active_lease_count: 0,
      suspended_lease_count: 0,
    },
    representative_nodes: [
      {
        node_id: 'node-a',
        state: 'running',
        role: 'builder',
        title: 'Task Alpha worker',
        evidence_summary: null,
        blockers: [],
      },
      {
        node_id: 'node-b',
        state: 'planned',
        role: 'builder',
        title: 'Task Beta worker',
        evidence_summary: null,
        blockers: ['scheduler:waiting_resources:resource_conflict:write:write'],
      },
    ],
    metrics: {
      total_tokens_read: 11,
      total_tokens_write: 22,
      total_tokens_cache: 7,
      total_duration_ms: 777,
      total_num_actions: 5,
      estimated_cost_usd: 0.1234,
      token_usage_by_model_count: 1,
    },
    ...overrides,
  };
}

describe('RunEvidenceDigest', () => {
  it('renders the digest with hidden evidence and bounded nodes', () => {
    renderDigest('run-1', makeDigest());

    expect(screen.getByText('Run Evidence Digest')).toBeInTheDocument();
    expect(screen.getByText('paused')).toBeInTheDocument();
    expect(screen.getByText('Graph-backed')).toBeInTheDocument();
    expect(screen.getByText('Raw node evidence is hidden in this digest view.')).toBeInTheDocument();
    expect(screen.getByText('node-a')).toBeInTheDocument();
    expect(screen.getByText((_, element) => element?.textContent === 'Task Alpha worker · builder · running')).toBeInTheDocument();
    expect(screen.getByText((_, element) => element?.textContent === 'Task Beta worker · builder · planned')).toBeInTheDocument();
    expect(screen.getByText('1 blocker')).toBeInTheDocument();
    expect(screen.getByText('777ms')).toBeInTheDocument();
    expect(screen.getByText('$0.1234')).toBeInTheDocument();
  });

  it('discloses unavailable current graph facts without presenting zero as a complete count', () => {
    renderDigest('run-1', makeDigest({ graph_facts_status: 'unavailable', is_graph_backed: false, blockers: [], representative_nodes: [] }));

    expect(screen.getByText('Graph evidence unavailable')).toBeInTheDocument();
    expect(screen.getByText('Blocker information is unavailable.')).toBeInTheDocument();
    expect(screen.queryByText('No blockers reported.')).not.toBeInTheDocument();
    expect(screen.queryByText('0 blocked / 0 ready')).not.toBeInTheDocument();
  });

  it('pages through all actionable identities with an exact count', async () => {
    const user = userEvent.setup();
    const first = makeDigest({ blockers: ['pending_action:approval', 'pending_action:clarification', 'pause_reason:manual_gate'], pending_action_count: 3, pending_actions: [
      { task_id: 'task-a', step_id: 'step-a', action_type: 'approval', clarification_request_id: null },
      { task_id: 'task-b', step_id: 'step-b', action_type: 'clarification', clarification_request_id: 'question-b' },
    ], pending_actions_truncated: true, pending_actions_next_offset: 2 });
    const next = makeDigest({ pending_action_count: 3, pending_actions: [
      { task_id: 'task-c', step_id: 'step-c', action_type: 'clarification', clarification_request_id: 'question-c' },
    ], pending_actions_next_offset: null });
    renderDigest('run-1', first, next);
    expect(screen.getByText('3 actions require input')).toBeInTheDocument();
    expect(screen.getByText('task-a')).toBeInTheDocument();
    expect(screen.getByText('question-b')).toBeInTheDocument();
    expect(screen.getByText('pause_reason:manual_gate')).toBeInTheDocument();
    expect(screen.queryByText('pending_action:approval')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Next pending actions' }));
    expect(await screen.findByText('question-c')).toBeInTheDocument();
    expect(screen.queryByText('task-a')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Previous pending actions' }));
    expect(await screen.findByText('task-a')).toBeInTheDocument();
  });

  it('distinguishes no pending actions from unavailable attention', () => {
    const { unmount } = renderDigest('run-1', makeDigest({ blockers: [], pending_action_count: 0 }));
    expect(screen.getByText('No actions require input.')).toBeInTheDocument();
    unmount();
    renderDigest('run-2', makeDigest({ blockers: [], pending_action_count: null }));
    expect(screen.getByText('Pending action information is unavailable.')).toBeInTheDocument();
    expect(screen.queryByText('No blockers reported.')).not.toBeInTheDocument();
  });

  it('renders a graph draft without representative nodes', () => {
    renderDigest(
      'run-draft',
      makeDigest({
        is_graph_backed: false,
        status: 'draft',

        blockers: [],
        representative_nodes: [],
        scheduler: {
          graph_event_count: 0,
          ready_count: 0,
          blocked_count: 0,
          waiting_resource_count: 0,
          waiting_gate_count: 0,
          active_lease_count: 0,
          suspended_lease_count: 0,
        },
      }),
    );

    expect(screen.getByText('Graph not started')).toBeInTheDocument();
    expect(screen.getByText('Graph execution has not started.')).toBeInTheDocument();
    expect(screen.getByText('No blockers reported.')).toBeInTheDocument();
  });

});
