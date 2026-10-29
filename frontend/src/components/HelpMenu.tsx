import { useEffect, useRef, useState } from 'react';
import { apiFetch } from '../api/client';
import { startTour } from '../api/onboarding';
import { CLAIM_REVIEW_SHORTCUTS, GLOBAL_SHORTCUTS, type Shortcut } from '../shortcuts';

// The top bar's Help menu. Every item does something real: the welcome tour, Blobby's tips for
// this page, the keyboard shortcuts (from the same list the pages use), the support contact the
// server is configured with, and how ClaimGuard works.

export const OPEN_BLOBBY_EVENT = 'claimguard:open-blobby';

const HOW_IT_WORKS = [
  { title: 'Claims come in', desc: 'JSON Lines, a CSV pack or FHIR bundles are checked and turned into one claim format; a bad record is rejected on its own.' },
  { title: 'Rules decide', desc: 'Every active rule gives pass, fail, unable to assess or not applicable, with the exact fields it read as evidence.' },
  { title: 'AI explains', desc: 'Failed and uncertain findings get a short explanation grounded in that evidence. It never changes a result.' },
  { title: 'You review', desc: 'On Claims, open what needs review: confirm or dismiss each finding, edit the claim, ask the clinic, reject or sign.' },
  { title: 'Rules learn', desc: 'Repeated dismissals propose a better rule for an administrator to confirm; repeated fixes become "Often fixed by" hints.' },
  { title: 'Everything is audited', desc: 'Every rule run, explanation and decision is in a tamper-evident audit trail, written before it takes effect.' },
];

type Section = 'shortcuts' | 'how' | null;

function Keys({ keys }: { keys: string[] }) {
  return <span className="help-keys">{keys.map((key) => <kbd key={key}>{key}</kbd>)}</span>;
}

function ShortcutList({ title, items }: { title: string; items: Shortcut[] }) {
  return (
    <div className="help-shortcuts">
      <p className="help-subhead">{title}</p>
      <dl>
        {items.map((item) => (
          <div key={item.label}><dt>{item.label}</dt><dd><Keys keys={item.keys} /></dd></div>
        ))}
      </dl>
    </div>
  );
}

export default function HelpMenu() {
  const [open, setOpen] = useState(false);
  const [section, setSection] = useState<Section>(null);
  const [contact, setContact] = useState<string | null | undefined>(undefined);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const firstRef = useRef<HTMLButtonElement>(null);

  const close = (focusButton = true) => {
    setOpen(false);
    setSection(null);
    if (focusButton) buttonRef.current?.focus();
  };

  useEffect(() => {
    if (!open) return;
    firstRef.current?.focus();
    if (contact === undefined) {
      apiFetch<{ contact_email: string | null }>('/api/v1/support')
        .then((response) => setContact(response.contact_email))
        .catch(() => setContact(null));
    }
    const onPointer = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) close(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.stopPropagation(); close(); }
    };
    document.addEventListener('mousedown', onPointer);
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('mousedown', onPointer);
      document.removeEventListener('keydown', onKey, true);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const toggle = (next: Section) => setSection((current) => (current === next ? null : next));

  return (
    <div ref={rootRef} className="help-menu">
      <button ref={buttonRef} type="button" className="topbar-icon-button" aria-label="Help" aria-expanded={open}
        aria-controls="help-panel" onClick={() => (open ? close() : setOpen(true))}>
        <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
          <circle cx="9" cy="9" r="7" stroke="currentColor" strokeWidth="1.3" />
          <path d="M7 7.5a2 2 0 014 0c0 1.5-2 2-2 3.5" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
          <circle cx="9" cy="13" r=".75" fill="currentColor" />
        </svg>
      </button>

      {open && (
        <div id="help-panel" className="popover-panel help-panel" role="dialog" aria-label="Help">
          <p className="help-title">Help</p>
          <div className="help-items">
            <button ref={firstRef} type="button" onClick={() => { close(false); startTour(); }}>
              <span>Show me around</span><small>Blobby's welcome tour, about a minute</small>
            </button>
            <button type="button" onClick={() => { close(false); window.dispatchEvent(new Event(OPEN_BLOBBY_EVENT)); }}>
              <span>Tips for this page</span><small>Ask Blobby what this page is for</small>
            </button>
            <button type="button" aria-expanded={section === 'shortcuts'} onClick={() => toggle('shortcuts')}>
              <span>Keyboard shortcuts</span><small>Work faster on Claims and Claim review</small>
            </button>
            {section === 'shortcuts' && (
              <div className="help-section">
                <ShortcutList title="Everywhere" items={GLOBAL_SHORTCUTS} />
                <ShortcutList title="Claim review" items={CLAIM_REVIEW_SHORTCUTS} />
              </div>
            )}
            {contact ? (
              <a className="help-link" href={`mailto:${contact}?subject=${encodeURIComponent('ClaimGuard support')}`}>
                <span>Contact support</span><small>{contact}</small>
              </a>
            ) : (
              <p className="help-note">
                <span>Contact support</span>
                <small>{contact === undefined ? 'Loading…' : 'No support contact is set up. Ask your administrator.'}</small>
              </p>
            )}
          </div>
          <div className="help-how">
            <button type="button" aria-expanded={section === 'how'} onClick={() => toggle('how')}>
              How ClaimGuard works
              <svg width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true" className={section === 'how' ? 'is-open' : ''}>
                <path d="M2 4l4 4 4-4" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
            {section === 'how' && (
              <ol>
                {HOW_IT_WORKS.map((step) => (
                  <li key={step.title}><b>{step.title}</b><span>{step.desc}</span></li>
                ))}
              </ol>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
