import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { GraphGateCleanupIssue } from '../../../types';
import { GateCleanupNotice } from '../GateCleanupNotice';

afterEach(cleanup);

describe('GateCleanupNotice', () => {
  it('shows loading and an unavailable status instead of a silent complete result', () => {
    const { rerender } = render(<GateCleanupNotice issue={null} isPending isFetching />);
    expect(screen.getByRole('status')).toHaveTextContent('Checking validation status');

    rerender(<GateCleanupNotice issue={null} isError />);
    expect(screen.getByRole('alert', { name: 'Validation status is unavailable' }))
      .toHaveTextContent('could not be checked');

    rerender(<GateCleanupNotice issue={null} />);
    expect(screen.getByRole('alert', { name: 'Validation status is unavailable' }))
      .toHaveTextContent('could not be checked');

    rerender(<GateCleanupNotice issue={null} status="complete" />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('does not treat cached healthy data as current during a refresh or after a failed refresh', () => {
    const { rerender } = render(<GateCleanupNotice issue={null} status="complete" />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    rerender(<GateCleanupNotice issue={null} status="complete" isFetching />);
    expect(screen.getByRole('status')).toHaveTextContent('Checking validation status');

    rerender(<GateCleanupNotice issue={null} status="complete" isError />);
    expect(screen.getByRole('alert', { name: 'Validation status is unavailable' }))
      .toHaveTextContent('could not be checked');
  });

  it('keeps a known cleanup issue visible and identifies it as stale after refresh fails', () => {
    const issue: GraphGateCleanupIssue = {
      node_id: 'worker-1',
      execution_id: 'execution-1',
      phase: 'baseline',
      state: 'cleanup_denied',
      reason: 'Permission denied while stopping gate process group',
      process_group_id: 2468,
      checkout: '/tmp/gate/snapshot',
    };
    const { rerender } = render(<GateCleanupNotice issue={issue} status="complete" />);
    expect(screen.getByRole('alert', { name: 'Validation cleanup is waiting' }))
      .toHaveTextContent(issue.reason);

    rerender(<GateCleanupNotice issue={issue} status="complete" isFetching />);
    const refreshing = screen.getByRole('alert', { name: 'Last known validation cleanup issue' });
    expect(refreshing).toHaveTextContent(issue.reason);
    expect(refreshing).toHaveTextContent('Checking whether this last known issue has changed');

    rerender(<GateCleanupNotice issue={issue} status="complete" isError />);
    const notice = screen.getByRole('alert', { name: 'Last known validation cleanup issue' });
    expect(notice).toHaveTextContent(issue.reason);
    expect(notice).toHaveTextContent('last known issue');
    expect(notice).toHaveTextContent('could not be refreshed');
    expect(notice).not.toHaveTextContent('The run is waiting until they have exited');

    rerender(<GateCleanupNotice issue={null} status="complete" />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('makes incomplete gate history visible without claiming cleanup succeeded', () => {
    const { rerender } = render(<GateCleanupNotice issue={null} status="partial" />);
    expect(screen.getByRole('alert', { name: 'Validation status is incomplete' }))
      .toHaveTextContent('could not be fully checked');
    rerender(<GateCleanupNotice issue={null} status="complete" />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('shows current denial or blocked checkout and clears when settled', () => {
    const denial: GraphGateCleanupIssue = {
      node_id: 'worker-1',
      execution_id: 'execution-1',
      phase: 'baseline',
      state: 'cleanup_denied',
      reason: 'Permission denied while stopping gate process group',
      process_group_id: 2468,
      checkout: '/tmp/gate/snapshot',
    };
    const { rerender } = render(<GateCleanupNotice issue={denial} status="complete" />);
    const denialNotice = screen.getByRole('alert', { name: 'Validation cleanup is waiting' });
    expect(denialNotice).toHaveTextContent('baseline');
    expect(denialNotice).toHaveTextContent('Permission denied while stopping gate process group');
    expect(denialNotice).toHaveTextContent('2468');

    const blockedWorkspace: GraphGateCleanupIssue = {
      ...denial,
      state: 'workspace_preparing',
      reason: 'Temporary workspace preparation did not finish safely; Git or hook processes may still be running.',
      process_group_id: null,
    };
    rerender(<GateCleanupNotice issue={blockedWorkspace} status="complete" />);
    const workspaceNotice = screen.getByRole('alert', { name: 'Validation workspace is waiting' });
    expect(workspaceNotice).toHaveTextContent('/tmp/gate/snapshot');
    expect(workspaceNotice).toHaveTextContent('Git or hook processes may still be running');
    expect(screen.queryByRole('alert', { name: 'Validation cleanup is waiting' })).not.toBeInTheDocument();

    rerender(<GateCleanupNotice issue={null} status="complete" />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
