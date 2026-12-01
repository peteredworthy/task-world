import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TaskUnitExhaustedDialog } from '../TaskUnitExhaustedDialog';
import type { PendingAction } from '../../../types/clarifications';

const originalFetch = globalThis.fetch;

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

interface RecordedRequest {
  url: string;
  method: string;
  body: unknown;
}

function recordRequests(): RecordedRequest[] {
  const requests: RecordedRequest[] = [];
  globalThis.fetch = async (input, init) => {
    requests.push({
      url: String(input),
      method: init?.method ?? 'GET',
      body: init?.body ? JSON.parse(String(init.body)) : null,
    });
    return new Response(JSON.stringify({ resumed: false }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };
  return requests;
}

const action: PendingAction = {
  task_id: 'T-02',
  step_id: 'S-02',
  action_type: 'task_unit_exhausted',
  clarification_request: null,
  summary_artifact: null,
  approval_prompt: null,
  is_gate_approval: false,
  details: {
    unit_id: 'unit-2',
    title: 'Wire the garden animation',
    revision: 3,
    revision_budget: 3,
    current_candidate_id: 'candidate-s-02-t-02-3',
    findings: ['REQ-1 C: animation wiring missing', 'check lint failed: E501'],
    actions: ['extend', 'accept', 'cancel'],
  },
};

function renderDialog(onClose: () => void = () => undefined) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TaskUnitExhaustedDialog open={true} onClose={onClose} pendingAction={action} runId="run-1" />
    </QueryClientProvider>,
  );
}

describe('TaskUnitExhaustedDialog', () => {
  it('shows how many attempts were used and the latest findings', () => {
    renderDialog();

    expect(screen.getByRole('heading', { name: 'Task needs a decision' })).toBeInTheDocument();
    expect(screen.getByText(/used 3 of 3 attempts/)).toBeInTheDocument();
    expect(screen.getByText('REQ-1 C: animation wiring missing')).toBeInTheDocument();
    expect(screen.getByText('check lint failed: E501')).toBeInTheDocument();
  });

  it('extends the unit with the chosen attempts and guidance', async () => {
    const requests = recordRequests();
    let closed = false;
    renderDialog(() => {
      closed = true;
    });

    fireEvent.change(screen.getByLabelText('Guidance for the next attempts'), {
      target: { value: 'Wire the animation before styling.' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Extend by 2/ }));

    await waitFor(() => expect(closed).toBe(true));
    expect(requests).toEqual([
      {
        url: '/api/runs/run-1/graph/units/unit-2/resolution',
        method: 'POST',
        body: {
          action: 'extend',
          budget_extension: 2,
          guidance: 'Wire the animation before styling.',
        },
      },
    ]);
  });

  it('accepts the current candidate only after confirmation', async () => {
    const requests = recordRequests();
    renderDialog();

    fireEvent.change(screen.getByLabelText('Reason for accepting'), {
      target: { value: 'The lint rule does not apply here.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Accept candidate…' }));

    expect(screen.getByText('Accept the current candidate?')).toBeInTheDocument();
    expect(requests).toEqual([]);
    fireEvent.click(screen.getByRole('button', { name: 'Accept candidate' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].body).toEqual({
      action: 'accept',
      reason: 'The lint rule does not apply here.',
    });
  });

  it('cancels the run only after confirmation', async () => {
    const requests = recordRequests();
    renderDialog();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel run…' }));
    expect(screen.getByText('Cancel the run?')).toBeInTheDocument();
    expect(requests).toEqual([]);
    fireEvent.click(screen.getByRole('button', { name: 'Cancel run' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0]).toMatchObject({ url: '/api/runs/run-1/cancel', method: 'POST' });
  });
});
