import { afterEach, expect, it } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RunDetail } from '../../src/components/dashboard/RunDetail';
import fixture from '../../src/components/dashboard/__tests__/fixtures/dynamic-run-summary.json';
import type { PendingAction } from '../../src/types';

afterEach(cleanup);

it.each([true, false])('does not reopen URL-selected clarification while pending readback is stale (list ready: %s)', async (listReady) => {
  const action: PendingAction = {
    task_id: 'T-01', step_id: 'generated-a', action_type: 'clarification', summary_artifact: null,
    approval_prompt: null, is_gate_approval: false,
    clarification_request: {
      id: 'request-1', run_id: fixture.id, task_id: 'T-01', step_id: 'generated-a', attempt_num: 1,
      created_at: '2026-10-27T12:00:00Z', responded_at: null,
      questions: [{ id: 'question-1', question: 'Choose a path', context: '', options: ['First'], question_type: 'single_select', allow_other: false, required: true }],
    },
  };
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } } });
  client.setQueryData(['run', fixture.id], fixture);
  client.setQueryData(['pending-actions', fixture.id], { pendingActions: listReady ? [action] : [], badgeCount: listReady ? 1 : 0 });
  client.setQueryData(['pending-clarification', fixture.id, 'generated-a', 'T-01'], action.clarification_request);
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[`/runs/${fixture.id}/history?action=clarification&task_id=T-01&step_id=generated-a`]}><Routes><Route path="/runs/:runId/history" element={<RunDetail />} /></Routes></MemoryRouter></QueryClientProvider>);
  expect(await screen.findByRole('dialog', { name: 'Clarification Required' })).toBeInTheDocument();
  if (!listReady) act(() => client.setQueryData(['pending-actions', fixture.id], { pendingActions: [action], badgeCount: 1 }));
  await userEvent.click(screen.getByRole('button', { name: 'Close' }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Clarification Required' })).not.toBeInTheDocument());
  await userEvent.click(screen.getByRole('button', { name: 'Answer Questions →' }));
  expect(screen.getByRole('dialog', { name: 'Clarification Required' })).toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Close' }));
  const nextAction = { ...action, clarification_request: { ...action.clarification_request!, id: 'request-2' } };
  act(() => client.setQueryData(['pending-actions', fixture.id], { pendingActions: [nextAction], badgeCount: 1 }));
  expect(await screen.findByRole('dialog', { name: 'Clarification Required' })).toBeInTheDocument();
});
