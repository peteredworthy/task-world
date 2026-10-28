import { Link } from 'react-router-dom';
import type { StepSummary, TaskSummary } from '../../types';
import { outcomeColor, outcomeLabel } from '../../lib/outcome';
import { CompactGradeRow } from '../CompactGradeRow';

export interface RunBoardProps {
  runId: string;
  steps: StepSummary[];
  currentStepIndex: number;
  onTaskClick?: (runId: string, task: TaskSummary) => void;
  suppressPendingActions?: boolean;
}
/* ---------- Task card for expanded view ---------- */

function TaskCard({
  runId,
  task,
  onClick,
  suppressPendingActions,
}: {
  runId: string;
  task: TaskSummary;
  onClick?: () => void;
  suppressPendingActions?: boolean;
}) {
  let bgClass = 'bg-bg-elevated/60 text-text-muted';
  if (task.status === 'completed') bgClass = 'bg-status-completed/10 text-status-completed';
  else if (task.status === 'building') bgClass = 'bg-status-active/10 text-status-active';
  else if (task.status === 'verifying') bgClass = 'bg-accent-purple/10 text-accent-purple';
  else if (task.status === 'recovering') bgClass = 'bg-amber-500/10 text-amber-600';
  else if (task.status === 'failed') bgClass = 'bg-status-failed/10 text-status-failed';
  else if (!suppressPendingActions && task.pending_action_type) bgClass = 'bg-yellow-100/60 text-yellow-800';

  return (
    <div
      className={
        'relative rounded px-2 py-1.5 text-[11px] font-medium ' + bgClass +
        (onClick ? ' cursor-pointer hover:ring-1 hover:ring-accent-purple/40 transition-shadow' : '')
      }
      title={task.title || task.config_id}
      onClick={onClick ? e => { e.stopPropagation(); onClick(); } : undefined}
      role={onClick ? 'button' : undefined}
      tabIndex={onClick ? 0 : undefined}
      onKeyDown={onClick ? e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.stopPropagation(); onClick(); } } : undefined}
    >
      <div className="flex items-center justify-between gap-1">
        <div className="flex items-center gap-1.5 truncate">
          {!suppressPendingActions && task.pending_action_type && (
            <svg className="h-3 w-3 shrink-0" fill="currentColor" viewBox="0 0 24 24">
              <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z"/>
            </svg>
          )}
          <span className="truncate">{task.title || task.config_id}</span>
        </div>
        {task.current_attempt > 1 && (
          <span className="text-text-muted font-mono text-[10px] shrink-0">
            x{task.current_attempt}
          </span>
        )}
      </div>
      {(task.graph_disposition || task.graph_state) && <p className="mt-1">{(task.graph_disposition || task.graph_state)?.replaceAll('_', ' ')}</p>}
      {task.graph_state && (task.graph_progress_available
        ? <p className="mt-1">Attempt {task.current_attempt}{task.max_attempts !== null ? ` of ${task.max_attempts}` : ' (retry limit unavailable)'}</p>
        : <p role="status" className="mt-1">Attempt progress unavailable.</p>)}
      {task.graph_state && ['needs_revision', 'blocked_environment', 'blocked_invalid_test'].includes(task.graph_state) && !task.graph_blockers?.length && <p role="status" className="mt-1 text-text-muted">Detailed blocker evidence unavailable.</p>}
      {task.graph_blockers?.map((reason, index) => <p key={index} className="mt-1 text-status-failed">{reason}</p>)}
      {task.available_actions && task.available_actions.length > 0 && <p className="mt-1 text-text-muted">Run actions: {task.available_actions.join(', ')}</p>}
      {task.grade_summary.length > 0 && (
        <div className="mt-1">
          <CompactGradeRow grades={task.grade_summary} />
        </div>
      )}
      {task.attempts_summary.length > 0 ? (
        <div className="mt-1 space-y-0.5">
          {task.attempts_summary.map(att => {
            let displayLabel: string | null = null;
            let displayColor: string = '';

            if (att.outcome) {
              displayLabel = outcomeLabel(att.outcome);
              displayColor = outcomeColor(att.outcome);
            } else {
              displayLabel = 'Outcome unavailable';
              displayColor = 'text-text-muted';
            }

            return (
              <div key={att.attempt_num} className="flex items-center gap-1.5 text-[10px]">
                <span className="text-text-muted font-mono">#{att.attempt_num}</span>
                <span className={'font-medium ' + displayColor}>
                  {displayLabel}
                </span>
              </div>
            );
          })}
        </div>
      ) : (
        <div className="text-[10px] text-text-muted mt-0.5 capitalize">
          {task.status === 'recovering' ? 'Recovering\u2026' : task.status}
        </div>
      )}
      {!suppressPendingActions && task.pending_action_type === 'clarification' && (
        <div className="mt-1.5">
          <Link
            to={`/runs/${runId}/history?action=clarification&task_id=${encodeURIComponent(task.id)}&step_id=${encodeURIComponent(task.step_id ?? '')}`}
            onClick={(event) => event.stopPropagation()}
            className="inline-flex items-center rounded border border-status-paused/40 bg-status-paused/10 px-2 py-0.5 text-[10px] font-semibold text-status-paused hover:bg-status-paused/20 transition-colors"
          >
            Answer Questions
          </Link>
        </div>
      )}

    </div>
  );
}

