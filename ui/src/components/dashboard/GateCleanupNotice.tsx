import type { GraphGateCleanupIssue } from '../../types';

export function GateCleanupNotice({
  issue,
  status,
  isPending = false,
  isFetching = false,
  isError = false,
}: {
  issue: GraphGateCleanupIssue | null;
  status?: 'complete' | 'partial';
  isPending?: boolean;
  isFetching?: boolean;
  isError?: boolean;
}) {
  const isUnavailable = isError || (!isPending && !isFetching && status === undefined);
  if (!issue && isUnavailable) {
    return (
      <section
        role="alert"
        aria-label="Validation status is unavailable"
        className="mb-6 rounded-md border border-status-paused/30 bg-status-paused/10 px-4 py-3"
      >
        <p className="text-sm font-medium text-status-paused">Validation status is unavailable</p>
        <p className="mt-1 text-xs text-text-secondary">
          Validation status could not be checked. A cleanup issue may require attention.
        </p>
      </section>
    );
  }
  if (!issue && status !== 'partial') {
    if (!isPending && !isFetching) return null;
    return <p role="status" className="mb-6 text-xs text-text-secondary">Checking validation status…</p>;
  }
  if (!issue) {
    return (
      <section
        role="alert"
        aria-label="Validation status is incomplete"
        className="mb-6 rounded-md border border-status-paused/30 bg-status-paused/10 px-4 py-3"
      >
        <p className="text-sm font-medium text-status-paused">Validation status is incomplete</p>
        <p className="mt-1 text-xs text-text-secondary">
          The current validation history could not be fully checked. A cleanup issue may require attention.
        </p>
      </section>
    );
  }
  const cleanupDenied = issue.state === 'cleanup_denied';
  const isStale = isUnavailable || isFetching;
  const title = isStale
    ? `Last known validation ${cleanupDenied ? 'cleanup' : 'workspace'} issue`
    : cleanupDenied ? 'Validation cleanup is waiting' : 'Validation workspace is waiting';
  return (
    <section
      role="alert"
      aria-label={title}
      className="mb-6 rounded-md border border-status-paused/30 bg-status-paused/10 px-4 py-3"
    >
      <p className="text-sm font-medium text-status-paused">{title}</p>
      {isUnavailable && (
        <p className="mt-1 text-xs text-text-secondary">
          Validation status could not be refreshed; this is the last known issue.
        </p>
      )}
      {!isUnavailable && isFetching && (
        <p className="mt-1 text-xs text-text-secondary">
          Checking whether this last known issue has changed.
        </p>
      )}
      {cleanupDenied && (
        <p className="mt-1 text-xs text-text-secondary">
          {isStale ? 'At the last check, the' : 'The'} {issue.phase ? `${issue.phase} ` : ''}gate could not stop its processes.
          {isStale ? ' The run may still be waiting for them to exit.' : ' The run is waiting until they have exited.'}
        </p>
      )}
      <p className="mt-1 break-words text-xs text-text-secondary">
        {issue.reason}
        {issue.process_group_id !== null && <> (process group {issue.process_group_id})</>}
      </p>
      {!cleanupDenied && issue.checkout && (
        <p className="mt-1 break-all text-xs text-text-secondary">Workspace: {issue.checkout}</p>
      )}
      {status === 'partial' && (
        <p className="mt-1 text-xs text-text-secondary">
          Other validation history could not be fully checked{isStale ? ' at the last successful read' : ''}.
        </p>
      )}
    </section>
  );
}
