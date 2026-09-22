import type { ReactNode } from 'react';
import { GradeBadge } from '../GradeBadge';
import { AutoVerifyResults } from './AutoVerifyResults';
import {
  PRIORITY_LABELS,
  PRIORITY_ORDER,
  isGradeFailing,
} from './sharedUtils';
import type { AttemptSchema, ChecklistItemSchema, GradeSnapshotItem } from '../../types';

export type AttemptContentDensity = 'card' | 'inspector';

/** Render a copyable monospace prompt with the spacing used by its shell. */
export function PromptBlock({
  label,
  text,
  density = 'card',
}: {
  label: string;
  text: string;
  density?: AttemptContentDensity;
}) {
  const copyToClipboard = () => { navigator.clipboard.writeText(text); };
  const preClassName = density === 'inspector'
    ? 'text-[11px] text-text-secondary bg-bg-card border border-border rounded-md p-2 max-h-64 overflow-y-auto font-mono whitespace-pre-wrap'
    : 'text-xs text-text-secondary bg-bg-card border border-border rounded-md p-3 overflow-x-auto max-h-60 overflow-y-auto font-mono whitespace-pre-wrap';

  return (
    <div>
      <div className="flex items-center justify-between mb-1">
        <span className="text-[10px] font-semibold text-text-muted uppercase">{label}</span>
        <button
          onClick={copyToClipboard}
          className="text-[10px] text-text-muted hover:text-text-primary transition-colors"
        >
          Copy
        </button>
      </div>
      <pre className={preClassName}>{text}</pre>
    </div>
  );
}

/** Grade table for one attempt, enriched with the task checklist descriptions. */
export function AttemptGrades({
  snapshot,
  checklist,
}: {
  snapshot: GradeSnapshotItem[];
  checklist: ChecklistItemSchema[];
}) {
  if (snapshot.length === 0) return null;

  const checklistMap = new Map(checklist.map(c => [c.req_id, c]));
  const enriched = snapshot.map(gs => ({
    ...gs,
    desc: checklistMap.get(gs.req_id)?.desc ?? gs.req_id,
    priority: (checklistMap.get(gs.req_id)?.priority ?? 'expected').toLowerCase(),
  }));

  const grouped = new Map<string, typeof enriched>();
  for (const item of enriched) {
    const existing = grouped.get(item.priority);
    if (existing) existing.push(item);
    else grouped.set(item.priority, [item]);
  }

  const activePriorities = PRIORITY_ORDER.filter(p => grouped.has(p));
  if (activePriorities.length === 0) return null;

  return (
    <div className="space-y-2">
      {activePriorities.map(priority => {
        const items = grouped.get(priority) ?? [];
        const label = PRIORITY_LABELS[priority] ?? priority;
        const withGrade = items.filter(i => i.grade);

        return (
          <div key={priority} className="rounded-md border border-border bg-bg-card/40 p-2">
            <div className="flex items-center gap-2 mb-1">
              <span className="text-[11px] font-semibold text-text-secondary uppercase tracking-wide">
                {label}
              </span>
              <span className="text-[10px] text-text-muted">
                ({withGrade.length}/{items.length})
              </span>
            </div>
            <div className="space-y-1">
              {items.map(item => {
                const failing = isGradeFailing(item.grade, item.priority);
                return (
                  <div key={item.req_id} className={`rounded border px-2 py-1.5 ${failing ? 'bg-status-failed/5 border-status-failed/40' : 'bg-bg-card border-border'}`}>
                    <div className="flex items-center gap-2">
                      <span className="flex-1 text-xs text-text-secondary truncate">
                        {item.desc}
                      </span>
                      <div className="w-10 shrink-0 flex justify-end">
                        {item.grade ? (
                          <GradeBadge grade={item.grade} />
                        ) : (
                          <span className="text-text-muted text-[10px]">--</span>
                        )}
                      </div>
                    </div>
                    {(item.grade_reason || item.note) && (
                      <p className="text-[11px] text-text-muted mt-1 pl-0.5">
                        {item.grade_reason}
                        {item.grade_reason && item.note && <span className="mx-1">·</span>}
                        {item.note}
                      </p>
                    )}
                    {failing && (
                      <div className="flex justify-end mt-0.5">
                        <span className="text-[10px] font-semibold text-status-failed uppercase tracking-wide">Failed</span>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
}

/** Shared common portion of the expanded attempt body. Shell-specific content is a slot. */
export function AttemptBody({
  att,
  checklist,
  density,
  children,
}: {
  att: AttemptSchema;
  checklist: ChecklistItemSchema[];
  density: AttemptContentDensity;
  children?: ReactNode;
}) {
  const errorClassName = density === 'inspector'
    ? 'rounded bg-status-failed/10 border border-status-failed/30 px-2 py-1.5'
    : 'rounded bg-status-failed/10 border border-status-failed/30 px-2.5 py-2';
  const errorTextClassName = density === 'inspector'
    ? 'text-xs text-status-failed whitespace-pre-wrap break-words'
    : 'text-xs text-status-failed whitespace-pre-wrap';

  return (
    <>
      {att.error && (
        <div className={errorClassName}>
          <span className="text-[10px] font-semibold text-status-failed uppercase block mb-1">
            Error
          </span>
          <p className={errorTextClassName}>{att.error}</p>
        </div>
      )}

      {att.grade_snapshot.length > 0 && (
        <AttemptGrades snapshot={att.grade_snapshot} checklist={checklist} />
      )}

      {att.auto_verify_results && att.auto_verify_results.length > 0 && (
        <AutoVerifyResults results={att.auto_verify_results} />
      )}

      {children}
    </>
  );
}

/** Shared verifier feedback block with shell-specific compactness. */
export function AttemptVerifierFeedback({
  comment,
  density,
}: {
  comment: string;
  density: AttemptContentDensity;
}) {
  const className = density === 'inspector'
    ? 'rounded bg-bg-card border border-border-hover px-2 py-1.5'
    : 'rounded bg-bg-card border border-border-hover px-2.5 py-2';
  const textClassName = density === 'inspector'
    ? 'text-xs text-text-secondary whitespace-pre-wrap break-words'
    : 'text-xs text-text-secondary whitespace-pre-wrap';

  return (
    <div className={className}>
      <span className="text-[10px] font-semibold text-text-muted uppercase block mb-1">
        Verifier Feedback
      </span>
      <p className={textClassName}>
        {comment}
      </p>
    </div>
  );
}
