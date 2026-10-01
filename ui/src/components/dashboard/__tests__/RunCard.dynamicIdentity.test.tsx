import { afterEach, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RunCard } from '../RunCard';
import { RunBoard } from '../RunBoard';
import type { RunResponse } from '../../../types';
import capturedRun from './fixtures/dynamic-run-summary.json';

// Captured from the real ASGI API after canonical leased clarification writes;
// reproduced by astra-v8-dynamic-pending-probe.py in the review evidence.
const run = capturedRun as unknown as RunResponse;
const noop = () => {};
afterEach(cleanup);
function Location() { return <output data-testid="location">{useLocation().search}</output>; }

it('opens a generated task owner from the containing planner pending badge', async () => {
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
    <RunCard run={run} routineName="Plan" expanded={false} onToggle={noop}
      onStart={noop} onPause={noop} onResume={noop} onCancel={noop} onDelete={noop} />
    <Location />
  </MemoryRouter></QueryClientProvider>);
  await userEvent.click(screen.getByRole('button', { name: '2 pending actions - open now' }));
  expect(screen.getByTestId('location').textContent).toBe('?action=clarification&task_id=T-01&step_id=generated-a');
});

it('retains each generated task element when same-name tasks change display order', () => {
  const view = render(<MemoryRouter><RunBoard runId={run.id} steps={run.steps} currentStepIndex={0} /></MemoryRouter>);
  const links = screen.getAllByRole('link', { name: 'Answer Questions' });
  expect(links.map(link => link.getAttribute('href'))).toEqual([
    '/runs/dynamic-pending/history?action=clarification&task_id=T-01&step_id=generated-a',
    '/runs/dynamic-pending/history?action=clarification&task_id=T-01&step_id=generated-b',
  ]);
  const reordered = run.steps.map(step => ({ ...step, tasks: [...step.tasks].reverse() }));
  view.rerender(<MemoryRouter><RunBoard runId={run.id} steps={reordered} currentStepIndex={0} /></MemoryRouter>);
  const updated = screen.getAllByRole('link', { name: 'Answer Questions' });
  expect(updated[0]).toBe(links[1]);
  expect(updated[1]).toBe(links[0]);
});


it('shows unavailable retry limits without inventing a retry budget', () => {
  const steps = run.steps.map(step => ({ ...step, tasks: step.tasks.map(task => ({
    ...task, graph_progress_available: true, graph_state: 'in_progress', max_attempts: null,
  })) }));
  render(<MemoryRouter><RunBoard runId={run.id} steps={steps} currentStepIndex={0} /></MemoryRouter>);
  expect(screen.getAllByText('Attempt 1 (retry limit unavailable)')).toHaveLength(2);
  expect(screen.queryByText('Attempt 1 of 1')).toBeNull();
});
