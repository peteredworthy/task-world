import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TaskDetailCard } from '../../src/components/detail/TaskDetailCard';
import type { NodeDetailResponse } from '../../src/types';
import { readGraphProof, type GraphReadbackProof } from '../graphReadbackProof';

let proof: GraphReadbackProof;
beforeAll(async () => { proof = await readGraphProof(); }, 30000);
afterEach(cleanup);

function renderCard(node: NodeDetailResponse = proof.responses['/node']) {
  const run = proof.responses['/detail'];
  const step = run.steps[0];
  const task = step.tasks[0];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(['graphNodeDetail', run.id, node.node_id, 'full'], node);
  return render(<QueryClientProvider client={client}>
    <TaskDetailCard taskId={task.id} stepId={step.id} taskTitle={task.title} stepTitle={step.title}
      status={task.status} events={[]} gradeSummary={task.grade_summary} attemptsSummary={task.attempts_summary}
      runId={run.id} graphNodeId={node.node_id} graphTaskState="completed" />
  </QueryClientProvider>);
}

async function expandTask() {
  await userEvent.click(screen.getByRole('button', { name: /Toggle details for task/ }));
}

describe('TaskDetailCard - current graph execution evidence', () => {
  it('shows the actual execution identity, role and state from the production graph API', async () => {
    expect(proof.completed).toBe(true);
    expect(proof.model_transport_used).toBe(false);
    renderCard();
    await expandTask();
    const node = proof.responses['/node'];
    expect(screen.getByText(`Execution: ${node.node_id} · ${node.role} · ${node.state}`)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Attempt #/ })).not.toBeInTheDocument();
  });

  it('shows recorded node tokens, actions and duration without relying on attempt metrics', async () => {
    renderCard();
    await expandTask();
    const usage = proof.responses['/node'].usage_summary!;
    expect(screen.getByRole('heading', { name: 'Recorded node usage' })).toBeInTheDocument();
    expect(screen.getByText(`${usage.tokens} input and output tokens`)).toBeInTheDocument();
    expect(screen.getByText(`${usage.actions} actions`)).toBeInTheDocument();
    expect(screen.getByText(`${usage.duration_ms} ms`)).toBeInTheDocument();
  });

  it('retains actual accepted outputs, file evidence and input identities', async () => {
    renderCard();
    await expandTask();
    const node = proof.responses['/node'];
    expect(node.output_records.length).toBeGreaterThan(0);
    expect(node.file_state_records.length).toBeGreaterThan(0);
    for (const id of new Set(Object.values(node.input_ports).flat())) {
      expect(screen.getAllByText(id).length).toBeGreaterThan(0);
    }
    for (const record of [...node.output_records, ...node.file_state_records]) {
      expect(screen.getAllByText(JSON.stringify(record, null, 2), { exact: true, normalizer: value => value }).length).toBeGreaterThan(0);
    }
  });

  it('discloses the limits of recorded prompt context when the user opens it', async () => {
    renderCard();
    await expandTask();
    expect(screen.queryByText(/The exact historical prompt text was not retained/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'View prompt context' }));
    expect(screen.getByText(/The exact historical prompt text was not retained/)).toBeInTheDocument();
    expect(proof.responses['/node'].prompt_summary).not.toBeNull();
    expect(screen.getByText(JSON.stringify(proof.responses['/node'].prompt_summary, null, 2), { exact: true, normalizer: value => value })).toBeInTheDocument();
  });

  it('marks bounded node evidence partial while retaining available execution facts', async () => {
    renderCard({ ...proof.responses['/node'], truncated: true });
    await expandTask();
    expect(screen.getByRole('status')).toHaveTextContent('Execution evidence is partial');
    expect(screen.getByRole('heading', { name: 'Recorded node usage' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Accepted outputs' })).toBeInTheDocument();
  });

  it('reports absent usage explicitly instead of inventing a model or zero metrics', async () => {
    renderCard({ ...proof.responses['/node'], usage_summary: {} });
    await expandTask();
    expect(screen.getByText('No model usage has been recorded for this node.')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Recorded node usage' })).not.toBeInTheDocument();
    expect(screen.queryByText('0 input and output tokens')).not.toBeInTheDocument();
  });

  it('keeps missing prompt, output and file evidence explicitly unavailable', async () => {
    renderCard({ ...proof.responses['/node'], prompt_summary: null, output_records: [], file_state_records: [] });
    await expandTask();
    expect(screen.getByText('No accepted outputs in this view.')).toBeInTheDocument();
    expect(screen.getByText('File evidence is unavailable for this execution.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'View prompt context' }));
    expect(screen.getByRole('status')).toHaveTextContent('Prompt context unavailable.');
  });
});
