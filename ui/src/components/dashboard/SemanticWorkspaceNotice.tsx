import type { GraphSemanticWorkspaceIssue } from '../../types';

export function SemanticWorkspaceNotice({
  issues,
  status,
  isPending = false,
  isFetching = false,
  isError = false,
}: {
  issues: GraphSemanticWorkspaceIssue[];
  status?: 'complete' | 'partial';
  isPending?: boolean;
  isFetching?: boolean;
  isError?: boolean;
}) {
  const isUnavailable = isError || (!isPending && !isFetching && status === undefined);
  const isStale = isUnavailable || isFetching;
  if (issues.length === 0 && isUnavailable) {
    return (
      <section role="alert" aria-label="Agent workspace status is unavailable"
        className="mb-6 rounded-md border border-status-paused/30 bg-status-paused/10 px-4 py-3">
        <p className="text-sm font-medium text-status-paused">Agent workspace status is unavailable</p>
        <p className="mt-1 text-xs text-text-secondary">
          Workspace ownership could not be checked. Cleanup may require attention.
        </p>
      </section>
    );
  }
  if (issues.length === 0 && status !== 'partial') {
    if (!isPending && !isFetching) return null;
    return <p role="status" className="mb-6 text-xs text-text-secondary">Checking agent workspace status…</p>;
  }
  return (
    <>
      {issues.map((issue) => {
        const title = isStale ? 'Last known agent workspace issue' : 'Agent workspace needs attention';
        return (
          <section key={issue.ownership_id} role="alert" aria-label={title}
            className="mb-6 rounded-md border border-status-paused/30 bg-status-paused/10 px-4 py-3">
            <p className="text-sm font-medium text-status-paused">{title}</p>
            {isUnavailable && <p className="mt-1 text-xs text-text-secondary">
              Workspace status could not be refreshed; this is the last known issue.
            </p>}
            {!isUnavailable && isFetching && <p className="mt-1 text-xs text-text-secondary">
              Checking whether this last known issue has changed.
            </p>}
            <p className="mt-1 break-words text-xs text-text-secondary">{issue.reason}</p>
            <p className="mt-1 break-all text-xs text-text-secondary">Workspace: {issue.checkout}</p>
          </section>
        );
      })}
      {status === 'partial' && (
        <section role="alert" aria-label="Agent workspace status is incomplete"
          className="mb-6 rounded-md border border-status-paused/30 bg-status-paused/10 px-4 py-3">
          <p className="text-sm font-medium text-status-paused">Agent workspace status is incomplete</p>
          <p className="mt-1 text-xs text-text-secondary">
            The workspace history could not be fully checked. Other cleanup may require attention.
          </p>
        </section>
      )}
    </>
  );
}
