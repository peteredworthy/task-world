/** Display auto-verify check results. */
export function AutoVerifyResults({ results }: { results: Record<string, unknown>[] }) {
  return (
    <div className="rounded-md border border-border bg-bg-card/40 p-2">
      <h5 className="text-[11px] font-semibold text-text-secondary uppercase tracking-wide mb-1.5">
        Auto-Verify Checks
      </h5>
      <div className="space-y-1">
        {results.map((r, i) => {
          const passed = r.passed as boolean;
          const itemId = (r.item_id as string) ?? `check-${i}`;
          const cmd = r.cmd as string | undefined;
          const exitCode = r.exit_code as number | undefined;
          const output = r.output as string | undefined;

          return (
            <div key={itemId} className={'rounded border px-2 py-1.5 text-xs ' + (passed ? 'bg-bg-card border-border' : 'bg-status-failed/5 border-status-failed/20')}>
              <div className="flex items-center gap-2">
                <span className="font-medium text-text-primary truncate">{itemId}</span>
                <span className={'ml-auto inline-flex min-w-12 items-center justify-center rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ' + (passed ? 'bg-status-completed/15 text-status-completed' : 'bg-status-failed/15 text-status-failed')}>
                  {passed ? 'Pass' : 'Fail'}
                </span>
              </div>
              {cmd && <code className="text-text-muted text-[10px] block mt-0.5 truncate">{cmd}</code>}
              {!passed && exitCode !== undefined && (
                <div className="text-[10px] text-text-muted mt-0.5">exit code {exitCode}</div>
              )}
              {!passed && output && (
                <pre className="text-[10px] text-text-muted mt-1 whitespace-pre-wrap max-h-24 overflow-y-auto font-mono">{output}</pre>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
