import { useState } from 'react';
import { GraphTaskDetails, GraphNodeDetails } from './GraphTaskDetails';
import { useGraphNodeDetail } from '../../hooks/useApi';
import { TaskStatusBadge } from '../StatusBadge';
import { gradeColor } from '../../lib/status';
import type { TaskStatus } from '../../types';
import type { ActivityEvent, GradeSummaryItem, AttemptOutcome } from '../../types';

interface TaskDetailCardProps {
  taskId: string;
  stepId?: string;
  taskTitle: string;
  stepTitle: string;
  graphTaskState?: string | null;
  graphNodeId?: string | null;
  onOpenGraphNode?: (nodeId: string) => void;
  onResume?: () => void;
  status: string;
  events: ActivityEvent[];
  gradeSummary: GradeSummaryItem[];
  attemptsSummary: AttemptOutcome[];
  runId: string;
  /** All tasks in the same step, used to find fan-out children */
  stepTasks?: import('../../types').TaskSummary[];
}


export function TaskDetailCard({ taskId, stepId, taskTitle, stepTitle, graphNodeId, graphTaskState, onOpenGraphNode, onResume, status, events, gradeSummary, attemptsSummary, runId }: TaskDetailCardProps) {
  const [expanded, setExpanded] = useState(false);
  const node = useGraphNodeDetail(expanded && graphNodeId ? runId : undefined, expanded && graphNodeId ? graphNodeId : undefined, 'full');
  const attemptCount = Math.max(0, ...attemptsSummary.map(attempt => attempt.attempt_num));
  return <div className="rounded-lg border border-border bg-bg-card overflow-hidden">
    <div className="flex items-center gap-2 px-3 py-2.5">
      <button type="button" className="flex-1 text-left flex items-center gap-2" aria-expanded={expanded} aria-label={'Toggle details for task: ' + taskTitle} onClick={() => setExpanded(!expanded)}>
        <svg className="h-3 w-3" viewBox="0 0 16 16" aria-hidden="true"><path d={expanded ? 'M3 6l5 5 5-5' : 'M6 3l5 5-5 5'} fill="none" stroke="currentColor" /></svg>
        <span>{taskTitle}</span><span className="text-xs text-text-muted">{stepTitle}</span>
        <TaskStatusBadge status={status as TaskStatus} />
        {attemptCount > 1 && <span className="text-xs">x{attemptCount}</span>}
        {gradeSummary.filter(grade => grade.grade && grade.grade !== '-').map((grade, index) => <span key={index} title={`${grade.priority}: ${grade.grade}`} className={gradeColor(grade.grade!)}>{grade.grade}</span>)}
      </button>
      {graphTaskState && <button type="button" className="text-xs text-accent-purple" onClick={() => graphNodeId && onOpenGraphNode?.(graphNodeId)}>graph: {graphTaskState}</button>}
    </div>
    {status === 'paused' && (
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border bg-status-paused/5 px-3 py-2.5">
        <p className="text-sm text-text-secondary">The builder saved its progress at this checkpoint.</p>
        {onResume && (
          <button
            type="button"
            onClick={onResume}
            className="rounded-md bg-accent-purple px-3 py-1.5 text-xs font-medium text-white hover:bg-accent-purple/80"
          >
            Resume from checkpoint
          </button>
        )}
      </div>
    )}
    {expanded && <div className="px-3 py-3 space-y-4">
      {graphNodeId ? (node.isLoading ? <p role="status">Loading execution…</p> : node.error ? <p role="alert">{node.error.message}</p> : node.data ? <GraphNodeDetails node={node.data} /> : <p role="status">Execution unavailable.</p>) : <GraphTaskDetails runId={runId} taskId={taskId} stepId={stepId} />}
      <section><h4 className="font-semibold">Activity</h4>{events.length ? events.map(event => <div key={event.id} className="text-xs whitespace-pre-wrap"><span className="text-text-muted">{event.event_type.replace(/_/g, ' ')}</span>{Array.isArray(event.payload.lines) ? <pre className="whitespace-pre-wrap">{event.payload.lines.filter((line): line is string => typeof line === 'string').join('\n')}</pre> : null}</div>) : <p className="text-text-muted text-xs">No task activity retained in this view.</p>}</section>
    </div>}
  </div>;
}
