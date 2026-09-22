import { useState, type ReactNode } from 'react';
import { useTask, useTaskPrompt } from '../../hooks/useApi';
import { useClarificationHistory } from '../../hooks/useClarifications';
import { useForceAcceptTask } from '../../hooks/useApproval';
import { TaskStatusBadge } from '../StatusBadge';
import { Spinner } from '../Spinner';
import { LogsViewer } from './LogsViewer';
import { ChecklistTable } from './ChecklistTable';
import { ClarificationHistoryCard } from './ClarificationHistoryCard';
import { gradeColor } from '../../lib/status';
import { formatDuration, formatTokens, formatRelativeTime } from '../../lib/format';
import { outcomeColor, outcomeLabel } from '../../lib/outcome';
import {
  getMetric,
  getLatestAttemptContext,
  COLLAPSIBLE_BORDER_CLASS,
  COLLAPSIBLE_DIVIDER_CLASS,
} from './sharedUtils';
import { AutoVerifyResults } from './AutoVerifyResults';
import { AttemptBody, AttemptVerifierFeedback, PromptBlock } from './AttemptContent';
import {
  getAgentRunnerDisplayName,
  isScriptAttempt,
} from './taskDisplayShared';
import { FanOutChildHeader, FanOutChildMetadata, FanOutProgressSummary } from './FanOutContent';
import type { ActivityEvent, FanOutChildSummary, GradeSummaryItem, AttemptOutcome } from '../../types';
import type { TaskStatus, AttemptSchema, ChecklistItemSchema } from '../../types';

interface TaskDetailCardProps {
  taskId: string;
  taskTitle: string;
  stepTitle: string;
  graphTaskState?: string | null;
  graphNodeId?: string | null;
  onOpenGraphNode?: (nodeId: string) => void;
  status: string;
  events: ActivityEvent[];
  gradeSummary: GradeSummaryItem[];
  attemptsSummary: AttemptOutcome[];
  runId: string;
  /** All tasks in the same step, used to find fan-out children */
  stepTasks?: import('../../types').TaskSummary[];
}

function eventLabel(eventType: string, payload: Record<string, unknown>): string {
  switch (eventType) {
    case 'task_status_changed': {
      const oldS = payload.old_status as string | undefined;
      const newS = payload.new_status as string | undefined;
      if (oldS && newS) return `${oldS} \u2192 ${newS}`;
      return 'status changed';
    }
    case 'checklist_gate_evaluated':
      return payload.passed ? 'Gate passed' : 'Gate blocked';
    case 'grades_evaluated': {
      if (payload.passed) return 'Grades passed';
      const failing = payload.failing_items as string[] | undefined;
      if (failing && failing.length > 0) {
        return `Grades failed: ${failing.join('; ')}`;
      }
      return 'Grades failed';
    }
    case 'step_completed':
      return 'Step completed';
    case 'agent_error':
      return (payload.error_message as string) || 'Agent error';
    case 'agent_output': {
      const lines = payload.lines as string[] | undefined;
      if (lines && lines.length > 0) return lines.join('\n');
      return 'Agent output';
    }
    default:
      return eventType.replace(/_/g, ' ');
  }
}

function StatusIcon({ status }: { status: string }) {
  if (status === 'building' || status === 'verifying' || status === 'recovering' || status === 'fan_out_running') {
    return (
      <span
        className={
          'inline-block h-2.5 w-2.5 rounded-full shrink-0 animate-pulse-dot ' +
          (status === 'building' || status === 'fan_out_running' ? 'bg-status-active' : status === 'recovering' ? 'bg-amber-500' : 'bg-accent-purple')
        }
      />
    );
  }
  if (status === 'completed') {
    return (
      <svg className="h-4 w-4 text-status-completed shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2.5}>
        <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
      </svg>
    );
  }
  if (status === 'failed') {
    return (
      <svg className="h-4 w-4 text-status-failed shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2.5}>
        <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
      </svg>
    );
  }
  return <span className="inline-block h-2.5 w-2.5 rounded-full bg-status-pending shrink-0" />;
}

function CompactGradeBadges({ grades }: { grades: GradeSummaryItem[] }) {
  const withGrade = grades.filter(g => g.grade && g.grade !== '-');
  if (withGrade.length === 0) return null;

  return (
    <div className="flex items-center gap-0.5">
      {withGrade.map((g, i) => (
        <span
          key={i}
          className={'inline-flex w-5 h-5 items-center justify-center rounded text-[10px] font-bold ' + gradeColor(g.grade!)}
          title={`${g.priority}: ${g.grade}`}
        >
          {g.grade}
        </span>
      ))}
    </div>
  );
}

