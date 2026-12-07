import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { GraphSemanticWorkspaceIssue } from '../../../types';
import { SemanticWorkspaceNotice } from '../SemanticWorkspaceNotice';

afterEach(cleanup);

const workspace: GraphSemanticWorkspaceIssue = {
  node_id: 'semantic-worker',
  execution_id: 'execution-1',
  lease_id: 'lease-1',
  lease_generation: 2,
  ownership_id: 'workspace-1',
  state: 'workspace_cleanup',
  workspace_root: '/tmp/workspace-1',
  checkout: '/tmp/workspace-1/snapshot',
  reason: 'Cleanup could not be confirmed.',
};

describe('SemanticWorkspaceNotice', () => {
  it('shows each unresolved agent workspace and keeps stale evidence visible', () => {
    const second = { ...workspace, ownership_id: 'workspace-2', checkout: '/tmp/workspace-2/snapshot' };
    const { rerender } = render(<SemanticWorkspaceNotice issues={[workspace, second]} status="complete" />);
    const notices = screen.getAllByRole('alert', { name: 'Agent workspace needs attention' });
    expect(notices).toHaveLength(2);
    expect(notices[0]).toHaveTextContent('Cleanup could not be confirmed');
    expect(notices[0]).toHaveTextContent('/tmp/workspace-1/snapshot');
    expect(notices[1]).toHaveTextContent('/tmp/workspace-2/snapshot');
    expect(notices[0]).not.toHaveTextContent('validation');
    expect(notices[0]).not.toHaveTextContent('processes have exited');

    rerender(<SemanticWorkspaceNotice issues={[workspace]} status="complete" isError />);
    expect(screen.getByRole('alert', { name: 'Last known agent workspace issue' }))
      .toHaveTextContent('could not be refreshed');
    rerender(<SemanticWorkspaceNotice issues={[]} status="complete" />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('does not present missing or truncated history as a clean workspace', () => {
    const { rerender } = render(<SemanticWorkspaceNotice issues={[]} isPending isFetching />);
    expect(screen.getByRole('status')).toHaveTextContent('Checking agent workspace status');
    rerender(<SemanticWorkspaceNotice issues={[]} isError />);
    expect(screen.getByRole('alert', { name: 'Agent workspace status is unavailable' }))
      .toHaveTextContent('could not be checked');
    rerender(<SemanticWorkspaceNotice issues={[]} status="partial" />);
    expect(screen.getByRole('alert', { name: 'Agent workspace status is incomplete' }))
      .toHaveTextContent('could not be fully checked');
    rerender(<SemanticWorkspaceNotice issues={[workspace]} status="partial" />);
    expect(screen.getByRole('alert', { name: 'Agent workspace needs attention' }))
      .toHaveTextContent(workspace.checkout);
    expect(screen.getByRole('alert', { name: 'Agent workspace status is incomplete' }))
      .toHaveTextContent('Other cleanup may require attention');
  });
});
