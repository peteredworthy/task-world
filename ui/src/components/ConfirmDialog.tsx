import { useRef } from 'react';
import { DialogFrame } from './DialogFrame';

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  message: string;
  confirmLabel?: string;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmDialog({ open, title, message, confirmLabel = 'Confirm', onConfirm, onCancel }: ConfirmDialogProps) {
  const cancelRef = useRef<HTMLButtonElement>(null);

  if (!open) return null;

  const titleId = 'confirm-dialog-title';

  return (
    <DialogFrame
      open={open}
      onClose={onCancel}
      ariaLabelledBy={titleId}
      initialFocusRef={cancelRef}
      backdropClassName="fixed inset-0 z-50 flex items-center justify-center bg-black/70"
      dialogClassName="bg-bg-card border border-border rounded-lg shadow-xl p-6 max-w-sm w-full mx-4"
    >
        <h3 id={titleId} className="text-lg font-semibold text-text-primary mb-2">{title}</h3>
        <p className="text-sm text-text-muted mb-6">{message}</p>
        <div className="flex justify-end gap-3">
          <button
            ref={cancelRef}
            onClick={onCancel}
            className="px-4 py-2 text-sm font-medium text-text-secondary bg-bg-elevated rounded-md hover:bg-bg-hover transition-colors"
          >
            Cancel
          </button>
          <button
            onClick={onConfirm}
            className="px-4 py-2 text-sm font-medium text-white bg-status-failed rounded-md hover:bg-status-failed/80 transition-colors"
          >
            {confirmLabel}
          </button>
        </div>
    </DialogFrame>
  );
}
