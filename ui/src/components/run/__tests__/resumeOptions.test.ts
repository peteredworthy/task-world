import { describe, expect, it } from 'vitest';
import { canResetWorktreeOnResume } from '../resumeOptions';

describe('resume worktree options', () => {
  it('offers reset only to a legacy run with a checkout', () => {
    expect(canResetWorktreeOnResume({ execution_mode: 'legacy', worktree_path: '/tmp/run' })).toBe(true);
    expect(canResetWorktreeOnResume({ execution_mode: 'graph', worktree_path: '/tmp/run' })).toBe(false);
    expect(canResetWorktreeOnResume({ execution_mode: 'legacy', worktree_path: null })).toBe(false);
  });
});
