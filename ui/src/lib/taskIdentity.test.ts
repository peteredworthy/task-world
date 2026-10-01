import { describe, expect, it } from 'vitest';
import type { TaskSummary } from '../types';
import { selectGraphTask } from './taskIdentity';

function task(id: string, stepId: string, regionId?: string): TaskSummary {
  return {
    id, step_id: stepId, task_region_id: regionId, config_id: id, title: 'Task',
    status: 'pending', current_attempt: 0, max_attempts: 3, grade_summary: [],
    attempts_summary: [], pending_action_type: null, pending_clarification_count: 0,
    parent_task_id: null,
  };
}

describe('task ownership used by useTask', () => {
  it('selects formerly colliding slash pairs through their explicit owner and opaque region', () => {
    const steps = [
      { id: 'a/b', tasks: [task('c', 'a/b', '8d620119-c300-53ca-b164-9f7c19d2ae39')] },
      { id: 'a', tasks: [task('b/c', 'a', '41175804-855b-5bd5-956f-0a523bfbd756')] },
    ];
    expect(selectGraphTask(steps, 'c', 'a/b').taskRegionId).toBe(steps[0].tasks[0].task_region_id);
    expect(selectGraphTask(steps, 'b/c', 'a').taskRegionId).toBe(steps[1].tasks[0].task_region_id);
    expect(selectGraphTask(steps, 'b/c').stepId).toBe('a');
  });

  it('rejects ambiguous short keys and missing canonical region identity', () => {
    const steps = [
      { id: 'first', tasks: [task('same', 'first', 'opaque-one')] },
      { id: 'second', tasks: [task('same', 'second', 'opaque-two')] },
    ];
    expect(() => selectGraphTask(steps, 'same')).toThrow('ambiguous');
    expect(selectGraphTask(steps, 'same', 'second').taskRegionId).toBe('opaque-two');
    expect(() => selectGraphTask([{ id: 'first', tasks: [task('same', 'first')] }], 'same')).toThrow('unavailable');
  });
});
