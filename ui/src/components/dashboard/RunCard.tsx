import type { ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import type { RunResponse, TaskSummary } from '../../types';
import { formatRelativeTime, formatDuration, formatTokens } from '../../lib/format';
import { RunStatusBadge } from '../StatusBadge';
import { StepTimeline } from './StepTimeline';
import { RunBoard } from './RunBoard';
import { AgentRunnerIcon } from '../AgentRunnerIcon';

interface RunCardProps {
  run: RunResponse;
  routineName: string;
  expanded: boolean;
  onToggle: () => void;
  onStart: (id: string) => void;
  onPause: (id: string) => void;
  onResume: (id: string) => void;
  onCancel: (id: string) => void;
  onDelete: (id: string) => void;
  onTaskClick?: (runId: string, task: TaskSummary) => void;
  loading?: { start?: boolean; pause?: boolean; resume?: boolean; cancel?: boolean; delete?: boolean };
}

function canAct(run: RunResponse, action: 'start' | 'pause' | 'resume' | 'cancel'): boolean {
  if (run.available_actions) return run.available_actions.includes(action);
  return action === 'start' ? run.status === 'draft'
    : action === 'pause' ? run.status === 'active'
    : action === 'resume' ? run.status === 'paused'
    : run.status === 'active' || run.status === 'paused';
}

function resumeLabel(run: RunResponse): string {
  if (run.status === 'finalizing' || run.status === 'finalization_failed') return 'Retry finalization';
  if (run.status === 'failed') return 'Reopen run';
  return 'Resume';
}

/* ---------- Status icon (left side of collapsed row) ---------- */

function StatusIcon({ status }: { status: string }) {
  if (status === 'completed') {
    return (
      <svg
        className="h-4 w-4 text-status-completed shrink-0"
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
        strokeWidth={2.5}
        aria-hidden="true"
      >
        <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
      </svg>
    );
  }

  if (status === 'active' || status === 'finalizing') {
    return (
      <span
        className="inline-block h-2.5 w-2.5 rounded-full bg-status-active animate-pulse-dot shrink-0"
        aria-hidden="true"
      />
    );
  }

  if (status === 'stopping') {
    return (
      <span
        className="inline-block h-2.5 w-2.5 rounded-full bg-status-paused animate-pulse-dot shrink-0"
        aria-hidden="true"
      />
    );
  }

  if (status === 'paused') {
    return (
      <svg
        className="h-4 w-4 text-status-paused shrink-0"
        fill="currentColor"
        viewBox="0 0 24 24"
        aria-hidden="true"
      >
        <rect x="6" y="4" width="4" height="16" rx="1" />
        <rect x="14" y="4" width="4" height="16" rx="1" />
      </svg>
    );
  }

  if (status === 'failed' || status === 'cancelled' || status === 'finalization_failed' || status === 'blocked') {
    return (
      <svg
        className={`h-4 w-4 shrink-0 ${status === 'cancelled' ? 'text-text-muted' : 'text-status-failed'}`}
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
        strokeWidth={2.5}
        aria-hidden="true"
      >
        <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
      </svg>
    );
  }

  // draft or unknown
  return (
    <span
      className="inline-block h-2.5 w-2.5 rounded-full bg-status-pending shrink-0"
      aria-hidden="true"
    />
  );
}

/* ---------- Quick action buttons ---------- */

function QuickActions({
  run,
  onPause,
  onResume,
  onDelete,
  onApprove,
  loading,
}: {
  run: RunResponse;
  onPause: (id: string) => void;
  onResume: (id: string) => void;
  onDelete: (id: string) => void;
  onApprove?: () => void;
  loading?: RunCardProps['loading'];
}) {
  const btnBase =
    'px-3 py-1 text-[11px] font-semibold rounded border transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed';

  return (
    <div className="flex items-center gap-1.5">
      {canAct(run, 'pause') && (
        <button
          onClick={e => { e.stopPropagation(); onPause(run.id); }}
          disabled={loading?.pause}
          className={btnBase + ' border-status-paused/40 text-status-paused hover:bg-status-paused/15'}
          aria-label="Pause run"
        >
          {loading?.pause ? 'Pausing...' : 'Pause'}
        </button>
      )}
      {run.status === 'paused' && onApprove && (
        <button
          onClick={e => { e.stopPropagation(); onApprove(); }}
          className={btnBase + ' border-status-completed/40 text-status-completed hover:bg-status-completed/15'}
          aria-label="Approve step"
        >
          Approve
        </button>
      )}
      {canAct(run, 'resume') && (
        <button
          onClick={e => { e.stopPropagation(); onResume(run.id); }}
          disabled={loading?.resume}
          className={btnBase + ' border-accent-purple/40 text-accent-purple hover:bg-accent-purple/15'}
          aria-label={resumeLabel(run)}
        >
          {loading?.resume ? 'Resuming...' : resumeLabel(run)}
        </button>
      )}
      {(run.status === 'failed' || run.status === 'cancelled') && !canAct(run, 'resume') && (
        <button
          onClick={e => { e.stopPropagation(); onDelete(run.id); }}
          disabled={loading?.delete}
          className={btnBase + ' border-status-failed/40 text-status-failed hover:bg-status-failed/15'}
          aria-label="Delete run"
        >
          {loading?.delete ? 'Deleting...' : 'Delete'}
        </button>
      )}
    </div>
  );
}

/* ---------- Expanded footer action buttons ---------- */

function FooterActions({
  run,
  onStart,
  onPause,
  onResume,
  onCancel,
  onDelete,
  loading,
}: {
  run: RunResponse;
  onStart: (id: string) => void;
  onPause: (id: string) => void;
  onResume: (id: string) => void;
  onCancel: (id: string) => void;
  onDelete: (id: string) => void;
  loading?: RunCardProps['loading'];
}) {
  const btnBase =
    'px-3 py-1.5 text-[11px] font-semibold rounded border transition-colors disabled:opacity-50 disabled:cursor-not-allowed';

  return (
    <div className="flex items-center gap-1.5">
      {canAct(run, 'start') && (
        <>
          <button
            onClick={() => onStart(run.id)}
            disabled={loading?.start}
            className={btnBase + ' border-accent-purple/40 text-accent-purple hover:bg-accent-purple/15'}
            aria-label="Start run"
          >
            {loading?.start ? 'Starting...' : 'Start'}
          </button>
          <button
            onClick={() => onDelete(run.id)}
            disabled={loading?.delete}
            className={btnBase + ' border-status-failed/40 text-status-failed hover:bg-status-failed/15'}
            aria-label="Delete run"
          >
            {loading?.delete ? 'Deleting...' : 'Delete'}
          </button>
        </>
      )}
      {canAct(run, 'pause') && (
        <>
          <button
            onClick={() => onPause(run.id)}
            disabled={loading?.pause}
            className={btnBase + ' border-status-paused/40 text-status-paused hover:bg-status-paused/15'}
            aria-label="Pause run"
          >
            {loading?.pause ? 'Pausing...' : 'Pause'}
          </button>
          <button
            onClick={() => onCancel(run.id)}
            disabled={loading?.cancel}
            className={btnBase + ' border-status-failed/40 text-status-failed hover:bg-status-failed/15'}
            aria-label="Abort run"
          >
            {loading?.cancel ? 'Aborting...' : 'Abort Run'}
          </button>
        </>
      )}
      {canAct(run, 'resume') && (
        <>
          <button
            onClick={() => onResume(run.id)}
            disabled={loading?.resume}
            className={btnBase + ' border-accent-purple/40 text-accent-purple hover:bg-accent-purple/15'}
            aria-label={resumeLabel(run)}
          >
            {loading?.resume ? 'Resuming...' : resumeLabel(run)}
          </button>
        </>
      )}
      {canAct(run, 'cancel') && !canAct(run, 'pause') && (
        <>
          <button
            onClick={() => onCancel(run.id)}
            disabled={loading?.cancel}
            className={btnBase + ' border-status-failed/40 text-status-failed hover:bg-status-failed/15'}
            aria-label="Abort run"
          >
            {loading?.cancel ? 'Aborting...' : 'Abort Run'}
          </button>
        </>
      )}
      {(run.status === 'completed' || run.status === 'failed' || run.status === 'cancelled') && !canAct(run, 'resume') && (
        <button
          onClick={() => onDelete(run.id)}
          disabled={loading?.delete}
          className={btnBase + ' border-status-failed/40 text-status-failed hover:bg-status-failed/15'}
          aria-label="Delete run"
        >
          {loading?.delete ? 'Deleting...' : 'Delete'}
        </button>
      )}
    </div>
  );
}

/* ---------- Duration badge ---------- */

function DurationBadge({ ms }: { ms: number }) {
  if (ms === 0) return null;
  return (
    <span className="inline-flex items-center rounded bg-bg-elevated px-2 py-0.5 text-[11px] font-mono text-text-muted">
      {formatDuration(ms)}
    </span>
  );
}

function formatCost(run: RunResponse): string {
  if (run.estimated_cost_usd !== null) {
    return '$' + run.estimated_cost_usd.toFixed(2);
  }

  const inputCost = (run.total_tokens_read / 1_000_000) * 3;
  const outputCost = (run.total_tokens_write / 1_000_000) * 15;
  const total = inputCost + outputCost;

  if (total <= 0) return '--';
  if (total < 0.01) return '<$0.01';
  return '$' + total.toFixed(2);
}

function formatCostTitle(run: RunResponse): string {
  if (!run.token_usage_by_model || run.token_usage_by_model.length === 0) {
    const label = run.cost_disclaimer?.startsWith('Actual cost') ? 'Cost' : 'Est. Cost';
    return `${label}: ${formatCost(run)}`;
  }
  const lines = run.token_usage_by_model.map(
    (u) => `${u.model}: $${u.cost_usd.toFixed(2)}`,
  );
  lines.push(`Total: ${formatCost(run)}`);
  return lines.join('\n');
}

function MetaPill({
  label,
  value,
  title,
  icon,
}: {
  label: string;
  value: string;
  title?: string;
  icon?: ReactNode;
}) {
  return (
    <div
      className="flex min-w-0 items-center gap-2 rounded-md border border-border bg-bg-elevated/60 px-3 py-2"
      title={title ?? `${label}: ${value}`}
    >
      {icon}
      <div className="min-w-0">
        <div className="text-[10px] font-semibold uppercase tracking-[0.18em] text-text-muted">
          {label}
        </div>
        <div className="truncate font-mono text-[12px] text-text-secondary">
          {value}
        </div>
      </div>
    </div>
  );
}

function MetricPill({
  label,
  value,
  title,
}: {
  label: string;
  value: string;
  title?: string;
}) {
  return (
    <div
      className="rounded-md border border-accent-purple/20 bg-accent-purple/6 px-3 py-2 text-right"
      title={title ?? `${label}: ${value}`}
    >
      <div className="text-[10px] font-semibold uppercase tracking-[0.18em] text-text-muted">
        {label}
      </div>
      <div className="font-mono text-[13px] font-semibold text-text-primary">
        {value}
      </div>
    </div>
  );
}

/* ---------- Chevron toggle ---------- */

function ChevronToggle({ expanded }: { expanded: boolean }) {
  return (
    <svg
      className={'h-4 w-4 text-text-muted transition-transform duration-200 ' + (expanded ? 'rotate-90' : '')}
      fill="none"
      viewBox="0 0 24 24"
      stroke="currentColor"
      strokeWidth={2}
      aria-hidden="true"
    >
      <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
    </svg>
  );
}


/* ---------- Collapsed row ---------- */

function CollapsedRow(props: RunCardProps) {
  const { run, routineName, onToggle, loading } = props;
  const navigate = useNavigate();

  // Count pending human actions (task-level + step-gate approvals)
  const pendingActionsCount = run.steps
    .flatMap(step => step.tasks)
    .filter(task => task.pending_action_type !== null).length;
  // Skip completed steps to find the effective current step (mirrors backend get_pending_actions logic)
  let effectiveStepIdx = run.current_step_index;
  while (effectiveStepIdx < run.steps.length && run.steps[effectiveStepIdx].completed) {
    effectiveStepIdx++;
  }
  const currentStep = run.steps[effectiveStepIdx] ?? null;
  const hasCurrentStepApprovalPending =
    !!currentStep &&
    currentStep.has_approval_gate &&
    currentStep.approval_status === 'pending';
  const totalPendingActions = run.execution_mode === 'graph'
    ? (run.pending_action_count ?? 0)
    : pendingActionsCount + (hasCurrentStepApprovalPending ? 1 : 0);
  const clarificationTaskId = run.execution_mode === 'graph'
    ? (run.pending_action_type === 'clarification' ? run.pending_action_task_id ?? undefined : undefined)
    : currentStep?.tasks.find((task) => task.pending_action_type === 'clarification')?.id;
  const approvalTaskId = run.execution_mode === 'graph'
    ? (run.pending_action_type === 'approval' ? run.pending_action_task_id ?? undefined : undefined)
    : hasCurrentStepApprovalPending ? currentStep?.tasks[0]?.id : undefined;

  return (
    <div
      className="flex min-w-0 items-center gap-3 px-4 py-3 cursor-pointer"
      onClick={onToggle}
      role="button"
      tabIndex={0}
      aria-expanded={false}
      aria-label={`Expand run ${routineName}`}
      onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); } }}
    >
      <div className="flex min-w-0 flex-1 items-center gap-3 overflow-hidden">
        {/* Status icon */}
        <StatusIcon status={run.status} />

        {/* Status badge */}
        <RunStatusBadge status={run.status} />

        {/* Run name */}
        <span className="min-w-0 truncate text-sm font-semibold text-text-primary">
          {routineName}
        </span>

        {/* Meta line */}
        <div className="ml-1 flex min-w-0 items-center gap-2 overflow-hidden font-mono text-[11px] text-text-muted">
          <span className="truncate" title={run.id}>{run.id.slice(0, 8)}</span>
          {run.routine_id && (
            <>
              <span className="text-border-hover">|</span>
              <span className="truncate">{run.routine_id}</span>
            </>
          )}
          <span className="text-border-hover">|</span>
          <span className="truncate" title={run.repo_name}>{run.repo_name}</span>
          {run.agent_icon !== 'none' && (
            <>
              <span className="text-border-hover">|</span>
              <span className="flex items-center gap-1.5">
                <AgentRunnerIcon icon={run.agent_icon} className="h-3.5 w-3.5" />
                <span className="truncate">{run.agent_runner_type_display}</span>
              </span>
            </>
          )}
        </div>
      </div>

      <div className="ml-auto flex min-w-0 flex-1 items-center justify-end gap-2">
        {/* Step badges */}
        <div className="w-0 flex-1 overflow-x-auto scrollbar-dark">
          <StepTimeline
            runId={run.id}
            steps={run.steps}
            currentStepIndex={run.current_step_index}
            pendingCount={totalPendingActions}
            onPendingClick={() => {
              navigate(
                clarificationTaskId
                  ? `/runs/${run.id}/history?action=clarification&task_id=${clarificationTaskId}`
                  : approvalTaskId
                    ? `/runs/${run.id}/history?action=approval&task_id=${approvalTaskId}`
                  : `/runs/${run.id}/history`,
              );
            }}
          />
        </div>

        {/* Duration */}
        <DurationBadge ms={run.total_duration_ms} />

        {/* Quick actions */}
        <div className="shrink-0">
          <QuickActions
            run={run}
            onPause={props.onPause}
            onResume={props.onResume}
            onDelete={props.onDelete}
            onApprove={approvalTaskId ? () => navigate(`/runs/${run.id}/history?action=approval&task_id=${approvalTaskId}`) : undefined}
            loading={loading}
          />
        </div>

        {/* Chevron */}
        <div className="shrink-0">
          <ChevronToggle expanded={false} />
        </div>
      </div>
    </div>
  );
}

