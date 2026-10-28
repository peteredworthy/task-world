import { afterEach, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { CreateRunModal } from '../CreateRunModal';
import { CreateRunContext } from '../../../context/createRunContextValue';

afterEach(cleanup);

it('creates graph runs without offering a legacy execution choice', () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  queryClient.setQueryData(['repos'], { repos: [] });
  queryClient.setQueryData(['agent-runners'], []);
  queryClient.setQueryData(['globalConfig'], { default_execution_mode: 'graph' });
  queryClient.setQueryData(['routines', { includeArchived: false }], { routines: [] });
  render(
    <QueryClientProvider client={queryClient}>
      <CreateRunContext.Provider value={{ isOpen: true, open: () => {}, close: () => {}, preSelectedRoutine: null }}>
        <CreateRunModal open onClose={() => {}} />
      </CreateRunContext.Provider>
    </QueryClientProvider>,
  );
  expect(screen.getByRole('dialog')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /legacy/i })).not.toBeInTheDocument();
  expect(screen.queryByText('Carrier')).not.toBeInTheDocument();
});
