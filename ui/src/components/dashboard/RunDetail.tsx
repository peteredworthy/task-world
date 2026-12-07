import { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import { useParams, Link, useSearchParams, useLocation } from 'react-router-dom';
import { useRun, useRoutine, usePauseRun, useCancelRun, useMergeBack, useResumeRun } from '../../hooks/useApi';
import { useBranchStatus } from '../../hooks/useReview';
import { useActivityStream } from '../../hooks/useActivityStream';
import { usePendingClarification } from '../../hooks/useClarifications';
import { usePendingActions } from '../../hooks/usePendingActions';
import { WebSocketProvider } from '../../context/WebSocketContext';
import { ReviewMergeProvider } from '../../context/ReviewMergeContext';
import { useReviewMerge } from '../../context/useReviewMerge';
import { useWebSocketStatus } from '../../hooks/useWebSocketStatus';
import { useGraphEvents, useGraphProjection, useGraphRuntimeHealth } from '../../hooks/useApi';
import { RunStatusBadge } from '../StatusBadge';
import { ConnectionIndicator } from '../ConnectionIndicator';
import { GraphIndicator } from '../GraphIndicator';
import { GraphPanel } from '../GraphPanel';
import { ResumeDialog } from '../run/ResumeDialog';
import { ClarificationModal } from '../detail/ClarificationModal';
import { ApprovalModal } from '../detail/ApprovalModal';
import { ApprovalReviewDialog } from '../detail/ApprovalReviewDialog';
import { TaskUnitExhaustedDialog } from '../detail/TaskUnitExhaustedDialog';
import { Spinner } from '../Spinner';
import { BranchStatusPanel } from '../detail/BranchStatusPanel';
import { EnvFilesPanel } from '../detail/EnvFilesPanel';
import { ActivityFeed } from '../detail/ActivityFeed';
import { getLastAgentError } from '../../lib/activity';
import { getPauseReasonMessage } from '../../lib/pauseReason';
import { isRunStuck } from '../../lib/runStuck';
import { ApiError } from '../../api/client';
import { RunEvidenceDigest } from './RunEvidenceDigest';
import { GateCleanupNotice } from './GateCleanupNotice';
import { SemanticWorkspaceNotice } from './SemanticWorkspaceNotice';
import { ReviewMergeTab } from '../review/ReviewMergeTab';
import { ModelCostBreakdown } from '../detail/ModelCostBreakdown';
import { RunTraceExplorer } from '../detail/RunTraceExplorer';
import type { RunResponse } from '../../types';
import type { PendingAction } from '../../types/clarifications';

function pendingActionKey(runId: string | undefined, action: PendingAction): string {
  return JSON.stringify([runId, action.step_id, action.task_id, action.action_type, action.clarification_request?.id]);
}

type RunDetailPage = 'history' | 'changes';

function ParentRunBanner({ run }: { run: RunResponse }) {
  if (!run.parent_run_id) return null;
  return (
    <div className="mb-4 rounded-md border border-border bg-bg-elevated px-4 py-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="font-medium text-text-primary">Child run</span>
        {run.parent_slice_id && (
          <span className="rounded border border-border bg-bg-surface px-2 py-0.5 text-xs text-text-secondary">
            {run.parent_slice_id}
          </span>
        )}
        <Link
          to={`/runs/${run.parent_run_id}/history`}
          className="text-accent-purple hover:text-accent-purple/80"
        >
          Parent {run.parent_run_id}
        </Link>
      </div>
    </div>
  );
}


function RunDetailNav({ runId, page }: { runId: string; page: RunDetailPage }) {
  const location = useLocation();
  const baseClass = 'rounded-md border px-3 py-1.5 text-xs font-medium transition-colors';
  const activeClass = 'border-accent-purple/50 bg-accent-purple/15 text-accent-purple';
  const inactiveClass = 'border-border text-text-secondary hover:bg-bg-muted hover:text-text-primary';

  return (
    <nav className="mb-6 flex flex-wrap gap-2" aria-label="Run detail sections">
      <Link
        to={`/runs/${runId}/history`}
        state={location.state}
        className={`${baseClass} ${page === 'history' ? activeClass : inactiveClass}`}
        aria-current={page === 'history' ? 'page' : undefined}
      >
        LLM History
      </Link>
      <Link
        to={`/runs/${runId}/changes`}
        state={location.state}
        className={`${baseClass} ${page === 'changes' ? activeClass : inactiveClass}`}
        aria-current={page === 'changes' ? 'page' : undefined}
      >
        Code Changes
      </Link>
    </nav>
  );
}

function RunDetailInner({ runId, page }: { runId: string; page: RunDetailPage }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const location = useLocation();
  const returnTo = typeof location.state?.returnTo === 'string' && location.state.returnTo.startsWith('/') ? location.state.returnTo : '/';
  const requestedAction = searchParams.get('action');
  const requestedTaskId = searchParams.get('task_id') ?? undefined;
  const requestedStepId = searchParams.get('step_id') ?? undefined;
  const { data: run, isLoading, error } = useRun(runId);
  // Skip standalone routine fetch when the routine is embedded in the run
  const { data: routine } = useRoutine(
    run?.routine_source === 'embedded' ? null : run?.routine_id
  );
  const { data: activityData } = useActivityStream(runId, run?.status);
  const { data: pendingActionsData } = usePendingActions(runId);
  const { data: requestedClarification } = usePendingClarification(
    runId,
    requestedAction === 'clarification' && requestedStepId ? requestedTaskId : undefined,
    requestedStepId,
  );
  const taskPendingActions = useMemo(() => pendingActionsData?.pendingActions ?? [], [pendingActionsData]);
  const pendingActionsCount = pendingActionsData?.badgeCount ?? 0;
  const pendingClarificationAction =
    taskPendingActions.find(
      (action) => action.action_type === 'clarification' && action.clarification_request,
    ) ?? null;
  const primaryPendingAction =
    pendingClarificationAction ??
    taskPendingActions[0] ??
    null;
  const { status: wsStatus, reconnect: wsReconnect } = useWebSocketStatus();
  const pauseRun = usePauseRun();
  const cancelRun = useCancelRun();
  const mergeBack = useMergeBack();
  const resumeRun = useResumeRun();
  const { data: branchStatus } = useBranchStatus(runId);
  const { isPruneMode, onTogglePruneMode, onOpenBackMergeModal } = useReviewMerge();
  const [showResumeDialog, setShowResumeDialog] = useState(false);
  const [showGraphPanel, setShowGraphPanel] = useState(searchParams.get('panel') === 'decisions');
  const [graphPanelNodeId, setGraphPanelNodeId] = useState<string | null>(null);
  const [mutationError, setMutationError] = useState<string | null>(null);
  const [mergeResult, setMergeResult] = useState<string | null>(null);
  const [dirtyWorkingTree, setDirtyWorkingTree] = useState<{ branch: string; dirty_files: string[] } | null>(null);
  const [selectedPendingAction, setSelectedPendingAction] = useState<PendingAction | null>(null);
  const [approvalReviewAction, setApprovalReviewAction] = useState<PendingAction | null>(null);
  const autoOpenedRef = useRef<string | null>(null);
  const { data: graphProjection } = useGraphProjection(run?.id);
  const showGateHealth = run?.is_graph_backed === true;
  const {
    data: runtimeHealth,
    isPending: isGateHealthPending,
    isFetching: isGateHealthFetching,
    isError: isGateHealthError,
  } = useGraphRuntimeHealth(run?.id, showGateHealth);
  const {
    events: graphEvents,
    hasNextPage: hasMoreGraphEvents,
    fetchNextPage: fetchNextGraphEventsPage,
    refetch: retryGraphEvents,
    isError: isGraphEventsError,
    error: graphEventsError,
    isFetching: isFetchingGraphEvents,
    isLoading: isLoadingGraphEvents,
    isFetchNextPageError: isFetchNextGraphEventsPageError,
    isFetchingNextPage: isFetchingNextGraphEventsPage,
  } = useGraphEvents(run?.id);

  const graphTaskNodeIds = useMemo(() => {
    const byTaskId: Record<string, string> = {};
    for (const event of graphEvents) {
      if (event.event_type !== 'node_created') continue;
      const nodeId = event.payload.node_id;
      const kind = event.payload.kind;
      if (typeof nodeId !== 'string' || (kind !== 'worker' && kind !== 'verifier')) continue;
      const taskKey = event.payload.task_region_id;
      if (typeof taskKey === 'string' && !(taskKey in byTaskId)) byTaskId[taskKey] = nodeId;
    }
    return byTaskId;
  }, [graphEvents]);

  const graphNodeTaskOwners = useMemo(() => Object.fromEntries(graphEvents.flatMap(event => {
    const { node_id, task_region_id } = event.payload;
    return event.event_type === 'node_created' && typeof node_id === 'string' && typeof task_region_id === 'string' ? [[node_id, task_region_id]] : [];
  })), [graphEvents]);

  const handleOpenGraphNode = useCallback((nodeId: string) => {
    setGraphPanelNodeId(nodeId);
    setShowGraphPanel(true);
  }, []);

  const handleMutationError = useCallback((action: string) => (err: Error) => {
    const detail = err instanceof ApiError
      ? err.message
      : 'Something went wrong';
    setMutationError(`Failed to ${action} run: ${detail}`);
  }, []);

  useEffect(() => {
    if (selectedPendingAction) return;

    const action = requestedAction;
    if (action === 'approval') {
      const next = new URLSearchParams(searchParams);
      next.delete('action');
      next.delete('task_id');
      next.delete('step_id');
      next.set('panel', 'decisions');
      setSearchParams(next, { replace: true, state: location.state });
      setShowGraphPanel(true);
      return;
    }
    const taskId = requestedTaskId;
    if (!action || (taskId && !requestedStepId)) return;

    let match: PendingAction | undefined;
    if (action === 'clarification') {
      match = taskPendingActions.find(
        (pendingAction) =>
          pendingAction.action_type === 'clarification' &&
          (!!pendingAction.clarification_request) &&
          (!taskId || pendingAction.task_id === taskId) &&
          (!requestedStepId || pendingAction.step_id === requestedStepId),
      );
    } else if (action === 'approval' || action === 'task_unit_exhausted') {
      match = taskPendingActions.find(
        (pendingAction) =>
          pendingAction.action_type === action &&
          (!taskId || pendingAction.task_id === taskId) &&
          (!requestedStepId || pendingAction.step_id === requestedStepId),
      );
    }

    if (match) {
      autoOpenedRef.current = pendingActionKey(runId, match);
      setSelectedPendingAction(match);
      const next = new URLSearchParams(searchParams);
      next.delete('action');
      next.delete('task_id');
      next.delete('step_id');
      setSearchParams(next, { replace: true, state: location.state });
      return;
    }

    if (action === 'clarification' && taskId && requestedClarification) {
      const stepId = requestedClarification.step_id ?? requestedStepId;
      if (!stepId) return;
      const requestedPendingAction: PendingAction = {
        task_id: requestedClarification.task_id,
        step_id: stepId,
        action_type: 'clarification',
        clarification_request: requestedClarification,
        summary_artifact: null,
        approval_prompt: null,
        is_gate_approval: false,
      };
      autoOpenedRef.current = pendingActionKey(runId, requestedPendingAction);
      setSelectedPendingAction(requestedPendingAction);
      const next = new URLSearchParams(searchParams);
      next.delete('action');
      next.delete('task_id');
      next.delete('step_id');
      setSearchParams(next, { replace: true, state: location.state });
    }
  }, [
    runId,
    requestedAction,
    requestedTaskId,
    requestedStepId,
    requestedClarification,
    run,
    searchParams,
    setSearchParams,
    selectedPendingAction,
    taskPendingActions,
    location.state,
  ]);

  // Auto-open pending action modal when a new pending action arrives (when no URL action param)
  useEffect(() => {
    if (selectedPendingAction || searchParams.get('action')) return;
    if (!primaryPendingAction) {
      autoOpenedRef.current = null;
      return;
    }
    if (searchParams.get('panel') === 'decisions') return;
    if (primaryPendingAction.action_type === 'approval') return;
    const key = pendingActionKey(runId, primaryPendingAction);
    if (autoOpenedRef.current === key) return;
    autoOpenedRef.current = key;
    setSelectedPendingAction(primaryPendingAction);
  }, [primaryPendingAction, selectedPendingAction, searchParams, runId]);


  if (isLoading) {
    return (
      <div className="flex justify-center py-12">
        <Spinner />
      </div>
    );
  }

  if (error || !run) {
    return (
      <div className="rounded-md bg-status-failed/10 border border-status-failed/30 p-4">
        <p className="text-sm text-status-failed">Failed to load run.</p>
        <Link to={returnTo} className="text-sm text-accent-purple hover:text-accent-purple/80 mt-2 inline-block">
          Back to dashboard
        </Link>
      </div>
    );
  }

  const embeddedName = (run.routine_embedded as Record<string, unknown> | null)?.name as string | undefined;
  const routineName = routine?.name || embeddedName || run.routine_id || 'Run';
  const events = activityData?.events ?? [];
  const canResume = run.available_actions?.includes('resume') && !['finalizing', 'finalization_failed'].includes(run.status);
  const openResumeDialog = () => setShowResumeDialog(true);
  // Check if the run is stuck (failed task blocking progress)
  const { stuck: isStuck, failedTask: stuckTaskName } = isRunStuck(run);

  // Check for agent errors (e.g. run paused because agent crashed)
  const agentError = (run.status === 'paused' || run.status === 'failed') && !pendingClarificationAction
    ? getLastAgentError(events)
    : null;

  return (
    <div className="flex h-full">
      {/* Main content area */}
      <div className="flex-1 min-w-0 overflow-y-auto">
        <div className="p-4 sm:p-6">
          {run.graph_step_summary_available === false && <p role="status" className="mb-3 text-sm text-text-muted">Progress unavailable — waiting for graph readback</p>}
          {/* Breadcrumb */}
          <nav className="mb-4" aria-label="Breadcrumb">
            <Link
              to={returnTo}
              className="text-sm text-text-muted hover:text-text-primary transition-colors"
            >
              {'\u2190'} Runs
            </Link>
            <span className="text-text-muted mx-2">/</span>
            <span className="text-sm text-text-secondary">{routineName}</span>
          </nav>

          {/* Title row */}
          <div className="flex items-start justify-between mb-1">
            <div>
              <div className="flex items-center gap-3">
                <h1 className="text-2xl font-bold text-text-primary">
                  {routineName}
                </h1>
                <RunStatusBadge status={run.status} />
                <ConnectionIndicator status={wsStatus} onReconnect={wsReconnect} />
                <GraphIndicator
                  isGraphBacked={run.is_graph_backed}
                  onOpen={() => setShowGraphPanel(true)}
                />
              </div>
              {run.status === 'paused' && run.pause_reason && (run.pause_reason !== 'manual_pause' || run.last_error) && (
                <div className="mt-1.5 text-xs text-status-paused">
                  {run.pause_reason !== 'manual_pause' && <div>{getPauseReasonMessage(run)}</div>}
                  {run.last_error && (run.pause_reason === 'task_builder_paused' ? (
                    <details className="mt-1 text-text-muted">
                      <summary className="cursor-pointer">Pause details</summary>
                      <p className="mt-1 max-w-prose whitespace-pre-wrap break-words font-mono">{run.last_error}</p>
                    </details>
                  ) : (
                    <div className="mt-1 text-xs text-gray-400 font-mono truncate max-w-md" title={run.last_error}>
                      {run.last_error}
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Action buttons */}
            <div className="flex items-center gap-2 shrink-0">
              {run.available_actions?.includes('pause') && (
                <button
                  onClick={() => {
                    setMutationError(null);
                    pauseRun.mutate(run.id, { onError: handleMutationError('pause') });
                  }}
                  disabled={pauseRun.isPending}
                  className="px-3 py-1.5 text-xs font-medium text-status-paused bg-status-paused/10 border border-status-paused/30 rounded-md hover:bg-status-paused/20 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  aria-label="Pause this run"
                >
                  {pauseRun.isPending ? 'Pausing...' : 'Pause'}
                </button>
              )}
              {canResume && (
                <button
                  onClick={openResumeDialog}
                  className="px-3 py-1.5 text-xs font-medium text-text-primary bg-accent-purple rounded-md hover:bg-accent-purple/80 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  aria-label={run.status === 'failed' ? 'Reopen this run' : 'Resume this run'}
                >
                  {run.status === 'failed' ? 'Reopen' : 'Resume'}
                </button>
              )}
              {run.available_actions?.includes('resume') && ['finalizing', 'finalization_failed'].includes(run.status) && (
                <button
                  onClick={() => resumeRun.mutate({ runId: run.id }, { onError: handleMutationError('retry finalization') })}
                  disabled={resumeRun.isPending}
                  className="px-3 py-1.5 text-xs font-medium text-text-primary bg-accent-purple rounded-md hover:bg-accent-purple/80 disabled:opacity-50"
                  aria-label="Retry finalization"
                >
                  {resumeRun.isPending ? 'Retrying...' : 'Retry Finalization'}
                </button>
              )}
              {run.available_actions?.includes('cancel') && (
                <button
                  onClick={() => {
                    setMutationError(null);
                    cancelRun.mutate(run.id, { onError: handleMutationError('abort') });
                  }}
                  disabled={cancelRun.isPending}
                  className="px-3 py-1.5 text-xs font-medium text-status-failed bg-status-failed/10 border border-status-failed/30 rounded-md hover:bg-status-failed/20 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  aria-label="Abort this run"
                >
                  {cancelRun.isPending ? 'Aborting...' : 'Abort Run'}
                </button>
              )}
              {/* Back Merge button */}
              {run.worktree_path && run.status === 'paused' && (
                <button
                  type="button"
                  onClick={onOpenBackMergeModal}
                  className="rounded border border-border px-3 py-1.5 text-xs font-medium text-text-secondary hover:bg-bg-muted hover:text-text-primary transition-colors"
                  title="Merge target branch into run branch"
                >
                  Back Merge
                </button>
              )}

              {/* Prune Mode button */}
              {run.worktree_path && (
                <button
                  type="button"
                  onClick={onTogglePruneMode}
                  className={`rounded border px-3 py-1.5 text-xs font-medium transition-colors ${
                    isPruneMode
                      ? 'border-amber-500/50 bg-amber-500/15 text-amber-400 hover:bg-amber-500/25'
                      : 'border-border text-text-secondary hover:bg-bg-muted hover:text-text-primary'
                  }`}
                  title={isPruneMode ? 'Exit prune mode' : 'Enter prune mode to select changes for removal'}
                >
                  {isPruneMode ? 'Exit Prune Mode' : 'Prune Mode'}
                </button>
              )}

              {run.status === 'completed' && !mergeResult && (
                branchStatus?.merge_disposition.status === 'merged' ? (
                  <span className="px-3 py-1.5 text-xs font-medium text-status-completed bg-status-completed/10 border border-status-completed/30 rounded-md">
                    Merged
                  </span>
                ) : branchStatus?.merge_disposition.status === 'ready' ? (
                  <button
                    onClick={() => {
                      setMutationError(null);
                      setDirtyWorkingTree(null);
                      mergeBack.mutate(
                        { runId: run.id },
                        {
                          onSuccess: (data) => setMergeResult(data.message),
                          onError: (err: Error) => {
                            if (err instanceof ApiError && err.body && typeof err.body === 'object') {
                              const body = err.body as Record<string, unknown>;
                              if (body.error === 'dirty_working_tree') {
                                setDirtyWorkingTree({
                                  branch: body.branch as string,
                                  dirty_files: body.dirty_files as string[],
                                });
                                return;
                              }
                            }
                            handleMutationError('merge back')(err);
                          },
                        },
                      );
                    }}
                    disabled={mergeBack.isPending}
                    className="px-3 py-1.5 text-xs font-medium text-text-primary bg-status-completed/20 border border-status-completed/40 rounded-md hover:bg-status-completed/30 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                    aria-label="Merge run branch back to source"
                  >
                    {mergeBack.isPending ? 'Merging...' : `Merge to ${run.source_branch || 'main'}`}
                  </button>
                ) : branchStatus?.merge_disposition ? (
                  <span
                    className="px-3 py-1.5 text-xs font-medium text-text-secondary bg-bg-muted border border-border rounded-md"
                    title={branchStatus.merge_disposition.reason}
                  >
                    {branchStatus.merge_disposition.status === 'no_changes'
                      ? 'No changes'
                      : branchStatus.merge_disposition.status === 'unfinalized'
                        ? 'Finalization pending'
                        : branchStatus.merge_disposition.status === 'dirty'
                          ? 'Uncommitted changes'
                          : 'Merge blocked'}
                  </span>
                ) : null
              )}
            </div>
          </div>


          <>
          <RunDetailNav runId={run.id} page={page} />

          <ParentRunBanner run={run} />

          {page === 'history' && <RunEvidenceDigest runId={run.id} />}

          {/* Mutation error banner */}
          {mutationError && (
            <div className="mb-6 rounded-md bg-status-failed/10 border border-status-failed/30 p-4 flex items-center justify-between">
              <p className="text-sm text-status-failed">{mutationError}</p>
              <button
                onClick={() => setMutationError(null)}
                className="ml-4 text-status-failed hover:text-status-failed/80"
                aria-label="Dismiss error"
              >
                <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                </svg>
              </button>
            </div>
          )}

          {/* Dirty working tree banner */}
          {dirtyWorkingTree && (
            <div className="mb-6 rounded-md bg-yellow-50 border border-yellow-300 p-4">
              <div className="flex items-start gap-3">
                <svg className="h-5 w-5 text-yellow-600 shrink-0 mt-0.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                  <path strokeLinecap="round" strokeLinejoin="round" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-2.5L13.732 4.5c-.77-.833-2.694-.833-3.464 0L3.34 16.5c-.77.833.192 2.5 1.732 2.5z" />
                </svg>
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-yellow-800">
                    Cannot merge: the repo has {dirtyWorkingTree.dirty_files.length} uncommitted change{dirtyWorkingTree.dirty_files.length === 1 ? '' : 's'}
                  </p>
                  <p className="text-xs text-yellow-700 mt-1 font-mono truncate" title={dirtyWorkingTree.dirty_files.join(', ')}>
                    {dirtyWorkingTree.dirty_files.slice(0, 5).join(', ')}
                    {dirtyWorkingTree.dirty_files.length > 5 && ` and ${dirtyWorkingTree.dirty_files.length - 5} more`}
                  </p>
                  <p className="text-xs text-yellow-700 mt-2">
                    Commit or stash the changes in <span className="font-mono font-medium">{dirtyWorkingTree.branch}</span>, then try again.
                  </p>
                  <div className="flex items-center gap-2 mt-3">
                    <button
                      onClick={() => {
                        setDirtyWorkingTree(null);
                        mergeBack.mutate(
                          { runId: run.id, dirty_action: 'stash' },
                          {
                            onSuccess: (data) => setMergeResult(data.message),
                            onError: handleMutationError('merge back'),
                          },
                        );
                      }}
                      disabled={mergeBack.isPending}
                      className="px-3 py-1.5 text-xs font-medium text-yellow-800 bg-yellow-100 border border-yellow-300 rounded-md hover:bg-yellow-200 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                    >
                      {mergeBack.isPending ? 'Merging...' : 'Stash & Merge'}
                    </button>
                    <button
                      onClick={() => setDirtyWorkingTree(null)}
                      className="px-3 py-1.5 text-xs font-medium text-yellow-700 hover:text-yellow-800 transition-colors"
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* Merge success banner */}
          {mergeResult && (
            <div className="mb-6 rounded-md bg-status-completed/10 border border-status-completed/30 p-4 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <svg className="h-4 w-4 text-status-completed shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2.5}>
                  <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
                </svg>
                <p className="text-sm text-status-completed">{mergeResult}</p>
              </div>
              <button
                onClick={() => setMergeResult(null)}
                className="ml-4 text-status-completed hover:text-status-completed/80"
                aria-label="Dismiss"
              >
                <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                </svg>
              </button>
            </div>
          )}

          {/* Pending actions banner */}
          {pendingActionsCount > 0 && (
            <div data-testid="pending-actions-badge" className="mb-4 rounded-md bg-bg-elevated border border-border px-3 py-2 flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 min-w-0">
                <svg className="h-4 w-4 text-text-secondary shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                  <path strokeLinecap="round" strokeLinejoin="round" d="M15 17h5l-1.405-1.405A2.032 2.032 0 0118 14.158V11a6.002 6.002 0 00-4-5.659V5a2 2 0 10-4 0v.341C7.67 6.165 6 8.388 6 11v3.159c0 .538-.214 1.055-.595 1.436L4 17h5m6 0v1a3 3 0 11-6 0v-1m6 0H9" />
                </svg>
                <span className="text-sm font-medium text-text-primary whitespace-nowrap">
                  {pendingActionsCount} action{pendingActionsCount !== 1 ? 's' : ''} required
                </span>
              </div>
              {taskPendingActions.length > 0 && (
                <button
                  onClick={() => {
                    if (primaryPendingAction?.action_type === 'approval') {
                      const next = new URLSearchParams(searchParams);
                      next.set('panel', 'decisions');
                      setSearchParams(next, { replace: true, state: location.state });
                      setShowGraphPanel(true);
                    } else {
                      if (primaryPendingAction) autoOpenedRef.current = pendingActionKey(run.id, primaryPendingAction);
                      setSelectedPendingAction(primaryPendingAction);
                    }
                  }}
                  className="px-3 py-1.5 text-xs font-medium text-text-primary bg-bg-surface border border-border rounded-md hover:bg-bg-elevated hover:border-border-strong transition-colors shrink-0"
                >
                  {pendingClarificationAction ? 'Answer Questions →' : 'Review →'}
                </button>
              )}
            </div>
          )}

          {/* Stuck-run warning banner */}
          {isStuck && (
            <div className="mb-6 rounded-md bg-status-failed/10 border border-status-failed/30 px-4 py-3 flex items-start gap-3">
              <svg className="h-5 w-5 text-status-failed shrink-0 mt-0.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                <path strokeLinecap="round" strokeLinejoin="round" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-2.5L13.732 4.5c-.77-.833-2.694-.833-3.464 0L3.34 16.5c-.77.833.192 2.5 1.732 2.5z" />
              </svg>
              <div>
                <p className="text-sm font-medium text-status-failed">Run blocked</p>
                <p className="text-xs text-text-secondary mt-0.5">
                  Task <span className="font-medium">{stuckTaskName}</span> failed after exhausting all attempts. This run cannot make further progress.
                </p>
              </div>
            </div>
          )}


          {['active', 'paused'].includes(run.status) && run.worktree_path && (
            <BranchStatusPanel runId={run.id} />
          )}

          {run.env_file_specs && run.env_file_specs.length > 0 && (
            <EnvFilesPanel runId={run.id} />
          )}

          {showGateHealth && (
            <GateCleanupNotice
              issue={runtimeHealth?.gate_cleanup_issue ?? null}
              status={runtimeHealth?.gate_cleanup_issue_status}
              isPending={isGateHealthPending}
              isFetching={isGateHealthFetching}
              isError={isGateHealthError}
            />
          )}
          {showGateHealth && (
            <SemanticWorkspaceNotice
              issues={runtimeHealth?.semantic_workspace_issues ?? []}
              status={runtimeHealth?.semantic_workspace_issue_status}
              isPending={isGateHealthPending}
              isFetching={isGateHealthFetching}
              isError={isGateHealthError}
            />
          )}

          {/* Agent error banner — shown when run paused/failed due to agent error */}
          {agentError && (
            <div className="mb-6 rounded-md bg-status-failed/10 border border-status-failed/30 px-4 py-3 flex items-start gap-3">
              <svg className="h-5 w-5 text-status-failed shrink-0 mt-0.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                <path strokeLinecap="round" strokeLinejoin="round" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-2.5L13.732 4.5c-.77-.833-2.694-.833-3.464 0L3.34 16.5c-.77.833.192 2.5 1.732 2.5z" />
              </svg>
              <div className="min-w-0">
                <p className="text-sm font-medium text-status-failed">
                  Agent error{agentError.taskTitle ? ` — ${agentError.taskTitle}` : ''}
                </p>
                <p className="text-xs text-text-secondary mt-0.5 font-mono break-all">
                  {agentError.errorMessage}
                </p>
              </div>
            </div>
          )}

          {/* Escalation banner — shown when run paused due to escalated requirement */}
          {run.status === 'paused' && run.pause_reason === 'requirement_escalated' && (
            <div className="mb-6 rounded-md bg-status-paused/10 border border-status-paused/30 px-4 py-3 flex items-start gap-3">
              <svg className="h-5 w-5 text-status-paused shrink-0 mt-0.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                <path strokeLinecap="round" strokeLinejoin="round" d="M12 9v3.75m-9.303 3.376c-.866 1.5.217 3.374 1.948 3.374h14.71c1.73 0 2.813-1.874 1.948-3.374L13.949 3.378c-.866-1.5-3.032-1.5-3.898 0L2.697 16.126zM12 15.75h.007v.008H12v-.008z" />
              </svg>
              <div className="min-w-0">
                <p className="text-sm font-medium text-status-paused">
                  Agent escalated a requirement
                </p>
                <p className="text-xs text-text-secondary mt-0.5">
                  The agent flagged a requirement as unfulfillable. Review the escalated requirement below, then modify, skip, or resume the run.
                </p>
                {run.last_error && (
                  <p className="mt-1.5 text-xs text-text-secondary bg-bg-elevated rounded px-2 py-1 font-mono break-all">
                    {run.last_error}
                  </p>
                )}
              </div>
            </div>
          )}

          {/* Per-model cost breakdown */}
          {((run.token_usage_by_model?.length ?? 0) > 0 ||
            run.total_tokens_read > 0 ||
            run.total_tokens_write > 0 ||
            run.estimated_cost_usd !== null) && (
            <div className="mb-6">
              <ModelCostBreakdown run={run} />
            </div>
          )}

          {page === 'history' ? (
            <>
              <RunTraceExplorer runId={run.id} runStatus={run.status} />
              <section className="mb-6 rounded-lg border border-border bg-bg-card p-4">
                <div className="mb-3">
                  <h2 className="text-sm font-semibold text-text-primary">Run Activity</h2>
                  <p className="mt-1 text-xs text-text-muted">
                    Status changes, task transitions, gates, and other recorded run events.
                  </p>
                </div>
               <ActivityFeed
                events={events}
                run={run}
                graphTaskStates={run.is_graph_backed ? graphProjection?.task_states : undefined}
                graphTaskNodeIds={run.is_graph_backed ? graphTaskNodeIds : undefined}
                graphNodeTaskOwners={run.is_graph_backed ? graphNodeTaskOwners : undefined}
                onOpenGraphNode={handleOpenGraphNode}
                onResume={canResume ? openResumeDialog : undefined}
                 expandCompletedSteps
               />
               {run.is_graph_backed && (
                 <div className="mt-3 border-t border-border pt-3 text-xs text-text-muted">
                   {isGraphEventsError && graphEvents.length === 0 ? (
                     <div role="alert">
                       <p>Could not load graph events for node mappings{graphEventsError instanceof Error ? `: ${graphEventsError.message}` : '.'}</p>
                       <button
                         type="button"
                         onClick={() => void retryGraphEvents()}
                         disabled={isFetchingGraphEvents}
                         className="mt-2 text-accent-purple hover:text-accent-purple/80 underline decoration-dotted disabled:cursor-wait disabled:opacity-60"
                       >
                         {isFetchingGraphEvents ? 'Retrying graph events…' : 'Retry loading events'}
                       </button>
                     </div>
                   ) : (
                     <>
                       <p aria-live="polite">
                         {isLoadingGraphEvents
                           ? 'Loading graph events for node mappings…'
                           : hasMoreGraphEvents
                           ? `${graphEvents.length} events loaded for graph node mappings; more history is available.`
                           : `All ${graphEvents.length} graph events loaded for node mappings.`}
                       </p>
                       {isFetchNextGraphEventsPageError ? (
                         <div role="alert" className="mt-2">
                           <p>Could not load more events{graphEventsError instanceof Error ? `: ${graphEventsError.message}` : '.'}</p>
                           <button
                             type="button"
                             onClick={() => void fetchNextGraphEventsPage()}
                             disabled={isFetchingNextGraphEventsPage}
                             className="mt-2 text-accent-purple hover:text-accent-purple/80 underline decoration-dotted disabled:cursor-wait disabled:opacity-60"
                           >
                             {isFetchingNextGraphEventsPage ? 'Retrying more events…' : 'Retry loading more events'}
                           </button>
                         </div>
                       ) : !isLoadingGraphEvents && hasMoreGraphEvents ? (
                         <button
                           type="button"
                           onClick={() => void fetchNextGraphEventsPage()}
                           disabled={isFetchingNextGraphEventsPage}
                           className="mt-2 text-accent-purple hover:text-accent-purple/80 underline decoration-dotted disabled:cursor-wait disabled:opacity-60"
                         >
                           {isFetchingNextGraphEventsPage ? 'Loading more events…' : 'Load more events'}
                         </button>
                       ) : null}
                     </>
                   )}
                 </div>
               )}
             </section>
            </>
          ) : (
            <ReviewMergeTab runId={run.id} worktreePath={run.worktree_path ?? null} />
          )}
          </>
        </div>
      </div>

      <ResumeDialog
        open={showResumeDialog}
        run={run}
        onClose={() => setShowResumeDialog(false)}
      />


      {/* Clarification Modal */}
      {selectedPendingAction?.action_type === 'clarification' && selectedPendingAction.clarification_request && (
        <ClarificationModal
          open={true}
          onClose={() => setSelectedPendingAction(null)}
          clarificationRequest={selectedPendingAction.clarification_request}
          runId={runId}
          taskId={selectedPendingAction.task_id}
          stepId={selectedPendingAction.step_id}
        />
      )}

      {/* Approval Modal */}
      {selectedPendingAction?.action_type === 'approval' && (
        <ApprovalModal
          open={true}
          onClose={() => setSelectedPendingAction(null)}
          pendingAction={selectedPendingAction}
          runId={runId}
          onReviewChanges={() => {
            setApprovalReviewAction(selectedPendingAction);
            setSelectedPendingAction(null);
          }}
        />
      )}

      {/* Exhausted task unit: extend, accept, or cancel */}
      {selectedPendingAction?.action_type === 'task_unit_exhausted' && (
        <TaskUnitExhaustedDialog
          open={true}
          onClose={() => setSelectedPendingAction(null)}
          pendingAction={selectedPendingAction}
          runId={runId}
        />
      )}

      {/* Full-screen approval review dialog */}
      {approvalReviewAction && (
        <ApprovalReviewDialog
          open={true}
          onClose={() => setApprovalReviewAction(null)}
          pendingAction={approvalReviewAction}
          runId={runId}
        />
      )}

      {showGraphPanel && (
        <GraphPanel
          runId={run.id}
          run={run}
          open={showGraphPanel}
          onClose={() => setShowGraphPanel(false)}
          activityEvents={events}
          initialNodeId={graphPanelNodeId}
          initialDecisions={searchParams.get('panel') === 'decisions'}
        />
      )}

    </div>
  );
}

export function RunDetail({ page = 'history' }: { page?: RunDetailPage }) {
  const { runId } = useParams<{ runId: string }>();

  return (
    <WebSocketProvider runId={runId}>
      <ReviewMergeProvider>
        <RunDetailInner runId={runId!} page={page} />
      </ReviewMergeProvider>
    </WebSocketProvider>
  );
}
