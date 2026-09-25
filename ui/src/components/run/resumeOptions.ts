import type { RunResponse } from '../../types';

export function canResetWorktreeOnResume(
  run: Pick<RunResponse, 'execution_mode' | 'worktree_path'>,
): boolean {
  return run.execution_mode === 'legacy' && !!run.worktree_path;
}
