import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ResumeDialog } from '../ResumeDialog';
import * as useApi from '../../../hooks/useApi';
import type { RunResponse } from '../../../types';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function pausedRun(executionMode: 'graph' | 'legacy'): RunResponse {
  return {
    id: `${executionMode}-run`,
    status: 'paused',
    execution_mode: executionMode,
    worktree_path: '/tmp/run-worktree',
    agent_runner_type: 'cli_subprocess',
    agent_runner_type_display: 'CLI subprocess',
    agent_icon: 'terminal',
  } as RunResponse;
}

function renderDialog(run: RunResponse) {
  const mutateAsync = vi.fn().mockResolvedValue(run);
  vi.spyOn(useApi, 'useAgentRunners').mockReturnValue({ data: [], isLoading: false } as ReturnType<typeof useApi.useAgentRunners>);
  vi.spyOn(useApi, 'useResumeRun').mockReturnValue({
    mutateAsync,
    isPending: false,
    isError: false,
  } as unknown as ReturnType<typeof useApi.useResumeRun>);
  render(<ResumeDialog open run={run} onClose={() => undefined} />);
  return mutateAsync;
}

describe('ResumeDialog worktree strategy', () => {
  it('hides reset for a graph run and resumes without a reset strategy', async () => {
    const run = pausedRun('graph');
    const mutateAsync = renderDialog(run);

    expect(screen.queryByRole('button', { name: /Revert changes/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Resume with Current Agent' }));
    expect(mutateAsync).toHaveBeenCalledWith({ runId: run.id, resumeStrategy: undefined });
  });

  it('offers reset for a legacy run and submits the selected strategy', async () => {
    const run = pausedRun('legacy');
    const mutateAsync = renderDialog(run);

    await userEvent.click(screen.getByRole('button', { name: /Revert changes/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Resume with Current Agent' }));
    expect(mutateAsync).toHaveBeenCalledWith({ runId: run.id, resumeStrategy: 'reset_worktree' });
  });
});
