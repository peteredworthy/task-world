import type { ReactNode } from 'react';
import type { FanOutChildSummary } from '../../types';
import { filenameFromPath } from './taskDisplayShared';

type FanOutChildDensity = 'card' | 'inspector';

export function FanOutProgressSummary({ childTasks }: { childTasks: FanOutChildSummary[] }) {
  const completedCount = childTasks.filter(t => t.status === 'completed').length;
  const failedCount = childTasks.filter(t => t.status === 'failed').length;

  return (
    <>
      {completedCount}/{childTasks.length} complete
      {failedCount > 0 && <span className="text-status-failed ml-1">({failedCount} failed)</span>}
    </>
  );
}

export function FanOutChildHeader({
  child,
  detailInput,
  density,
  isExpanded,
  onToggle,
  statusIndicator,
}: {
  child: FanOutChildSummary;
  detailInput?: string | null;
  density: FanOutChildDensity;
  isExpanded: boolean;
  onToggle: () => void;
  statusIndicator: ReactNode;
}) {
  const rowPadding = density === 'card' ? 'px-2.5 py-1.5' : 'px-2 py-1.5';
  const status = detailInput
    ? filenameFromPath(detailInput)
    : child.fan_out_input
      ? filenameFromPath(child.fan_out_input)
      : child.title;

  return (
    <button
      onClick={onToggle}
      className={`w-full text-left ${rowPadding} hover:bg-bg-hover/30 transition-colors`}
      aria-expanded={isExpanded}
    >
      <div className="flex items-center gap-2">
        {statusIndicator}
        <span className="text-xs text-text-primary truncate flex-1 min-w-0" title={child.title}>
          {status}
        </span>
        {child.current_attempt > 1 && (
          <span className="text-[10px] text-status-paused font-mono shrink-0">
            x{child.current_attempt}
          </span>
        )}
        <svg
          className={'h-3 w-3 text-text-muted shrink-0 transition-transform ' + (isExpanded ? 'rotate-90' : '')}
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
          strokeWidth={2}
        >
          <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
        </svg>
      </div>
    </button>
  );
}

export function FanOutChildMetadata({ child }: { child: FanOutChildSummary }) {
  return (
    <>
      {child.fan_out_input && (
        <div className="rounded border border-border bg-bg-card/40 px-2 py-1.5">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-text-muted">Input</div>
          <div className="mt-0.5 break-all font-mono text-[11px] text-text-secondary">{child.fan_out_input}</div>
        </div>
      )}
      {child.fan_out_output && (
        <div className="rounded border border-border bg-bg-card/40 px-2 py-1.5">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-text-muted">Output</div>
          <div className="mt-0.5 break-all font-mono text-[11px] text-text-secondary">{child.fan_out_output}</div>
        </div>
      )}
      {child.is_synthetic && !child.id ? (
        <div className="rounded border border-border bg-bg-card/40 px-2 py-1.5">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-text-muted">History</div>
          <p className="mt-0.5 text-xs text-text-muted italic">
            Historical fan-out child reconstructed from routine inputs. Agent output and per-child grades were not persisted for this run.
          </p>
        </div>
      ) : null}
    </>
  );
}