function DisclosureHeader({
  label,
  open,
  onToggle,
  meta,
  connected = false,
  actions,
  borderClass = COLLAPSIBLE_BORDER_CLASS,
}: {
  label: string;
  open: boolean;
  onToggle: () => void;
  meta?: string;
  connected?: boolean;
  actions?: ReactNode;
  borderClass?: string;
}) {
  const baseClass = connected
    ? `group w-full cursor-pointer border ${borderClass} bg-bg-card/60 px-2.5 py-1.5 text-left hover:bg-bg-hover/40 hover:border-border-hover transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/40 ` + (open ? 'rounded-t-md rounded-b-none border-b-0' : 'rounded-md')
    : `group w-full cursor-pointer rounded-md border ${borderClass} bg-bg-card/60 px-2.5 py-1.5 text-left hover:bg-bg-hover/40 hover:border-border-hover transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/40`;

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={onToggle}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onToggle();
        }
      }}
      aria-expanded={open}
      className={baseClass}
    >
      <div className="flex items-center gap-2">
        <span className="text-[11px] font-semibold text-text-secondary uppercase tracking-wide">
          {label}
        </span>
        {meta && (
          <span className="text-[10px] text-text-muted">{meta}</span>
        )}
        {actions && (
          <div
            className="ml-auto"
            onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => e.stopPropagation()}
          >
            {actions}
          </div>
        )}
        <svg
          className={'h-3.5 w-3.5 text-text-muted shrink-0 transition-transform ' + (actions ? 'ml-2 ' : 'ml-auto ') + (open ? 'rotate-90' : '')}
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
          strokeWidth={2}
        >
          <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
        </svg>
      </div>
    </div>
  );
}

