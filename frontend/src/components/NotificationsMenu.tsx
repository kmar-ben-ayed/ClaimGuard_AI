import { useEffect, useRef, useState, type ReactNode } from 'react';
import ShieldLoader from './ShieldLoader';
import { describeAuditEvent, getAuditEvents, type BackendAuditEvent } from '../api/audit';
import { displayName, timeAgo } from '../api/claimCards';
import { friendlyError, isAbort } from '../api/errors';

// ── Notifications ──────────────────────────────────────────────────────────
// Recent activity from the audit log, newest first. Per-rule engine results
// are left out (every claim produces one per rule); reviewer decisions, AI
// explanations and ingestion events remain. "Unread" means newer than the
// last time this panel was opened in this browser session.

type Kind = 'security' | 'access' | 'ai' | 'review' | 'data' | 'rules' | 'audit';

/** Which family an event belongs to, for its icon and colour. */
function kindOf(eventType: string): Kind {
  if (/refused|failed|break_glass|uncleanly|integrity/.test(eventType)) return 'security';
  if (/login|logout|password|user_|session|two_step|invitation/.test(eventType)) return 'access';
  if (/^ai_|explanation|model/.test(eventType)) return 'ai';
  if (/human_decision|claim_decision|corrected|escalated|override|review/.test(eventType)) return 'review';
  if (/job_|ingest|evidence|document|upload/.test(eventType)) return 'data';
  if (/rule|learning|draft|proposal|activated|official/.test(eventType)) return 'rules';
  return 'audit';
}

const KIND_ICON: Record<Kind, ReactNode> = {
  security: <path d="M8 1.8l5.2 2v4c0 3.1-2.2 5.6-5.2 6.4-3-.8-5.2-3.3-5.2-6.4v-4L8 1.8zM8 5.5v3M8 10.6v.2" />,
  access: <><circle cx="8" cy="5.6" r="2.6" /><path d="M3 13.5c.6-2.4 2.6-3.9 5-3.9s4.4 1.5 5 3.9" /></>,
  ai: <path d="M8 2l1.3 3.4L12.7 6.7 9.3 8 8 11.4 6.7 8 3.3 6.7l3.4-1.3L8 2zM12.5 10.5l.6 1.4 1.4.6-1.4.6-.6 1.4-.6-1.4-1.4-.6 1.4-.6.6-1.4z" />,
  review: <><path d="M8 1.8l5.2 2v4c0 3.1-2.2 5.6-5.2 6.4-3-.8-5.2-3.3-5.2-6.4v-4L8 1.8z" /><path d="M5.8 8l1.6 1.6 3-3.2" /></>,
  data: <><path d="M4.5 11.5a3 3 0 01-.4-6A4 4 0 0111.8 5a2.8 2.8 0 01.2 5.6" /><path d="M8 7.5v6M5.9 9.5L8 7.4l2.1 2.1" /></>,
  rules: <><rect x="2.8" y="2.3" width="10.4" height="11.4" rx="1.8" /><path d="M5.5 5.8h5M5.5 8.4h5M5.5 11h3" /></>,
  audit: <><rect x="3" y="7" width="10" height="6.6" rx="1.6" /><path d="M5.4 7V5.2a2.6 2.6 0 015.2 0V7" /></>,
};

/** The audit event's target, shown only when it is a claim a reviewer would recognise:
 * internal targets ("api", "ai", "user:<hash>") mean nothing on screen. */
function claimLabel(target: string | null | undefined): string | null {
  if (!target) return null;
  if (target.includes(':') || ['api', 'ai', 'system', 'engine'].includes(target.toLowerCase())) return null;
  return target;
}

const SEEN_KEY = 'cg-notifications-seen';
const LIMIT = 8;

function readSeen(): number {
  try {
    return Number(sessionStorage.getItem(SEEN_KEY)) || 0;
  } catch {
    return 0;
  }
}

function storeSeen(at: number) {
  try {
    sessionStorage.setItem(SEEN_KEY, String(at));
  } catch {
    // Not remembered; everything shows as read once the panel closes.
  }
}

