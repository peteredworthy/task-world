import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeAll, expect, it } from 'vitest';
import { RunExecutionHistory } from '../RunTraceExplorer';
import { readGraphProof, type GraphReadbackProof } from '../../../../tests/graphReadbackProof';

let proof: GraphReadbackProof;
beforeAll(async () => { proof = await readGraphProof(); }, 30000);

afterEach(cleanup);

it('renders actual completed graph API executions and current node evidence', async () => {
  expect(proof.completed).toBe(true);
  expect(proof.model_transport_used).toBe(false);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const node = proof.responses['/node'];
  client.setQueryData(['graphNodeDetail', proof.responses['/trace'].run_id, node.node_id, 'full'], node);
  render(<QueryClientProvider client={client}><RunExecutionHistory pages={[proof.responses['/trace']]} /></QueryClientProvider>);
  expect(screen.getByRole('heading', { name: 'Graph execution history' })).toBeInTheDocument();
  expect(screen.getAllByText('Task 1')).toHaveLength(2);
  expect(screen.getAllByText('finalized_accepted')).toHaveLength(2);
  expect(screen.getAllByText(/13 input · 5 output/)).toHaveLength(2);
  expect(screen.getAllByText(/Recorded usage · unknown/)).toHaveLength(2);
  expect(screen.getByText(/2 recorded runner executions shown/)).toBeInTheDocument();
  expect(screen.queryByText(/No attempts/)).not.toBeInTheDocument();
  await userEvent.click(screen.getAllByRole('button', { name: 'View current node evidence' })[0]);
  expect(await screen.findByRole('heading', { name: 'Accepted outputs' })).toBeInTheDocument();
  expect(screen.getByRole('heading', { name: 'Recorded node usage' })).toBeInTheDocument();
  expect(screen.getByText(/Current node evidence may include other executions/)).toBeInTheDocument();
});

it('keeps both identities when rendering separately fetched bounded pages', () => {
  render(<RunExecutionHistory pages={[proof.responses['/trace?limit=1'], proof.responses['/trace-second-page']]} />);
  expect(screen.getAllByRole('listitem')).toHaveLength(2);
  for (const execution of proof.responses['/trace'].executions) {
    expect(screen.getByText(execution.execution_id)).toBeInTheDocument();
  }
});

it('distinguishes unavailable graph history from an empty available history', () => {
  const page = proof.responses['/trace'];
  const view = render(<RunExecutionHistory pages={[{ ...page, executions: [], availability: 'unavailable', unavailable_reason: 'Canonical graph history unavailable.' }]} />);
  expect(screen.getByRole('status')).toHaveTextContent('Canonical graph history unavailable.');
  expect(screen.queryByText(/No graph runner executions/)).not.toBeInTheDocument();
  view.rerender(<RunExecutionHistory pages={[{ ...page, executions: [] }]} />);
  expect(screen.getByRole('status')).toHaveTextContent('No graph runner executions have been recorded.');
});