/** A single attempt card with grades, prompts, and verifier feedback. */
function AttemptCard({
  att,
  checklist,
  isLatest,
  taskStatus,
  runId,
  taskId,
}: {
  att: AttemptSchema;
  checklist: ChecklistItemSchema[];
  isLatest: boolean;
  taskStatus: string;
  runId: string;
  taskId: string;
}) {
  const [open, setOpen] = useState(false);
  const [promptsOpen, setPromptsOpen] = useState(false);
  const [agentLogOpen, setAgentLogOpen] = useState(false);
  const [agentLogViewMode, setAgentLogViewMode] = useState<'structured' | 'raw'>('structured');
  const [agentLogCapabilities, setAgentLogCapabilities] = useState({ hasStructured: false, hasRaw: false });
  // Lazy-load the live prompt from the API only for the active attempt in a promptable state
  const isPromptable = taskStatus === 'building' || taskStatus === 'verifying';
  const needsApiPrompt = promptsOpen && isLatest && isPromptable && (!att.builder_prompt || !att.verifier_prompt);
  const { data: apiPrompt, isLoading: promptLoading } = useTaskPrompt(
    runId,
    needsApiPrompt ? taskId : undefined,
  );

  const isScript = isScriptAttempt(att);
  const durationMs = getMetric(att.metrics, 'duration_ms');
  const tokensRead = getMetric(att.metrics, 'tokens_read');
  const tokensWrite = getMetric(att.metrics, 'tokens_write');
  const totalTokens = tokensRead + tokensWrite;
  const hasAgentLogs = att.has_output || att.has_action_log;
  const hasPrompts = !isScript && Boolean(att.builder_prompt || att.verifier_prompt || att.outcome);
  const canSwitchAgentLogView = agentLogCapabilities.hasStructured && agentLogCapabilities.hasRaw;
  const hasBodyContent = Boolean(
    att.error
    || att.grade_snapshot.length > 0
    || (att.auto_verify_results && att.auto_verify_results.length > 0)
    || att.verifier_comment
    || hasAgentLogs
    || hasPrompts,
  );

  return (
    <div
      className={
        'rounded-md border overflow-hidden ' +
        (isLatest ? `bg-bg-elevated ${COLLAPSIBLE_BORDER_CLASS}` : `bg-bg-card ${COLLAPSIBLE_BORDER_CLASS}`)
      }
    >
      <button
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className="w-full text-left px-3 py-2.5 hover:bg-bg-hover/30 transition-colors"
      >
        <div className="flex items-start gap-2">
          <div className="flex-1 min-w-0">
            <div className="flex items-center justify-between mb-1">
              <span className="text-xs font-semibold text-text-primary">
                Attempt #{att.attempt_num}
              </span>
              {att.outcome ? (
                <span className={'text-[10px] font-semibold uppercase rounded px-1.5 py-0.5 bg-bg-card border border-border ' + outcomeColor(att.outcome)}>
                  {outcomeLabel(att.outcome)}
                </span>
              ) : !isLatest ? (
                <span className="text-[10px] font-semibold uppercase rounded px-1.5 py-0.5 bg-bg-card border border-border text-text-muted">
                  Interrupted
                </span>
              ) : null}
            </div>

            {(att.agent_runner_type || isScript) && (
              <div className="flex items-center gap-1.5 text-xs text-text-secondary mb-1.5">
                <span>{isScript ? 'Execution:' : 'Agent Runner:'}</span>
                <span className="font-medium text-text-primary">{isScript ? 'Script' : getAgentRunnerDisplayName(att)}</span>
                {att.agent_model && (
                  <>
                    <span className="text-text-muted">·</span>
                    <span className="text-text-muted">{att.agent_model}</span>
                  </>
                )}
                {totalTokens > 0 && (
                  <>
                    <span className="text-text-muted">·</span>
                    <span className="text-text-muted">{formatTokens(totalTokens)} tokens</span>
                  </>
                )}
              </div>
            )}

            <div className="flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-text-muted">
              {durationMs > 0 && <span>{formatDuration(durationMs)}</span>}
              {tokensRead > 0 && <span>{formatTokens(tokensRead)} read</span>}
              {tokensWrite > 0 && <span>{formatTokens(tokensWrite)} write</span>}
            </div>
          </div>
          <svg
            className={'h-4 w-4 text-text-muted shrink-0 mt-0.5 transition-transform ' + (open ? 'rotate-90' : '')}
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
            strokeWidth={2}
          >
            <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
          </svg>
        </div>
      </button>

      {open && hasBodyContent && (
        <div className={`border-t ${COLLAPSIBLE_DIVIDER_CLASS} p-3 space-y-3`}>
          <AttemptBody att={att} checklist={checklist} density="card">
            {/* Verifier feedback is hidden for script tasks in this shell. */}
            {!isScript && att.verifier_comment && (
              <AttemptVerifierFeedback comment={att.verifier_comment} density="card" />
            )}

          {/* Agent Logs / Script Output */}
          {hasAgentLogs && (
            <div>
              <DisclosureHeader
                label={isScript ? 'Script Output' : 'Agent Log'}
                open={agentLogOpen}
                onToggle={() => setAgentLogOpen(!agentLogOpen)}
                connected
                borderClass={COLLAPSIBLE_BORDER_CLASS}
                actions={canSwitchAgentLogView ? (
                  <div className="relative grid grid-cols-2 w-40 rounded-md border border-border bg-bg-card p-0.5">
                    <span
                      className={
                        'pointer-events-none absolute top-0.5 bottom-0.5 left-0.5 w-[calc(50%-2px)] rounded bg-bg-hover transition-transform duration-200 ease-out ' +
                        (agentLogViewMode === 'raw' ? 'translate-x-full' : 'translate-x-0')
                      }
                    />
                    <button
                      type="button"
                      onClick={() => setAgentLogViewMode('structured')}
                      className={'relative z-10 px-2 py-0.5 text-[10px] rounded transition-colors ' + (agentLogViewMode === 'structured' ? 'text-text-primary font-semibold' : 'text-text-muted hover:text-text-secondary')}
                    >
                      Structured
                    </button>
                    <button
                      type="button"
                      onClick={() => setAgentLogViewMode('raw')}
                      className={'relative z-10 px-2 py-0.5 text-[10px] rounded transition-colors ' + (agentLogViewMode === 'raw' ? 'text-text-primary font-semibold' : 'text-text-muted hover:text-text-secondary')}
                    >
                      Raw
                    </button>
                  </div>
                ) : undefined}
              />
              {agentLogOpen && (
                <div className={`border-x border-b ${COLLAPSIBLE_BORDER_CLASS} rounded-b-md`}>
                  <LogsViewer
                    runId={runId}
                    taskId={taskId}
                    attemptNum={att.attempt_num}
                    viewMode={agentLogViewMode}
                    onViewModeChange={setAgentLogViewMode}
                    onCapabilitiesChange={setAgentLogCapabilities}
                  />
                </div>
              )}
            </div>
          )}

          {/* Prompts (collapsible) */}
          {hasPrompts && (
            <div>
              <DisclosureHeader
                label="Prompts"
                open={promptsOpen}
                onToggle={() => setPromptsOpen(!promptsOpen)}
                connected
                borderClass={COLLAPSIBLE_BORDER_CLASS}
              />
              {promptsOpen && (
                <div className={`border-x border-b ${COLLAPSIBLE_BORDER_CLASS} rounded-b-md p-2.5 space-y-3`}>
                  {promptLoading && (
                    <div className="flex justify-center py-3">
                      <Spinner className="h-4 w-4" />
                    </div>
                  )}
                  {/* Builder prompt: stored, or live API when phase is building */}
                  {att.builder_prompt ? (
                    <PromptBlock label="Builder Prompt" text={att.builder_prompt} />
                  ) : apiPrompt?.phase === 'building' ? (
                    <PromptBlock label="Builder Prompt" text={apiPrompt.system + '\n\n' + apiPrompt.user} />
                  ) : null}
                  {/* Verifier prompt: stored, or live API when phase is verifying */}
                  {att.verifier_prompt ? (
                    <PromptBlock label="Verifier Prompt" text={att.verifier_prompt} />
                  ) : apiPrompt?.phase === 'verifying' ? (
                    <PromptBlock label="Verifier Prompt" text={apiPrompt.system + '\n\n' + apiPrompt.user} />
                  ) : null}
                  {!att.builder_prompt && !att.verifier_prompt && !apiPrompt && !promptLoading && (
                    <p className="text-xs text-text-muted italic">No prompts available</p>
                  )}
                </div>
              )}
            </div>
          )}
          </AttemptBody>
        </div>
      )}
    </div>
  );
}

