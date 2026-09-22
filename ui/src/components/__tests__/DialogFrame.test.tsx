import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ConfirmDialog } from '../ConfirmDialog';
import { DialogFrame } from '../DialogFrame';

afterEach(() => {
  cleanup();
  document.body.style.overflow = '';
});

describe('ConfirmDialog shared dialog frame', () => {
  it('focuses Cancel and keeps keyboard focus inside the dialog', async () => {
    const user = userEvent.setup();

    render(
      <ConfirmDialog
        open
        title="Delete item"
        message="This cannot be undone."
        confirmLabel="Delete"
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />,
    );

    const cancel = screen.getByRole('button', { name: 'Cancel' });
    const confirm = screen.getByRole('button', { name: 'Delete' });
    expect(cancel).toHaveFocus();

    await user.tab();
    expect(confirm).toHaveFocus();
    await user.tab();
    expect(cancel).toHaveFocus();
    await user.tab({ shift: true });
    expect(confirm).toHaveFocus();
  });

  it('calls the action handlers for confirm and cancel', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onCancel = vi.fn();

    render(
      <ConfirmDialog
        open
        title="Delete item"
        message="This cannot be undone."
        onConfirm={onConfirm}
        onCancel={onCancel}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Confirm' }));
    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(onConfirm).toHaveBeenCalledOnce();
    expect(onCancel).toHaveBeenCalledOnce();
  });

  it('closes on Escape and backdrop clicks but not content clicks', async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();

    render(
      <ConfirmDialog
        open
        title="Delete item"
        message="This cannot be undone."
        onConfirm={vi.fn()}
        onCancel={onCancel}
      />,
    );

    const dialog = screen.getByRole('dialog');
    await user.click(dialog);
    expect(onCancel).not.toHaveBeenCalled();

    await user.keyboard('{Escape}');
    expect(onCancel).toHaveBeenCalledOnce();

    await user.click(dialog.parentElement!);
    expect(onCancel).toHaveBeenCalledTimes(2);
  });

  it('locks body scrolling and restores it when unmounted', () => {
    document.body.style.overflow = 'auto';
    const { unmount } = render(
      <ConfirmDialog
        open
        title="Delete item"
        message="This cannot be undone."
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />,
    );

    expect(document.body.style.overflow).toBe('hidden');
    unmount();
    expect(document.body.style.overflow).toBe('auto');
  });

  it('lets callers preserve a non-dismissible Escape policy', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();

    render(
      <DialogFrame
        open
        onClose={onClose}
        closeOnEscape={false}
        backdropClassName="backdrop"
        dialogClassName="content"
      >
        <button type="button">Revert step</button>
      </DialogFrame>,
    );

    await user.keyboard('{Escape}');
    expect(onClose).not.toHaveBeenCalled();

    await user.click(screen.getByRole('dialog').parentElement!);
    expect(onClose).toHaveBeenCalledOnce();
  });
});
