import { afterEach, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RunDetail } from '../../src/components/dashboard/RunDetail';
import fixture from '../../src/components/dashboard/__tests__/fixtures/dynamic-run-summary.json';
import type { RunResponse } from '../../src/types';

afterEach(cleanup);

it.each([true, false])('explains a saved checkpoint and offers Resume when available (%s)', async (canResume) => {
  const step = fixture.steps.find(item => item.tasks.length > 0)!;
  const task = {
    ...step.tasks[0],
    title: 'Write Intent File',
    status: 'paused',
    pending_action_type: null,
    pending_clarification_count: 0,
  };
  const run: RunResponse = {
    ...(fixture as RunResponse),
    status: 'paused',
    pause_reason: 'task_builder_paused',
    available_actions: canResume ? ['resume', 'cancel'] : ['cancel'],
    pending_action_count: 0,
    pending_action_type: null,
    resume_confirmation_required: false,
    steps: [{ ...step, pending_action_count: 0, tasks: [task] } as RunResponse['steps'][number]],
  };
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
  client.setQueryData(['run', run.id], run);
  client.setQueryData(['pending-actions', run.id], { pendingActions: [], badgeCount: 0 });
  client.setQueryData(['activity', run.id, run.status], {
    run_id: run.id,
    has_more: false,
    events: [],
  });
  client.setQueryData(['agent-runners'], []);
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/runs/${run.id}/history`]}>
        <Routes><Route path="/runs/:runId/history" element={<RunDetail />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByRole('button', { name: 'Toggle details for task: Write Intent File' })).toHaveTextContent('paused');
  expect(screen.getByText('The builder saved its progress at this checkpoint.')).toBeInTheDocument();
  if (canResume) {
    await userEvent.click(screen.getByRole('button', { name: 'Resume from checkpoint' }));
    expect(screen.getByRole('dialog', { name: 'Resume Run' })).toBeInTheDocument();
  } else {
    expect(screen.queryByRole('button', { name: 'Resume from checkpoint' })).not.toBeInTheDocument();
  }
});