/* ---------- Expanded view ---------- */

function ExpandedView(props: RunCardProps) {
  const { run, routineName, onToggle, onTaskClick, loading } = props;
  const navigate = useNavigate();
  const totalTokens = run.total_tokens_read + run.total_tokens_write + run.total_tokens_cache;
  const sourceBranch = run.source_branch ?? run.repo_name;
  const startedLabel = run.started_at ? formatRelativeTime(run.started_at) : 'Not started';
  const costLabel =
    run.token_usage_by_model?.length > 0
      ? 'Cost'
      : run.cost_disclaimer?.startsWith('Actual cost')
        ? 'Cost'
        : 'Est. Cost';

  // Skip completed steps to find the effective current step (mirrors backend get_pending_actions logic)
  let effectiveExpandedStepIdx = run.current_step_index;
  while (effectiveExpandedStepIdx < run.steps.length && run.steps[effectiveExpandedStepIdx].completed) {
    effectiveExpandedStepIdx++;
  }
  const currentStep = run.steps[effectiveExpandedStepIdx] ?? null;
  const clarificationTaskId = run.execution_mode === 'graph'
    ? (run.pending_action_type === 'clarification' ? run.pending_action_task_id ?? undefined : undefined)
    : currentStep?.tasks.find((task) => task.pending_action_type === 'clarification')?.id;
  const hasCurrentStepApprovalPending =
    !!currentStep &&
    currentStep.has_approval_gate &&
    currentStep.approval_status === 'pending';
  const approvalTaskId = run.execution_mode === 'graph'
    ? (run.pending_action_type === 'approval' ? run.pending_action_task_id ?? undefined : undefined)
    : hasCurrentStepApprovalPending ? currentStep?.tasks[0]?.id : undefined;

  return (
    <div>
      {/* Header */}
      <div
        className="flex items-center gap-3 px-4 py-3 cursor-pointer border-b border-border"
        onClick={onToggle}
        role="button"
        tabIndex={0}
        aria-expanded={true}
        aria-label={`Collapse run ${routineName}`}
        onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); } }}
      >
        {/* Status icon */}
        <StatusIcon status={run.status} />

        {/* Status badge */}
        <RunStatusBadge status={run.status} />

        {/* Run name */}
        <span className="text-sm font-semibold text-text-primary truncate shrink-0">
          {routineName}
        </span>

        {/* Spacer */}
        <div className="flex-1" />

        {/* Duration */}
        <DurationBadge ms={run.total_duration_ms} />

        {/* Quick actions */}
        <QuickActions
          run={run}
          onPause={props.onPause}
          onResume={props.onResume}
          onDelete={props.onDelete}
          onApprove={approvalTaskId ? () => navigate(`/runs/${run.id}/history?action=approval&task_id=${approvalTaskId}`) : undefined}
          loading={loading}
        />

        {/* Chevron */}
        <ChevronToggle expanded={true} />
      </div>

      <div className="grid gap-3 border-b border-border px-4 py-3 lg:grid-cols-[minmax(0,1fr)_auto]">
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
          <MetaPill label="Run ID" value={run.id} title={`Run ID: ${run.id}`} />
          <MetaPill
            label="Source Branch"
            value={sourceBranch}
            title={`Source Branch: ${sourceBranch}`}
          />
          <MetaPill
            label="Agent Runner"
            value={run.agent_runner_type_display}
            title={`Agent Runner: ${run.agent_runner_type_display}`}
            icon={
              run.agent_icon !== 'none' ? <AgentRunnerIcon icon={run.agent_icon} className="h-4 w-4 shrink-0 text-text-muted" /> : undefined
            }
          />
          <MetaPill
            label="Started"
            value={startedLabel}
            title={`Started: ${startedLabel}`}
          />
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <MetricPill
            label="Total Tokens"
            value={formatTokens(totalTokens)}
            title={`Total Tokens: ${formatTokens(totalTokens)} (${totalTokens.toLocaleString()} total)`}
          />
          <MetricPill
            label={costLabel}
            value={formatCost(run)}
            title={formatCostTitle(run)}
          />
        </div>
      </div>

      {/* Step columns + Footer (animated) */}
      <div className="animate-slide-down">
      <RunBoard
        runId={run.id}
        steps={run.steps}
        currentStepIndex={run.current_step_index}
        onTaskClick={onTaskClick}
      />

      {/* Footer */}
      <div className="flex items-center justify-between px-4 py-3 border-t border-border">
        <div className="flex items-center gap-3">
          <Link
            to={`/runs/${run.id}/history`}
            className="text-[11px] font-semibold text-accent-purple hover:text-accent-purple/80 transition-colors"
          >
            LLM History
          </Link>
          <Link
            to={`/runs/${run.id}/changes`}
            className="text-[11px] font-semibold text-accent-purple hover:text-accent-purple/80 transition-colors"
          >
            View Changes
          </Link>
          {clarificationTaskId && (
            <Link
              to={`/runs/${run.id}/history?action=clarification&task_id=${clarificationTaskId}`}
              className="text-[11px] font-semibold text-status-paused hover:text-status-paused/80 transition-colors"
            >
              Answer Questions
            </Link>
          )}
          {!clarificationTaskId && approvalTaskId && (
            <Link
              to={`/runs/${run.id}/history?action=approval&task_id=${approvalTaskId}`}
              className="text-[11px] font-semibold text-status-paused hover:text-status-paused/80 transition-colors"
            >
              Review Approval
            </Link>
          )}
        </div>
        <FooterActions
          run={run}
          onStart={props.onStart}
          onPause={props.onPause}
          onResume={props.onResume}
          onCancel={props.onCancel}
          onDelete={props.onDelete}
          loading={loading}
        />
      </div>
      </div>
    </div>
  );
}

/* ---------- Main export ---------- */

export function RunCard(props: RunCardProps) {
  const { run, expanded } = props;

  const borderClass = run.status === 'active'
    ? 'border-status-active/30'
    : 'border-border hover:border-border-hover';

  return (
    <div
      className={
        'rounded-lg border bg-bg-card transition-colors ' +
        borderClass +
        (run.status === 'active' ? ' animate-pulse-glow' : '')
      }
    >
      {expanded ? <ExpandedView {...props} /> : <CollapsedRow {...props} />}
    </div>
  );
}
