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

function renderDialog(run: RunResponse, agents: ReturnType<typeof useApi.useAgentRunners>['data'] = []) {
  const mutateAsync = vi.fn().mockResolvedValue(run);
  vi.spyOn(useApi, 'useAgentRunners').mockReturnValue({ data: agents, isLoading: false } as ReturnType<typeof useApi.useAgentRunners>);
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

  it('requires an operator-selected replacement for a retired runner', async () => {
    const run = {
      ...pausedRun('legacy'),
      agent_runner_type: 'retired',
      agent_runner_type_display: 'Retired runner',
    } as RunResponse;
    const mutateAsync = renderDialog(run, [{
      agent_runner_type: 'cli_subprocess',
      name: 'Codex CLI',
      title: 'Codex CLI',
      description: 'CLI runner',
      available: true,
      detail: 'Available locally',
      install_hint: '',
      config_schema: [],
      quota: null,
    }]);

    expect(screen.queryByRole('button', { name: 'Resume with Current Agent' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /Codex CLI/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Resume with New Agent' }));

    expect(mutateAsync).toHaveBeenCalledWith({
      runId: run.id,
      agentType: 'cli_subprocess',
      agentConfig: { command: 'Codex CLI' },
      resumeStrategy: 'continue',
    });
  });
});
