import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RunCard } from '../RunCard';
import type { RunResponse } from '../../../types';

afterEach(cleanup);

function renderGraphCard(status: RunResponse['status'], availableActions?: string[]) {
  const run = {
    id: 'graph-run',
    repo_name: 'repo',
    routine_id: 'routine',
    execution_mode: 'graph',
    status,
    available_actions: availableActions,
    steps: [],
    current_step_index: 0,
  } as unknown as RunResponse;
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RunCard
        run={run}
        routineName="Graph run"
        expanded={false}
        onToggle={vi.fn()}
        onStart={vi.fn()}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onCancel={vi.fn()}
        onDelete={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('graph lifecycle card controls', () => {
  it('offers finalization retry without presenting a completed run', () => {
    renderGraphCard('finalization_failed', ['resume']);
    expect(screen.getByRole('button', { name: 'Retry finalization' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Delete run' })).toBeNull();
  });

  it('offers operator reopen for failed graph state', () => {
    renderGraphCard('failed', ['resume']);
    expect(screen.getByRole('button', { name: 'Reopen run' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Delete run' })).toBeNull();
  });

  it('offers no lifecycle action while a stop is pending', () => {
    renderGraphCard('stopping', []);
    expect(screen.queryByRole('button', { name: 'Pause run' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Resume run' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Abort run' })).toBeNull();
  });

  it('does not invent lifecycle actions when the server omits availability', () => {
    renderGraphCard('active');
    expect(screen.queryByRole('button', { name: 'Pause run' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Abort run' })).toBeNull();
  });
});