/* ---------- Step column for expanded view ---------- */

function StepColumn({ step, index, isCurrent, runId, onTaskClick, suppressPendingActions }: { step: StepSummary; index: number; isCurrent: boolean; runId: string; onTaskClick?: (runId: string, task: TaskSummary) => void; suppressPendingActions?: boolean }) {
  const completed = step.tasks.filter(t => t.status === 'completed').length;
  const total = step.tasks.length;
  const pct = total > 0 ? Math.round((completed / total) * 100) : 0;
  const hasFailed = step.tasks.some(t => t.status === 'failed');

  let badgeClass = 'bg-transparent border border-border-hover text-text-muted';
  if (hasFailed) badgeClass = 'bg-status-failed text-white';
  else if (step.completed) badgeClass = 'bg-accent-purple text-white';
  else if (isCurrent) badgeClass = 'bg-status-active text-white animate-pulse-glow';

  let barColor = 'bg-border-hover';
  if (hasFailed) barColor = 'bg-status-failed';
  else if (step.completed) barColor = 'bg-accent-purple';
  else if (isCurrent) barColor = 'bg-status-active';

  return (
    <div className="group flex-1 min-w-[140px] max-w-[240px]">
      {/* Step header */}
      <div className="flex items-center gap-2 mb-2">
        <div
          className={
            'relative flex items-center justify-center rounded font-mono text-[10px] font-bold leading-none w-7 h-[22px] group/stepbadge ' +
            badgeClass
          }
        >
          S{index + 1}
          <div className="absolute bottom-full left-1/2 -translate-x-1/2 mb-1 px-2 py-1 bg-bg-elevated border border-border rounded text-[10px] text-text-secondary whitespace-nowrap opacity-0 group-hover/stepbadge:opacity-100 pointer-events-none transition-opacity z-20">
            {step.title || step.config_id} ({completed}/{total})
          </div>
        </div>
        <span className="text-[11px] font-semibold uppercase tracking-wider text-text-secondary truncate">
          {step.title || step.config_id}
        </span>
      </div>

      {/* Progress bar */}
      <div className="h-1 rounded-full bg-bg-elevated mb-3 overflow-hidden" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
        <div
          className={'h-full rounded-full transition-all duration-300 ' + barColor}
          style={{ width: pct + '%' }}
        />
      </div>

      {/* Task cards */}
      <div className="space-y-1.5">
        {step.tasks.map(task => (
          <TaskCard
            key={task.task_region_id ?? JSON.stringify([task.step_id ?? step.id, task.id])}
            runId={runId}
            task={task}
            suppressPendingActions={suppressPendingActions}
            onClick={onTaskClick ? () => onTaskClick(runId, task) : undefined}
          />
        ))}
      </div>

    </div>
  );
}
export function RunBoard({ runId, steps, currentStepIndex, onTaskClick, suppressPendingActions }: RunBoardProps) {
  if (steps.length === 0) return null;

  return (
    <div className="px-4 py-4">
      <div className="flex gap-4 overflow-x-auto scrollbar-dark">
        {steps.map((step, index) => (
          <StepColumn
            key={step.id}
            step={step}
            index={index}
            isCurrent={index === currentStepIndex}
            runId={runId}
            onTaskClick={onTaskClick}
            suppressPendingActions={suppressPendingActions}
          />
        ))}
      </div>
    </div>
  );
}
