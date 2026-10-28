import type { StepSummary } from '../../types';
import { getStepState, stepBadgeClasses } from '../../lib/stepTimelineUtils';

interface StepTimelineProps {
  steps: StepSummary[];
  summaryAvailable?: boolean;
  currentStepIndex: number;
  pendingCount?: number;
  suppressPendingBadges?: boolean;
  onPendingClick?: (step: StepSummary) => void;
}

export function StepTimeline({
  steps,
  summaryAvailable = true,
  currentStepIndex,
  suppressPendingBadges = false,
  onPendingClick,
}: StepTimelineProps) {
  if (!summaryAvailable) return <p role="status" className="text-xs text-text-muted">Progress unavailable — waiting for graph readback</p>;
  if (steps.length === 0) return null;

  return (
    <>
      <div className="flex items-center gap-1 flex-wrap" role="group" aria-label="Step progress">
        {steps.map((step, i) => {
          const total = step.tasks.length;
          const completed = step.tasks.filter(t => t.status === 'completed').length;
          const state = getStepState(step, i === currentStepIndex);
          const pendingCount = step.pending_action_count ?? (
            step.tasks.reduce((count, task) => count + (task.pending_clarification_count ?? (task.pending_action_type ? 1 : 0)), 0)
            + (step.has_approval_gate && step.approval_status === 'pending' && !step.completed ? 1 : 0)
          );
          const showPending = !suppressPendingBadges && pendingCount > 0;
          const isSkipped = step.skipped;
          const isPendingConditional = !step.completed && !isSkipped && step.condition?.when;
          const hasRepeatFor = step.condition?.repeat_for;

          return (
            <div key={step.id} className="flex flex-col items-center gap-1">
              <div className="flex items-center gap-1">
                <div
                  className={
                    'relative flex items-center justify-center rounded font-mono text-[10px] font-bold leading-none ' +
                    'w-7 h-[22px] group/steptip ' +
                    stepBadgeClasses(state)
                  }
                  tabIndex={0}
                  role="img"
                  aria-label={`Step ${i + 1}: ${completed}/${total} tasks, ${state}`}
                >
                  {isSkipped ? 'Skipped' : `S${i + 1}`}
                  <div className="absolute bottom-full left-1/2 -translate-x-1/2 mb-1 px-2 py-1 bg-bg-elevated border border-border rounded text-[10px] text-text-secondary whitespace-nowrap opacity-0 group-hover/steptip:opacity-100 pointer-events-none transition-opacity z-20">
                    {isSkipped && step.skip_reason
                      ? `Step ${i + 1}: Skipped - ${step.skip_reason}`
                      : isPendingConditional && step.condition?.when
                        ? `Step ${i + 1}: Pending - when: ${step.condition.when}`
                        : `Step ${i + 1}: ${completed}/${total} tasks`}
                  </div>
                  {showPending && (
                    onPendingClick ? (
                      <button
                        type="button"
                        onClick={(event) => {
                          event.stopPropagation();
                          onPendingClick(step);
                        }}
                        className="absolute top-0.5 right-0.5 inline-flex min-w-3.5 h-3.5 items-center justify-center rounded-full bg-status-paused text-[8px] font-bold text-bg-primary px-0.5 hover:bg-status-paused/80 transition-colors"
                        aria-label={`${pendingCount} pending action${pendingCount === 1 ? '' : 's'} - open now`}
                        title={`${pendingCount} pending action${pendingCount === 1 ? '' : 's'}`}
                      >
                        {pendingCount}
                      </button>
                    ) : (
                      <span
                        className="absolute top-0.5 right-0.5 inline-flex min-w-3.5 h-3.5 items-center justify-center rounded-full bg-status-paused text-[8px] font-bold text-bg-primary px-0.5"
                        aria-label={`${pendingCount} pending action${pendingCount === 1 ? '' : 's'}`}
                        title={`${pendingCount} pending action${pendingCount === 1 ? '' : 's'}`}
                      >
                        {pendingCount}
                      </span>
                    )
                  )}
                </div>
              </div>
              {hasRepeatFor && step.condition && (
                <div className="text-[9px] text-text-muted italic max-w-xs text-center">
                  for {step.condition.repeat_for}
                </div>
              )}
            </div>
          );
        })}
      </div>

    </>
  );
}
