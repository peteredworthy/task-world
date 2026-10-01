import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ResumeDialog } from '../ResumeDialog';
import { RunCard } from '../../dashboard/RunCard';
import * as useApi from '../../../hooks/useApi';
import { buildResumeRunPayload } from '../../../hooks/useApi';
import type { RunResponse } from '../../../types';
import resumePayload from '../../../../../tests/fixtures/transition_resume_payload.json';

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
    available_actions: ['resume', 'cancel'],
    routine_id: 'routine',
    steps: [],
    current_step_index: 0,
    total_tokens_read: 0,
    total_tokens_write: 0,
    total_tokens_cache: 0,
    total_duration_ms: 0,
    agent_runner_config: {},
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
  it('opens from RunCard server readback and submits the explicit replacement payload', async () => {
    const run = {
      ...pausedRun('legacy'),
      agent_runner_type: 'retired',
      agent_runner_type_display: 'Retired runner',
      action_availability: { resume: { available: true, required_inputs: ['agent_runner'] } },
    } as RunResponse;
    const agents = [{
      agent_runner_type: 'cli_subprocess',
      name: 'codex',
      title: 'Codex CLI',
      description: 'CLI runner',
      available: true,
      detail: 'Available locally',
      install_hint: '',
      config_schema: [{
        name: 'model',
        field_type: 'string',
        required: false,
        default: 'replacement-model',
        description: 'Model override',
        options: null,
        allow_custom: true,
      }],
      quota: null,
    }];
    vi.spyOn(useApi, 'useAgentRunners').mockReturnValue({ data: agents, isLoading: false } as ReturnType<typeof useApi.useAgentRunners>);
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(run), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );

    function Flow() {
      const [open, setOpen] = useState(false);
      return <>
        <RunCard
          run={run}
          routineName="Routine"
          expanded={false}
          onToggle={() => undefined}
          onStart={() => undefined}
          onPause={() => undefined}
          onResume={() => setOpen(true)}
          onCancel={() => undefined}
          onDelete={() => undefined}
        />
        <ResumeDialog open={open} run={run} onClose={() => setOpen(false)} />
      </>;
    }

    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter><Flow /></MemoryRouter>
      </QueryClientProvider>,
    );
    await userEvent.click(screen.getByRole('button', { name: 'Resume' }));
    expect(screen.getByRole('dialog', { name: 'Resume Run' })).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /codex/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Resume with New Agent' }));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, request] = fetchMock.mock.calls[0];
    expect(request?.method).toBe('POST');
    expect(JSON.parse(String(request?.body))).toEqual(resumePayload);
  });

  it('serializes the selected runner, config, and strategy with backend field names', () => {
    expect(buildResumeRunPayload({
      agentType: resumePayload.agent_runner_type,
      agentConfig: resumePayload.agent_runner_config,
      resumeStrategy: resumePayload.resume_strategy,
    })).toEqual(resumePayload);
  });

  it('hides reset for a graph run and resumes without a reset strategy', async () => {
    const run = pausedRun('graph');
    const mutateAsync = renderDialog(run);

    expect(screen.queryByRole('button', { name: /Revert changes/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Resume with Current Agent' }));
    expect(mutateAsync).toHaveBeenCalledWith({ runId: run.id, resumeStrategy: undefined, confirmSkipClarifications: false });
  });

  it('offers reset for a legacy run and submits the selected strategy', async () => {
    const run = pausedRun('legacy');
    const mutateAsync = renderDialog(run);

    await userEvent.click(screen.getByRole('button', { name: /Revert changes/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Resume with Current Agent' }));
    expect(mutateAsync).toHaveBeenCalledWith({ runId: run.id, resumeStrategy: 'reset_worktree', confirmSkipClarifications: false });
  });

  it('requires an operator-selected replacement for a retired runner', async () => {
    const run = {
      ...pausedRun('legacy'),
      agent_runner_type: 'retired',
      agent_runner_type_display: 'Retired runner',
      action_availability: { resume: { available: true, required_inputs: ['agent_runner'] } },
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
      confirmSkipClarifications: false,
    });
  });
});
