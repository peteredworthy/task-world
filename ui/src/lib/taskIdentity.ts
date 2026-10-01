import type { StepSummary } from '../types';

/** Resolve the declared owner first; graph regions are opaque backend identities. */
export function selectGraphTask(
  steps: Pick<StepSummary, 'id' | 'tasks'>[],
  taskId: string | undefined,
  stepId?: string,
) {
  const tasks = steps.flatMap(step => step.tasks.map(task => ({
    task, stepId: task.step_id ?? step.id,
  }))).filter(owner => owner.task.id === taskId && (!stepId || owner.stepId === stepId));
  if (tasks.length > 1) throw new Error('Task identity is ambiguous. Select its step.');
  const owner = tasks[0];
  if (!owner?.task.task_region_id) throw new Error('Task graph identity is unavailable. Retry task detail.');
  return { ...owner, taskRegionId: owner.task.task_region_id };
}
