import { useRef, useState } from 'react';
import { ConfirmDialog } from '../ConfirmDialog';
import { DialogFrame } from '../DialogFrame';
import { Spinner } from '../Spinner';
import { useCancelRun } from '../../hooks/useApi';
import { useResolveTaskUnit } from '../../hooks/useTaskUnitResolution';
import type { PendingAction, TaskUnitExhaustedDetails } from '../../types/clarifications';

interface TaskUnitExhaustedDialogProps {
  open: boolean;
  onClose: () => void;
  pendingAction: PendingAction;
  runId: string;
}

type Confirmation = 'accept' | 'cancel' | null;

/** Read the action's details, which the server shapes for exhausted task units. */
function taskUnitExhaustedDetails(action: PendingAction): TaskUnitExhaustedDetails | null {
  const details = action.details;
  if (!details || typeof details.unit_id !== 'string') return null;
  return {
    unit_id: details.unit_id,
    title: typeof details.title === 'string' ? details.title : null,
    revision: Number(details.revision ?? 0),
    revision_budget: Number(details.revision_budget ?? 0),
    current_candidate_id: String(details.current_candidate_id ?? ''),
    findings: Array.isArray(details.findings) ? details.findings.map(String) : [],
    actions: ['extend', 'accept', 'cancel'],
  };
}

export function TaskUnitExhaustedDialog({
  open,
  onClose,
  pendingAction,
  runId,
}: TaskUnitExhaustedDialogProps) {
  const details = taskUnitExhaustedDetails(pendingAction);
  const resolve = useResolveTaskUnit(runId, details?.unit_id ?? '');
  const cancelRun = useCancelRun();
  const guidanceRef = useRef<HTMLTextAreaElement>(null);
  const [extension, setExtension] = useState(2);
  const [guidance, setGuidance] = useState('');
  const [reason, setReason] = useState('');
  const [confirmation, setConfirmation] = useState<Confirmation>(null);

  if (!open || !details) return null;

  const isPending = resolve.isPending || cancelRun.isPending;
  const titleId = 'task-unit-exhausted-title';
  const taskLabel = details.title || pendingAction.task_id;
  const error = resolve.error ?? cancelRun.error;

  async function handleExtend() {
    if (isPending) return;
    try {
      await resolve.mutateAsync({
        action: 'extend',
        budget_extension: extension,
        guidance: guidance.trim() || undefined,
      });
      onClose();
    } catch {
      // Error is shown from mutation state.
    }
  }

  async function handleAccept() {
    setConfirmation(null);
    try {
      await resolve.mutateAsync({ action: 'accept', reason: reason.trim() || undefined });
      onClose();
    } catch {
      // Error is shown from mutation state.
    }
  }

  async function handleCancelRun() {
    setConfirmation(null);
    try {
      await cancelRun.mutateAsync(runId);
      onClose();
    } catch {
      // Error is shown from mutation state.
    }
  }

  return (
    <>
      <DialogFrame
        open={open}
        onClose={isPending ? () => undefined : onClose}
        ariaLabelledBy={titleId}
        initialFocusRef={guidanceRef}
        closeOnEscape={!isPending && confirmation === null}
        closeOnBackdrop={!isPending}
        backdropClassName="fixed inset-0 z-50 flex items-center justify-center bg-black/70"
        dialogClassName="bg-bg-card border border-border rounded-lg shadow-xl p-6 max-w-xl w-full mx-4 max-h-[90vh] overflow-y-auto"
      >
        <h2 id={titleId} className="text-lg font-semibold text-text-primary">
          Task needs a decision
        </h2>
        <p className="text-sm text-text-muted mt-1">
          {taskLabel} used {details.revision} of {details.revision_budget} attempts without
          passing review.
        </p>

        {details.findings.length > 0 && (
          <div className="mt-4">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-text-muted">
              Latest findings
            </h3>
            <ul className="mt-1 space-y-1 text-sm text-text-secondary list-disc pl-5">
              {details.findings.map((finding, index) => (
                <li key={index} className="break-words">{finding}</li>
              ))}
            </ul>
          </div>
        )}

        <section className="mt-5 rounded-md border border-border p-4">
          <h3 className="text-sm font-semibold text-text-primary">Give it more attempts</h3>
          <label className="mt-2 flex items-center gap-2 text-sm text-text-secondary">
            Extra attempts
            <input
              type="number"
              min={1}
              max={10}
              value={extension}
              onChange={(event) =>
                setExtension(Math.min(10, Math.max(1, Number(event.target.value) || 1)))
              }
              className="w-16 rounded-md border border-border bg-bg-primary px-2 py-1 text-sm text-text-primary"
            />
          </label>
          <textarea
            ref={guidanceRef}
            value={guidance}
            onChange={(event) => setGuidance(event.target.value)}
            placeholder="Guidance for the next attempts (optional)"
            aria-label="Guidance for the next attempts"
            rows={3}
            maxLength={4000}
            className="mt-2 w-full rounded-md border border-border bg-bg-primary px-3 py-2 text-sm text-text-primary resize-none"
          />
          <button
            type="button"
            onClick={handleExtend}
            disabled={isPending}
            className="mt-2 px-4 py-2 text-sm font-medium text-white bg-accent-purple rounded-md hover:bg-accent-purple/90 disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-1.5"
          >
            {resolve.isPending ? <Spinner className="h-3.5 w-3.5" /> : null}
            Extend by {extension}
          </button>
        </section>

        <section className="mt-3 rounded-md border border-border p-4">
          <h3 className="text-sm font-semibold text-text-primary">Accept it as it is</h3>
          <textarea
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            placeholder="Why the current candidate is acceptable (optional)"
            aria-label="Reason for accepting"
            rows={2}
            maxLength={4000}
            className="mt-2 w-full rounded-md border border-border bg-bg-primary px-3 py-2 text-sm text-text-primary resize-none"
          />
          <button
            type="button"
            onClick={() => setConfirmation('accept')}
            disabled={isPending}
            className="mt-2 px-4 py-2 text-sm font-medium text-text-primary bg-bg-elevated rounded-md hover:bg-bg-hover disabled:opacity-50 disabled:cursor-not-allowed"
          >
            Accept candidate…
          </button>
        </section>

        {error && (
          <p role="alert" className="mt-3 text-sm text-status-failed">
            {error instanceof Error ? error.message : 'The action failed.'}
          </p>
        )}

        <div className="mt-5 flex justify-between">
          <button
            type="button"
            onClick={() => setConfirmation('cancel')}
            disabled={isPending}
            className="px-4 py-2 text-sm font-medium text-status-failed rounded-md hover:bg-status-failed/10 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            Cancel run…
          </button>
          <button
            type="button"
            onClick={onClose}
            disabled={isPending}
            className="px-4 py-2 text-sm font-medium text-text-secondary bg-bg-elevated rounded-md hover:bg-bg-hover disabled:opacity-50"
          >
            Decide later
          </button>
        </div>
      </DialogFrame>

      <ConfirmDialog
        open={confirmation === 'accept'}
        title="Accept the current candidate?"
        message={`${taskLabel} will be marked accepted with ${details.current_candidate_id} even though its last review failed, and the next step will start. This cannot be undone.`}
        confirmLabel="Accept candidate"
        onConfirm={handleAccept}
        onCancel={() => setConfirmation(null)}
      />
      <ConfirmDialog
        open={confirmation === 'cancel'}
        title="Cancel the run?"
        message="Every task in this run stops, and a cancelled run cannot be resumed."
        confirmLabel="Cancel run"
        onConfirm={handleCancelRun}
        onCancel={() => setConfirmation(null)}
      />
    </>
  );
}
