import { useState } from 'react';

/* A load failure, said plainly, with a way to try again. Used by every workspace page instead
   of a bare red line. `compact` fits inside a card; the default fills a page section. */
export default function ErrorState({
  title = 'Something went wrong',
  message,
  onRetry,
  compact = false,
}: {
  title?: string;
  message: string;
  onRetry?: () => void;
  compact?: boolean;
}) {
  const [spinning, setSpinning] = useState(false);
  const retry = () => {
    if (!onRetry) return;
    setSpinning(true);
    window.setTimeout(() => setSpinning(false), 700);
    onRetry();
  };
  return (
    <div className={`cg-error${compact ? ' is-compact' : ''}`} role="alert">
      <span className="cg-error-icon" aria-hidden="true">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
          <path d="M12 2.5l7.5 2.8v6.1c0 4.6-3.1 8.4-7.5 9.6-4.4-1.2-7.5-5-7.5-9.6V5.3L12 2.5z" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" />
          <path d="M12 8v4.5M12 15.6v.4" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" />
        </svg>
      </span>
      <div className="cg-error-text">
        <strong>{title}</strong>
        <p>{message}</p>
      </div>
      {onRetry && (
        <button type="button" className="cg-error-retry" onClick={retry}>
          <svg className={spinning ? 'is-spinning' : undefined} width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M13.5 8a5.5 5.5 0 11-1.6-3.9M13.5 2.5v3h-3" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          Try again
        </button>
      )}
    </div>
  );
}
