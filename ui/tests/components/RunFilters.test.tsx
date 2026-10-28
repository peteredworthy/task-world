import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, cleanup, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { RunFilters } from '../../src/components/dashboard/RunFilters';

afterEach(cleanup);

const noop = () => {};
const defaultProps = {
  statusFilter: '', onStatusChange: noop,
  projectFilter: '', onProjectChange: noop,
  recencyFilter: '', onRecencyChange: noop,
  needsInput: false, onNeedsInputChange: noop,
};

describe('RunFilters', () => {
  it('offers every status independently of Needs Input', async () => {
    const user = userEvent.setup();
    const statusChanges: string[] = [];
    const attentionChanges: boolean[] = [];
    render(<RunFilters {...defaultProps} onStatusChange={value => statusChanges.push(value)} onNeedsInputChange={value => attentionChanges.push(value)} />);
    const status = screen.getByRole('combobox', { name: 'Filter by status' });
    expect(within(status).getAllByRole('option').map(option => option.textContent)).toEqual([
      'All statuses', 'Draft', 'Active', 'Stopping', 'Paused', 'Finalizing', 'Finalization Failed', 'Blocked', 'Completed', 'Failed', 'Cancelled',
    ]);
    await user.selectOptions(status, 'paused');
    await user.click(screen.getByRole('checkbox', { name: 'Needs Input' }));
    expect(statusChanges).toEqual(['paused']);
    expect(attentionChanges).toEqual([true]);
  });

  it('labels all recency options by last updated time and reports the selected value', async () => {
    const user = userEvent.setup();
    const changes: string[] = [];
    render(<RunFilters {...defaultProps} onRecencyChange={value => changes.push(value)} />);
    const recency = screen.getByRole('combobox', { name: 'Filter by recency' });
    expect(within(recency).getAllByRole('option').map(option => option.textContent)).toEqual([
      'Updated: all time', 'Updated: last hour', 'Updated: last 4 hours', 'Updated: last 24 hours', 'Updated: last week',
    ]);
    await user.selectOptions(recency, '1h');
    expect(changes).toEqual(['1h']);
  });

  it('reports project text changes', async () => {
    const changes: string[] = [];
    render(<RunFilters {...defaultProps} onProjectChange={value => changes.push(value)} />);
    await userEvent.type(screen.getByRole('textbox', { name: 'Filter by project' }), 'x');
    expect(changes).toEqual(['x']);
  });
});
