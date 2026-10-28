import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { CreateRunProvider } from '../../src/context/CreateRunContext';
import { Dashboard } from '../../src/pages/Dashboard';
import { fleetUrl } from '../../src/api/client';
import runFixture from '../../src/components/dashboard/__tests__/fixtures/dynamic-run-summary.json';
import type { FleetParams, FleetResponse, RunResponse } from '../../src/types';

afterEach(cleanup);

const base: FleetResponse = {
  runs: [], total_count: 0, running_count: 3, fleet_count: 7,
  unknown_attention_count: 0, attention_complete: true, status_complete: true,
  limit: 50, offset: 0, has_more: false, generated_at: '2026-10-27T12:00:00Z',
};
function Location() {
  const location = useLocation();
  const navigate = useNavigate();
  return <><output data-testid="location">{location.search}</output><button onClick={() => navigate(-1)}>Browser back</button></>;
}
function renderDashboard(url: string, entries: Array<[FleetParams, FleetResponse]>) {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } } });
  client.setQueryData(['routines', undefined], { routines: [] });
  client.setQueryData(['repos'], { repos: [] });
  client.setQueryData(['agent-runners'], []);
  client.setQueryData(['globalConfig'], {});
  for (const [params, data] of entries) client.setQueryData(['runs', 'fleet', params], data);
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[url]}><CreateRunProvider><Dashboard /><Location /></CreateRunProvider></MemoryRouter></QueryClientProvider>);
}
const params: FleetParams = { limit: 50, offset: 0 };

describe('fleet dashboard', () => {
  it('restores combined URL filters and labels unknown attention instead of claiming no matches', () => {
    const filtered = { ...params, search: 'old', status: 'paused', repo_name: 'project', recent_hours: 24, needs_input: true };
    renderDashboard('/?search=old&status=paused&project=project&recency=24h&needs_input=true', [[filtered, { ...base, attention_complete: false, unknown_attention_count: 2 }]]);
    expect(screen.getByLabelText('Search runs')).toHaveValue('old');
    expect(screen.getByLabelText('Filter by status')).toHaveValue('paused');
    expect(screen.getByLabelText('Needs Input')).toBeChecked();
    expect(screen.getByText(/Decision status unavailable for 2 runs/)).toBeInTheDocument();
    expect(screen.getByText(/No confirmed matches/)).toBeInTheDocument();
    expect(screen.getByText(/Running across fleet: 3/)).toHaveTextContent('Confirmed matches: 0');
  });

  it('resets pagination without discarding the other filters', async () => {
    const user = userEvent.setup();
    const page = { ...params, status: 'paused', offset: 50 };
    const changed = { ...params, status: 'active' };
    renderDashboard('/?status=paused&offset=50', [[page, { ...base, runs: [], total_count: 51, offset: 50 }], [changed, base]]);
    await user.selectOptions(screen.getByLabelText('Filter by status'), 'active');
    expect(screen.getByTestId('location')).toHaveTextContent('?status=active');
  });

  it('serializes all interacting filters to the fleet endpoint', () => {
    const url = fleetUrl({ search: 'old run', status: 'paused', repo_name: 'project', recent_hours: 24, needs_input: true, limit: 50, offset: 50 });
    const [path, query] = url.split('?');
    expect(path).toBe('/api/runs/fleet');
    expect(Object.fromEntries(new URLSearchParams(query))).toEqual({ search: 'old run', status: 'paused', repo_name: 'project', recent_hours: '24', needs_input: 'true', limit: '50', offset: '50' });
  });

  it('reaches the next page and restores the prior URL with browser back', async () => {
    const user = userEvent.setup();
    const first = { ...params, status: 'paused' };
    const second = { ...first, offset: 50 };
    const run = runFixture as RunResponse;
    renderDashboard('/?status=paused', [[first, { ...base, runs: [run], total_count: 51, has_more: true }], [second, { ...base, runs: [run], total_count: 51, offset: 50 }]]);
    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByTestId('location')).toHaveTextContent('?status=paused&offset=50');
    expect(screen.getByText('Showing 51–51 of 51')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Browser back' }));
    expect(screen.getByTestId('location')).toHaveTextContent('?status=paused');
  });

  it('does not claim an empty match when run status is unavailable', () => {
    renderDashboard('/?status=paused', [[{ ...params, status: 'paused' }, { ...base, status_complete: false, running_count: null }]]);
    expect(screen.getByText(/Running across fleet: unavailable/)).toHaveTextContent('Confirmed matches: 0');
    expect(screen.getByText(/No confirmed matches/)).toBeInTheDocument();
    expect(screen.queryByText('No runs match these filters.')).not.toBeInTheDocument();
  });

  it('offers retry when results fail instead of claiming an empty fleet', async () => {
    renderDashboard('/', []);
    expect(await screen.findByRole('alert')).toHaveTextContent('Runs are unavailable');
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(screen.queryByText('No runs exist yet.')).not.toBeInTheDocument();
  });

  it('distinguishes no runs from no matches and offers clear filters', async () => {
    const user = userEvent.setup();
    const filtered = { ...params, search: 'absent' };
    renderDashboard('/?search=absent', [[filtered, base], [params, { ...base, fleet_count: 0, running_count: 0 }]]);
    expect(screen.getByText('No runs match these filters.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    expect(screen.getByText('No runs exist yet.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create a run' })).toBeInTheDocument();
  });
});

it('retains all characters from rapid search typing and restores browser history', async () => {
  const user = userEvent.setup();
  const first = { ...params, search: 'multiple-proof', needs_input: true };
  const second = { ...params, search: 'truncated-proof', needs_input: true };
  renderDashboard('/?search=multiple-proof&needs_input=true', [[first, base], [second, base]]);
  const search = screen.getByLabelText('Search runs');
  await user.clear(search);
  await user.type(search, 'truncated-proof');
  expect(search).toHaveValue('truncated-proof');
  await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('search=truncated-proof'));
  expect(screen.getByTestId('location')).toHaveTextContent('needs_input=true');
  await user.click(screen.getByRole('button', { name: 'Browser back' }));
  await waitFor(() => expect(search).toHaveValue('multiple-proof'));
  expect(screen.getByLabelText('Needs Input')).toBeChecked();
});
