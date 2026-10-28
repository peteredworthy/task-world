import { useState, useCallback, useEffect, useRef } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useFleet, useRoutines, useStartRun, usePauseRun, useCancelRun, useDeleteRun } from '../hooks/useApi';
import { RunCard } from '../components/dashboard/RunCard';
import { RunFilters } from '../components/dashboard/RunFilters';
import { recencyToMs } from '../lib/recency';
import { CreateRunModal } from '../components/dashboard/CreateRunModal';
import { ResumeDialog } from '../components/run/ResumeDialog';
import { Spinner } from '../components/Spinner';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { ApiError } from '../api/client';
import { useCreateRunModal } from '../hooks/useCreateRunModal';
import { InspectorPanel } from '../components/detail/InspectorPanel';
import type { TaskSummary, RunResponse } from '../types';

export function Dashboard() {
  const createRunModal = useCreateRunModal();
  const [searchParams, setSearchParams] = useSearchParams();
  const searchQuery = searchParams.get('search') ?? '';
  const [searchInput, setSearchInput] = useState(searchQuery);
  const statusFilter = searchParams.get('status') ?? '';
  const projectFilter = searchParams.get('project') ?? '';
  const recencyFilter = searchParams.get('recency') ?? '';
  const needsInput = searchParams.get('needs_input') === 'true';
  const rawOffset = Number(searchParams.get('offset') ?? 0);
  const offset = Number.isSafeInteger(rawOffset) && rawOffset >= 0 ? rawOffset : 0;
  const pageSize = 50;
  function updateFilter(key: string, value: string) {
    setSearchParams(prev => {
      const next = new URLSearchParams(prev);
      if (value) next.set(key, value); else next.delete(key);
      next.delete('offset');
      return next;
    });
  }
  const setOffset = useCallback((value: number) => {
    setSearchParams(prev => {
      const next = new URLSearchParams(prev);
      if (value) next.set('offset', String(value)); else next.delete('offset');
      return next;
    });
  }, [setSearchParams]);
  function clearFilters() {
    setSearchParams(prev => {
      const next = new URLSearchParams(prev);
      for (const key of ['search', 'status', 'project', 'recency', 'needs_input', 'offset']) next.delete(key);
      return next;
    });
  }
  const searchInputRef = useRef<HTMLInputElement>(null);
  const pendingSearchRef = useRef<string | null>(null);

  useEffect(() => {
    if (pendingSearchRef.current === searchQuery) {
      pendingSearchRef.current = null;
    } else {
      pendingSearchRef.current = null;
      setSearchInput(searchQuery);
    }
  }, [searchQuery]);

  useEffect(() => {
    if (searchInput === searchQuery) return;
    const timer = setTimeout(() => {
      pendingSearchRef.current = searchInput;
      setSearchParams(prev => {
        const next = new URLSearchParams(prev);
        if (searchInput) next.set('search', searchInput); else next.delete('search');
        next.delete('offset');
        return next;
      });
    }, 250);
    return () => clearTimeout(timer);
  }, [searchInput, searchQuery, setSearchParams]);


  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
        e.preventDefault();
        searchInputRef.current?.focus();
      }
    }
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, []);
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null);
  const [resumeTarget, setResumeTarget] = useState<RunResponse | null>(null);
  const [mutationError, setMutationError] = useState<string | null>(null);
  const [expandedRunId, setExpandedRunId] = useState<string | null>(null);
  const [inspectorTarget, setInspectorTarget] = useState<{
    runId: string;
    task: TaskSummary;
  } | null>(null);

  // Handle routine query parameter for auto-opening create modal
  useEffect(() => {
    const routineParam = searchParams.get('routine');
    if (routineParam) {
      createRunModal.open(routineParam);
      // Clear the query parameter to avoid re-triggering on navigation
      setSearchParams((prev) => {
        const next = new URLSearchParams(prev);
        next.delete('routine');
        return next;
      }, { replace: true });
    }
  }, [searchParams, createRunModal, setSearchParams]);

  function handleTaskClick(runId: string, task: TaskSummary) {
    if (inspectorTarget?.runId === runId
      && (inspectorTarget.task.task_region_id ?? JSON.stringify([inspectorTarget.task.step_id, inspectorTarget.task.id]))
        === (task.task_region_id ?? JSON.stringify([task.step_id, task.id]))) {
      setInspectorTarget(null); // toggle off
    } else {
      setInspectorTarget({ runId, task });
    }
  }

  const handleToggle = useCallback((runId: string) => {
    setExpandedRunId(prev => (prev === runId ? null : runId));
  }, []);

  useEffect(() => {
    if (!mutationError) return;
    const timer = setTimeout(() => setMutationError(null), 5000);
    return () => clearTimeout(timer);
  }, [mutationError]);

  const recencyMs = recencyToMs(recencyFilter);
  const { data, isLoading, error, isFetching, refetch } = useFleet({
    search: searchQuery || undefined,
    status: statusFilter || undefined,
    repo_name: projectFilter || undefined,
    recent_hours: recencyMs === null ? undefined : recencyMs / 3600000,
    needs_input: needsInput || undefined,
    limit: pageSize,
    offset,
  });
  useEffect(() => {
    if (data && offset > 0 && data.runs.length === 0) {
      setOffset(data.total_count > 0 ? Math.floor((data.total_count - 1) / pageSize) * pageSize : 0);
    }
  }, [data, offset, setOffset]);
  const { data: routinesData } = useRoutines();
  const routineNames = new Map(routinesData?.routines?.map(r => [r.id, r.name]) ?? []);
  const startRun = useStartRun();
  const pauseRun = usePauseRun();
  const cancelRun = useCancelRun();
  const deleteRun = useDeleteRun();

  const handleMutationError = useCallback((action: string) => (err: Error) => {
    const detail = err instanceof ApiError
      ? err.message
      : 'Something went wrong';
    setMutationError(`Failed to ${action} run: ${detail}`);
  }, [setMutationError]);

  const runs = data?.runs ?? [];
  const hasFilters = !!(searchQuery || statusFilter || projectFilter || recencyFilter || needsInput);

  return (
    <div className="flex h-full">
      <div className="flex-1 min-w-0 overflow-y-auto">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-6">
          <h1 className="text-2xl font-bold text-text-primary">Runs</h1>
          <div className="flex flex-wrap items-center gap-3">
            <div className="relative">
              <input
                ref={searchInputRef}
                type="text"
                placeholder="Search runs..."
                value={searchInput}
                aria-label="Search runs"
                onChange={e => setSearchInput(e.target.value)}
                className="rounded-md border border-border bg-bg-card px-3 py-1.5 text-sm text-text-primary shadow-sm placeholder:text-text-muted focus:border-accent-purple focus:outline-none hover:border-border-hover transition-colors w-full sm:w-48"
              />
              <span className="absolute right-2 top-1/2 -translate-y-1/2 text-text-muted text-[10px] bg-bg-hover px-1 py-0.5 rounded pointer-events-none">
                &#x2318;K
              </span>
            </div>
            <RunFilters
              statusFilter={statusFilter}
              onStatusChange={value => updateFilter('status', value)}
              projectFilter={projectFilter}
              onProjectChange={value => updateFilter('project', value)}
              recencyFilter={recencyFilter}
              onRecencyChange={value => updateFilter('recency', value)}
              needsInput={needsInput}
              onNeedsInputChange={value => updateFilter('needs_input', value ? 'true' : '')}
            />
            <button
              onClick={() => createRunModal.open()}
              className="inline-flex items-center gap-1.5 px-4 py-2 text-sm font-medium text-white bg-accent-purple rounded-md hover:bg-accent-purple/80 shadow-md transition-colors"
            >
              <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2} aria-hidden="true">
                <path strokeLinecap="round" strokeLinejoin="round" d="M12 4v16m8-8H4" />
              </svg>
              New Run
            </button>
          </div>
        </div>

        <p className="mb-3 text-xs text-text-muted">Search matches run ID, repository, routine ID or name, and status. Recency uses last updated time.</p>
        {searchInput !== searchQuery && <p role="status" className="mb-3 text-sm text-text-muted">Updating search; displayed results reflect the previous query.</p>}
        {isLoading && (
          <div className="flex justify-center py-12" role="status" aria-label="Loading runs">
            <Spinner />
          </div>
        )}

        {error && (
          <div role="alert" className="rounded-md bg-status-failed/10 border border-status-failed/30 p-4">
            <p className="text-sm text-status-failed">{data ? 'Refresh failed. The results below may be stale.' : 'Runs are unavailable.'} {error instanceof ApiError ? error.message : ''}</p>
            <button className="text-sm underline" onClick={() => void refetch()}>Retry</button>
          </div>
        )}
        {data && (
          <div role="status" className="mb-4 space-y-1 text-sm text-text-secondary">
            <p>Running across fleet: {data.running_count ?? 'unavailable'} · {(!data.status_complete || (needsInput && !data.attention_complete)) ? 'Confirmed matches' : 'Matches'}: {data.total_count} · Displayed: {runs.length}</p>
            <p>Updated {new Date(data.generated_at).toLocaleString()}{isFetching ? ' · Refreshing…' : ''}. Results can change between pages.</p>
            {!data.status_complete && <p>Status unavailable for some runs; matching counts may be incomplete.</p>}
            {!data.attention_complete && <p>Decision status unavailable for {data.unknown_attention_count} run{data.unknown_attention_count === 1 ? '' : 's'} matching the other filters.{needsInput ? ' They are not included in the matches.' : ''}</p>}
          </div>
        )}

        {mutationError && (
          <div className="rounded-md bg-status-failed/10 border border-status-failed/30 p-4 mb-4 flex items-center justify-between">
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

        {!isLoading && !error && searchInput === searchQuery && data && runs.length === 0 && offset === 0 && (
          data.fleet_count === 0 ? (
            <div className="py-8 text-center text-text-muted"><p>No runs exist yet.</p><button className="text-accent-purple underline" onClick={() => createRunModal.open()}>Create a run</button></div>
          ) : !data.status_complete || (needsInput && !data.attention_complete) ? (
            <p role="status" className="py-8 text-text-muted">No confirmed matches. Some run or decision statuses are unavailable.</p>
          ) : hasFilters ? (
            <div className="py-8 text-center text-text-muted"><p>No runs match these filters.</p><button className="text-accent-purple underline" onClick={clearFilters}>Clear filters</button></div>
          ) : <p className="py-8 text-text-muted">No runs available.</p>
        )}

        <div className="space-y-2">
          {runs.map(run => (
            <RunCard
              key={run.id}
              run={run}
              routineName={routineNames.get(run.routine_id ?? '') ?? run.routine_id ?? 'Unknown routine'}
              expanded={expandedRunId === run.id}
              onToggle={() => handleToggle(run.id)}
              onStart={id => { setMutationError(null); startRun.mutate(id, { onError: handleMutationError('start') }); }}
              onPause={id => { setMutationError(null); pauseRun.mutate(id, { onError: handleMutationError('pause') }); }}
              onResume={() => setResumeTarget(run)}
              onCancel={id => { setMutationError(null); cancelRun.mutate(id, { onError: handleMutationError('cancel') }); }}
              onDelete={id => setDeleteTarget(id)}
              onTaskClick={handleTaskClick}
              loading={{
                start: startRun.isPending && startRun.variables === run.id,
                pause: pauseRun.isPending && pauseRun.variables === run.id,
                cancel: cancelRun.isPending && cancelRun.variables === run.id,
                delete: deleteRun.isPending && deleteRun.variables === run.id,
              }}
            />
          ))}
        </div>

        {data && (offset > 0 || data.has_more) && (
          <nav aria-label="Run pages" className="flex flex-wrap items-center gap-3 mt-4 text-sm">
            <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - pageSize))} className="underline disabled:opacity-40">Previous</button>
            <span>Showing {runs.length ? offset + 1 : 0}–{offset + runs.length} of {data.total_count}</span>
            <button disabled={!data.has_more} onClick={() => setOffset(offset + pageSize)} className="underline disabled:opacity-40">Next</button>
          </nav>
        )}

        <CreateRunModal open={createRunModal.isOpen} onClose={createRunModal.close} />

        <ResumeDialog
          open={!!resumeTarget}
          run={resumeTarget}
          onClose={() => setResumeTarget(null)}
        />

        <ConfirmDialog
          open={!!deleteTarget}
          title="Delete Run"
          message="Are you sure? This action cannot be undone."
          confirmLabel="Delete"
          onConfirm={() => {
            if (deleteTarget) {
              setMutationError(null);
              deleteRun.mutate(deleteTarget, { onError: handleMutationError('delete') });
              setDeleteTarget(null);
            }
          }}
          onCancel={() => setDeleteTarget(null)}
        />
      </div>
      {inspectorTarget && (
        <InspectorPanel
          task={inspectorTarget.task}
          runId={inspectorTarget.runId}
          onClose={() => setInspectorTarget(null)}
        />
      )}
    </div>
  );
}
