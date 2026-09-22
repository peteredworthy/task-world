import { useEffect, useRef } from 'react';
import { useFocusTrap } from '../hooks/useFocusTrap';

interface DialogFrameProps {
  open: boolean;
  onClose: () => void;
  children: React.ReactNode;
  ariaLabelledBy?: string;
  initialFocusRef?: React.RefObject<HTMLElement | null>;
  closeOnEscape?: boolean;
  closeOnBackdrop?: boolean;
  backdropClassName: string;
  dialogClassName: string;
}

export function DialogFrame({
  open,
  onClose,
  children,
  ariaLabelledBy,
  initialFocusRef,
  closeOnEscape = true,
  closeOnBackdrop = true,
  backdropClassName,
  dialogClassName,
}: DialogFrameProps) {
  const dialogRef = useRef<HTMLDivElement>(null);

  useFocusTrap(dialogRef, open);

  useEffect(() => {
    if (!open) return;

    initialFocusRef?.current?.focus();

    function handleKeyDown(event: KeyboardEvent) {
      if (closeOnEscape && event.key === 'Escape') onClose();
    }

    document.addEventListener('keydown', handleKeyDown);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';

    return () => {
      document.removeEventListener('keydown', handleKeyDown);
      document.body.style.overflow = previousOverflow;
    };
  }, [closeOnEscape, initialFocusRef, onClose, open]);

  if (!open) return null;

  return (
    <div
      className={backdropClassName}
      onClick={closeOnBackdrop ? onClose : undefined}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={ariaLabelledBy}
        className={dialogClassName}
        onClick={event => event.stopPropagation()}
      >
        {children}
      </div>
    </div>
  );
}