export default function NotificationsMenu({ onOpenAudit }: { onOpenAudit: () => void }) {
  const [open, setOpen] = useState(false);
  const [events, setEvents] = useState<BackendAuditEvent[] | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [seen, setSeen] = useState(readSeen);
  const ref = useRef<HTMLDivElement>(null);

  // Loaded on mount for the unread marker, and again each time the panel opens.
  useEffect(() => {
    const controller = new AbortController();
    getAuditEvents(200, controller.signal)
      .then((response) => {
        const recent = response.events
          .filter((event) => event.event_type !== 'rule_execution')
          .sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp))
          .slice(0, LIMIT);
        setEvents(recent);
        setFailed(null);
      })
      .catch((cause: unknown) => {
        if (isAbort(cause)) return;
        setFailed(friendlyError(cause, 'Recent activity could not be loaded.'));
      });
    return () => controller.abort();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const close = (event: MouseEvent) => {
      if (!ref.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', close);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', close);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  // However the panel closes, what it showed counts as read.
  const wasOpen = useRef(false);
  useEffect(() => {
    if (wasOpen.current && !open) {
      const now = Date.now();
      storeSeen(now);
      setSeen(now);
    }
    wasOpen.current = open;
  }, [open]);

  const unread = (events ?? []).filter((event) => Date.parse(event.timestamp) > seen).length;

  // The same event from the same actor several times in a row reads as one line, "×3".
  const rows: Array<{ event: BackendAuditEvent; title: string; times: number; isNew: boolean }> = [];
  for (const event of events ?? []) {
    const title = describeAuditEvent(event);
    const isNew = Date.parse(event.timestamp) > seen;
    const last = rows[rows.length - 1];
    if (last && last.title === title && last.event.actor === event.actor && claimLabel(last.event.claim_id) === claimLabel(event.claim_id)) {
      last.times += 1;
      last.isNew = last.isNew || isNew;
    } else {
      rows.push({ event, title, times: 1, isNew });
    }
  }

  return (
    <div ref={ref} className="notifications">
      <button
        type="button"
        className="topbar-icon-button"
        aria-label={unread ? `Notifications, ${unread} new` : 'Notifications'}
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
          <path d="M9 2a5 5 0 00-5 5v3L2.5 12.5h13L14 10V7a5 5 0 00-5-5z" stroke="currentColor" strokeWidth="1.3" />
          <path d="M7 14a2 2 0 004 0" stroke="currentColor" strokeWidth="1.3" />
        </svg>
        {unread > 0 && <span className="notifications-count" aria-hidden="true">{unread}</span>}
      </button>

      {open && (
        <div className="notifications-panel" role="dialog" aria-label="Notifications">
          <div className="notifications-heading">
            <span>Recent activity</span>
            {unread > 0 && <span className="notifications-new-pill">{unread} new</span>}
          </div>
          {failed ? (
            <p className="notifications-empty is-error">{failed}</p>
          ) : events === null ? (
            <ShieldLoader label="Loading recent activity…" inline />
          ) : rows.length === 0 ? (
            <p className="notifications-empty">No activity yet.</p>
          ) : (
            <ul>
              {rows.map(({ event, title, times, isNew }) => {
                const kind = kindOf(event.event_type);
                const claim = claimLabel(event.claim_id);
                return (
                  <li key={event.index} className={isNew ? 'is-new' : undefined}>
                    <span className={`notifications-icon is-${kind}`} aria-hidden="true">
                      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
                        {KIND_ICON[kind]}
                      </svg>
                    </span>
                    <span className="notifications-body">
                      <span className="notifications-title">
                        {title}
                        {times > 1 && <span className="notifications-times">×{times}</span>}
                      </span>
                      <span className="notifications-meta">
                        {claim && <span className="mono">{claim}</span>}
                        <span>{displayName(event.actor)} · {timeAgo(new Date(event.timestamp))}</span>
                      </span>
                    </span>
                    {isNew && <span className="notifications-dot" aria-label="new" />}
                  </li>
                );
              })}
            </ul>
          )}
          <button
            type="button"
            className="notifications-all"
            onClick={() => {
              setOpen(false);
              onOpenAudit();
            }}
          >
            Open the audit trail
            <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M3 8h10M9 4l4 4-4 4" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </button>
        </div>
      )}
    </div>
  );
}