/** Compact list of fan-out child tasks nested under the parent. */
function FanOutChildrenSection({
  childTasks,
  runId,
}: {
  childTasks: FanOutChildSummary[];
  runId: string;
}) {
  const [expandedChildId, setExpandedChildId] = useState<string | null>(null);

  return (
    <div>
      <h4 className="text-[11px] font-semibold text-text-secondary uppercase tracking-wide mb-2">
        Fan-out Progress
        <span className="ml-2 text-text-muted font-mono normal-case">
          <FanOutProgressSummary childTasks={childTasks} />
        </span>
      </h4>
      <div className="space-y-1">
        {childTasks.map(child => {
          const rowKey = child.id ?? child.fan_out_input ?? child.title;
          const isExpanded = expandedChildId === rowKey;
          return (
            <FanOutChildRow
              key={rowKey}
              child={child}
              runId={runId}
              isExpanded={isExpanded}
              onToggle={() => setExpandedChildId(isExpanded ? null : rowKey)}
            />
          );
        })}
      </div>
    </div>
  );
}

/** A single row in the fan-out children list; expandable to show attempt details. */
function FanOutChildRow({
  child,
  runId,
  isExpanded,
  onToggle,
}: {
  child: FanOutChildSummary;
  runId: string;
  isExpanded: boolean;
  onToggle: () => void;
}) {
  const { data: detail, isLoading } = useTask(runId, isExpanded && child.id ? child.id : undefined);

  return (
    <div className={`rounded border ${COLLAPSIBLE_BORDER_CLASS} overflow-hidden`}>
      <FanOutChildHeader
        child={child}
        detailInput={detail?.fan_out_input}
        density="card"
        isExpanded={isExpanded}
        onToggle={onToggle}
        statusIndicator={
          <>
            <StatusIcon status={child.status} />
            <TaskStatusBadge status={child.status as TaskStatus} />
          </>
        }
      />
      {isExpanded && (
        <div className={`border-t ${COLLAPSIBLE_DIVIDER_CLASS} px-2.5 py-2 space-y-2`}>
          <FanOutChildMetadata child={child} />
          {isLoading ? (
            <div className="flex justify-center py-3">
              <Spinner className="h-4 w-4" />
            </div>
          ) : detail ? (
            detail.attempts.length === 0 ? (
              <p className="text-xs text-text-muted italic">No attempts yet</p>
            ) : (
              detail.attempts.map((att, i) => (
                <AttemptCard
                  key={att.id}
                  att={att}
                  checklist={detail.checklist}
                  isLatest={i === detail.attempts.length - 1}
                  taskStatus={child.status}
                  runId={runId}
                  taskId={child.id!}
                />
              ))
            )
          ) : null}
        </div>
      )}
    </div>
  );
}

