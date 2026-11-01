import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';

/* App-styled replacement for window.confirm. Wrap the app in <ConfirmProvider>, then:

     const confirm = useConfirm();
     if (!(await confirm({ title: 'Stop R016?', message: '…', confirmLabel: 'Stop rule', tone: 'danger' }))) return;

   Esc or Cancel answers no; focus starts on Cancel for risky actions so Enter never destroys
   by accident, and returns to where it was when the dialog closes. */

export interface ConfirmOptions {
  title: string;
  message?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: 'danger' | 'default';
}

type Pending = ConfirmOptions & { resolve: (ok: boolean) => void };

const ConfirmContext = createContext<(options: ConfirmOptions) => Promise<boolean>>(
  (options) => Promise.resolve(window.confirm(options.title)),
);

export function useConfirm() {
  return useContext(ConfirmContext);
}

export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [pending, setPending] = useState<Pending | null>(null);
  const confirm = useCallback(
    (options: ConfirmOptions) => new Promise<boolean>((resolve) => setPending({ ...options, resolve })),
    [],
  );
  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      {pending && (
        <ConfirmDialog
          {...pending}
          onClose={(ok) => {
            pending.resolve(ok);
            setPending(null);
          }}
        />
      )}
    </ConfirmContext.Provider>
  );
}

function ConfirmDialog({
  title,
  message,
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  tone = 'default',
  onClose,
}: ConfirmOptions & { onClose: (ok: boolean) => void }) {
  const cancelRef = useRef<HTMLButtonElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    (tone === 'danger' ? cancelRef : confirmRef).current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        onClose(false);
      }
      if (event.key === 'Tab' && dialogRef.current) {
        // Keep focus inside the two buttons.
        const buttons = [cancelRef.current, confirmRef.current].filter(Boolean) as HTMLElement[];
        const index = buttons.indexOf(document.activeElement as HTMLElement);
        event.preventDefault();
        buttons[(index + (event.shiftKey ? -1 : 1) + buttons.length) % buttons.length]?.focus();
      }
    };
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('keydown', onKey, true);
      previous?.focus?.();
    };
  }, [onClose, tone]);

  return (
    <div className="cg-confirm-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(false); }}>
      <div
        ref={dialogRef}
        className={`cg-confirm is-${tone}`}
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="cg-confirm-title"
        aria-describedby={message ? 'cg-confirm-message' : undefined}
      >
        <span className="cg-confirm-icon" aria-hidden="true">
          {tone === 'danger' ? (
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
              <path d="M10.3 3.9L2.6 17.3A2 2 0 004.3 20.3h15.4a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" />
              <path d="M12 9v4.5M12 16.6v.4" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" />
            </svg>
          ) : (
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
              <circle cx="12" cy="12" r="9" stroke="currentColor" strokeWidth="1.6" />
              <path d="M12 11v5.5M12 7.6v.4" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" />
            </svg>
          )}
        </span>
        <h2 id="cg-confirm-title" className="cg-confirm-title">{title}</h2>
        {message && <div id="cg-confirm-message" className="cg-confirm-message">{message}</div>}
        <div className="cg-confirm-actions">
          <button ref={cancelRef} type="button" className="cg-confirm-cancel" onClick={() => onClose(false)}>
            {cancelLabel}
          </button>
          <button ref={confirmRef} type="button" className="cg-confirm-ok" onClick={() => onClose(true)}>
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