export function TaskDetailCard({
  taskId,
  taskTitle,
  stepTitle,
  graphTaskState,
  graphNodeId,
  onOpenGraphNode,
  status,
  events,
  gradeSummary,
  attemptsSummary,
  runId,
  stepTasks,
}: TaskDetailCardProps) {
  const [expanded, setExpanded] = useState(false);
  const [showForceAcceptDialog, setShowForceAcceptDialog] = useState(false);
  const { data: detail, isLoading } = useTask(runId, expanded ? taskId : undefined);
  const { data: clarificationHistory, error: historyError } = useClarificationHistory(
    runId,
    taskId,
  );

  const attemptCount = attemptsSummary.length;
  const persistedChildTasks = (stepTasks ?? [])
    .filter(t => t.parent_task_id === taskId)
    .map<FanOutChildSummary>(t => ({
      id: t.id,
      title: t.title || t.config_id,
      status: t.status,
      current_attempt: t.current_attempt,
      fan_out_input: null,
      fan_out_output: null,
      is_synthetic: false,
    }));
  const detailChildTasks = detail?.fan_out_children ?? [];
  const childTasks = detailChildTasks.length > 0 ? detailChildTasks : persistedChildTasks;
  const childTaskCount = childTasks.length;
  const forceAccept = useForceAcceptTask(runId, taskId);

  return (
    <div className={`rounded-lg border ${COLLAPSIBLE_BORDER_CLASS} bg-bg-card overflow-hidden transition-colors`}>
      {/* Collapsed bar */}
      <button
        onClick={() => setExpanded(!expanded)}
        className="w-full text-left px-3 py-2.5 hover:bg-bg-hover transition-colors"
        aria-expanded={expanded}
        aria-label={'Toggle details for task: ' + taskTitle}
      >
        <div className="flex items-center gap-2">
          {/* Status icon */}
          <StatusIcon status={status} />

          {/* Task title */}
          <span className="text-sm font-medium text-text-primary truncate flex-1 min-w-0" title={taskTitle}>
            {taskTitle}
          </span>

          {childTaskCount > 0 && (
            <span className="text-[10px] font-mono text-accent-cyan shrink-0 rounded border border-accent-cyan/30 bg-accent-cyan/10 px-1.5 py-0.5">
              {childTaskCount} child{childTaskCount === 1 ? '' : 'ren'}
            </span>
          )}

          {/* Step title */}
          {stepTitle && (
            <span className="text-[10px] text-text-muted shrink-0 hidden sm:inline">
              {stepTitle}
            </span>
          )}

          {/* Compact grade badges */}
          <CompactGradeBadges grades={gradeSummary} />

          {/* Attempt count */}
          {attemptCount > 1 && (
            <span className="text-[11px] text-status-paused font-mono shrink-0">
              x{attemptCount}
            </span>
          )}

          {/* Status badge */}
          <TaskStatusBadge status={status as TaskStatus} />

          {/* Chevron */}
          <svg
            className={'h-4 w-4 text-text-muted shrink-0 transition-transform ' + (expanded ? 'rotate-90' : '')}
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
            strokeWidth={2}
          >
            <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
          </svg>
        </div>
      </button>
      {graphTaskState && (
        <div className="border-t border-border/60 px-3 py-1 text-[10px] text-text-secondary">
          {graphNodeId && onOpenGraphNode ? (
            <button
              type="button"
              onClick={() => onOpenGraphNode(graphNodeId)}
              className="font-mono underline decoration-dotted hover:text-accent-purple"
            >
              graph: {graphTaskState}
            </button>
          ) : (
            <span>graph: {graphTaskState}</span>
          )}
        </div>
      )}

      {/* Force-accept override strip — shown for failed tasks */}
      {status === 'failed' && (
        <div className={`border-t ${COLLAPSIBLE_DIVIDER_CLASS} px-3 py-2 flex items-center justify-between bg-status-failed/5`}>
          <span className="text-[11px] text-status-failed">Verification failed</span>
          <button
            type="button"
            onClick={() => setShowForceAcceptDialog(true)}
            className="text-[11px] px-2 py-1 rounded border border-status-failed/40 text-status-failed hover:bg-status-failed/10 transition-colors"
          >
            Accept &amp; continue
          </button>
        </div>
      )}

      {/* Force-accept warning dialog */}
      {showForceAcceptDialog && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50" onClick={() => setShowForceAcceptDialog(false)}>
          <div
            className="bg-bg-card border border-border rounded-lg shadow-xl p-5 max-w-sm w-full mx-4"
            onClick={e => e.stopPropagation()}
          >
            <h3 className="text-sm font-semibold text-text-primary mb-1">Accept task despite failed verification?</h3>
            <p className="text-xs text-text-secondary mb-4">
              This overrides the verification result and marks the task as completed. The run will continue to the next step.
              Use this when the failure is expected or acceptable (e.g. tests not yet written).
            </p>
            <div className="flex gap-2 justify-end">
              <button
                type="button"
                onClick={() => setShowForceAcceptDialog(false)}
                className="text-xs px-3 py-1.5 rounded border border-border text-text-secondary hover:bg-bg-hover transition-colors"
                disabled={forceAccept.isPending}
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => {
                  forceAccept.mutate(
                    { comment: 'Accepted despite failed verification' },
                    { onSuccess: () => setShowForceAcceptDialog(false) },
                  );
                }}
                disabled={forceAccept.isPending}
                className="text-xs px-3 py-1.5 rounded bg-status-failed/20 border border-status-failed/40 text-status-failed hover:bg-status-failed/30 transition-colors disabled:opacity-50"
              >
                {forceAccept.isPending ? 'Accepting…' : 'Accept anyway'}
              </button>
            </div>
            {forceAccept.isError && (
              <p className="text-xs text-status-failed mt-2">
                Failed: {forceAccept.error instanceof Error ? forceAccept.error.message : 'Unknown error'}
              </p>
            )}
          </div>
        </div>
      )}

      {/* Expanded detail */}
      {expanded && (
        <div className={`border-t ${COLLAPSIBLE_DIVIDER_CLASS} px-3 py-4 space-y-5 animate-slide-down`}>
          {isLoading ? (
            <div className="flex justify-center py-6">
              <Spinner className="h-5 w-5" />
            </div>
          ) : detail ? (
            <>
              {/* Requirements Checklist — always visible when expanded */}
              {detail.checklist.length > 0 && (
                <div>
                  <h4 className="text-[11px] font-semibold text-text-secondary uppercase tracking-wide mb-2">
                    Requirements
                  </h4>
                  <ChecklistTable items={detail.checklist} />
                </div>
              )}

              {/* Recovery banner — shown when task is in RECOVERING state */}
              {status === 'recovering' && (
                <div className="rounded-lg border-2 border-amber-400/40 bg-amber-500/10 px-3 py-2.5">
                  <h4 className="text-xs font-semibold text-amber-600 uppercase tracking-wide mb-1">
                    Recovery agent diagnosing issue\u2026
                  </h4>
                  {detail.attempts.length > 0 && detail.attempts[detail.attempts.length - 1].verifier_comment && (
                    <p className="text-sm text-text-secondary">
                      {detail.attempts[detail.attempts.length - 1].verifier_comment}
                    </p>
                  )}
                </div>
              )}

              {/* Failure/error block — shown prominently when task has an error or auto-verify failure */}
              {(() => {
                const latestAttemptContext = getLatestAttemptContext(detail.attempts, status as TaskStatus);
                if (
                  latestAttemptContext.latest
                  && latestAttemptContext.latest.outcome !== 'passed'
                  && !latestAttemptContext.showFailureCard
                  && latestAttemptContext.hasAutoVerify
                  && !latestAttemptContext.hasFailure
                ) {
                  return (
                    <div className="rounded-lg border border-border-default bg-bg-secondary px-3 py-2.5">
                      <h4 className="text-xs font-semibold text-text-secondary uppercase tracking-wide mb-1.5">
                        Auto-verify checks
                      </h4>
                      <AutoVerifyResults results={latestAttemptContext.latest.auto_verify_results ?? []} />
                    </div>
                  );
                }
                if (!latestAttemptContext.showFailureCard || !latestAttemptContext.latest) return null;
                return (
                  <div className="rounded-lg border-2 border-status-failed/30 bg-status-failed/5 px-3 py-2.5">
                    <h4 className="text-xs font-semibold text-status-failed uppercase tracking-wide mb-1.5">
                      Why this failed
                    </h4>
                    <p className="text-[11px] text-text-muted mb-1.5">
                      Attempt #{latestAttemptContext.latest.attempt_num}
                    </p>
                    {latestAttemptContext.hasError && (
                      <p className="text-sm text-status-failed mb-2 whitespace-pre-wrap">
                        {latestAttemptContext.latest.error}
                      </p>
                    )}
                    {latestAttemptContext.hasAutoVerify && (
                      <AutoVerifyResults results={latestAttemptContext.latest.auto_verify_results ?? []} />
                    )}
                  </div>
                );
              })()}

              {/* Verifier Feedback — shown prominently if latest attempt has feedback */}
              {(() => {
                const latestAttemptContext = getLatestAttemptContext(detail.attempts, status as TaskStatus);
                if (!latestAttemptContext.showFeedbackCard || !latestAttemptContext.latest?.verifier_comment) {
                  return null;
                }
                return (
                  <div className="rounded-lg border-2 border-accent-purple/30 bg-accent-purple/5 px-3 py-2.5">
                    <h4 className="text-xs font-semibold text-accent-purple uppercase tracking-wide mb-1.5">
                      {latestAttemptContext.feedbackTitle}
                    </h4>
                    <p className="text-sm text-text-secondary whitespace-pre-wrap">
                      {latestAttemptContext.latest.verifier_comment}
                    </p>
                  </div>
                );
              })()}

              {/* Fan-out children — shown when this task is a fan-out parent */}
              {childTaskCount > 0 && <FanOutChildrenSection childTasks={childTasks} runId={runId} />}

              {/* Attempt History */}
              {detail.attempts.length === 0 ? (
                <p className="text-xs text-text-muted italic">No attempts yet</p>
              ) : (
                <div className="space-y-2">
                  {detail.attempts.map((att, i) => (
                    <AttemptCard
                      key={att.id}
                      att={att}
                      checklist={detail.checklist}
                      isLatest={i === detail.attempts.length - 1}
                      taskStatus={status}
                      runId={runId}
                      taskId={taskId}
                    />
                  ))}
                </div>
              )}
            </>
          ) : null}

          {/* Event Timeline (always available, uses prop data) */}
          {events.length > 0 && (
            <div>
              <h4 className="text-xs font-semibold text-text-muted uppercase tracking-wide mb-2">
                Events
              </h4>
              <div className="space-y-1">
                {events.map(ev => {
                  if (ev.event_type === 'clarification_responded') {
                    if (historyError) {
                      return (
                        <div key={ev.id} className="text-xs text-text-muted">
                          Unable to load clarification history.
                        </div>
                      );
                    }

                    const requestId =
                      typeof ev.payload.request_id === 'string'
                        ? ev.payload.request_id
                        : undefined;
                    const matchingIndex = clarificationHistory?.findIndex(
                      item => item.request.id === requestId,
                    );

                    if (matchingIndex !== undefined && matchingIndex >= 0) {
                      const matchingItem = clarificationHistory?.[matchingIndex];
                      if (!matchingItem) {
                        return (
                          <div key={ev.id} className="text-xs text-text-muted">
                            Clarification response recorded
                          </div>
                        );
                      }
                      return (
                        <ClarificationHistoryCard
                          key={ev.id}
                          item={matchingItem}
                          roundNumber={matchingIndex + 1}
                        />
                      );
                    }

                    return (
                      <div key={ev.id} className="text-xs text-text-muted">
                        Clarification response recorded
                      </div>
                    );
                  }

                  const isError = ev.event_type === 'agent_error';
                  const isOutput = ev.event_type === 'agent_output';
                  return (
                    <div key={ev.id} className="flex items-start gap-2 text-xs">
                      <span className={'mt-1 w-1.5 h-1.5 rounded-full shrink-0 ' + (isError ? 'bg-status-failed' : isOutput ? 'bg-accent-cyan' : 'bg-border')} />
                      <span className={(isError ? 'text-status-failed font-medium' : 'text-text-secondary') + (isOutput ? ' font-mono whitespace-pre-wrap break-words' : '')}>
                        {eventLabel(ev.event_type, ev.payload)}
                      </span>
                      <span className="text-text-muted ml-auto text-[10px] whitespace-nowrap">
                        {formatRelativeTime(ev.timestamp)}
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
