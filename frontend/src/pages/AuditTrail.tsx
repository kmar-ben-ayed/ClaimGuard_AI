import { useEffect, useRef, useState } from 'react';
import { describeAuditEvent, getAuditEvents, verifyAudit, type BackendAuditEvent } from '../api/audit';
import ShieldLoader from '../components/ShieldLoader';
import { useRealtime, type RealtimeEvent } from '../hooks/useRealtime';
import '../styles/audit-trail.css';

const EVENT_CONFIG: Record<string, { color: string; bg: string }> = {
  CLAIM_RECEIVED: { color: 'var(--accent)', bg: 'var(--accent-subtle)' },
  RUN_STARTED: { color: 'var(--status-review-ink)', bg: 'var(--status-review-bg)' },
  RUN_COMPLETED: { color: 'var(--status-pass-ink)', bg: 'var(--status-pass-bg)' },
  RULE_EVALUATED: { color: 'var(--status-uta-ink)', bg: 'var(--status-uta-bg)' },
  REVIEW_OPENED: { color: 'var(--status-na-ink)', bg: 'var(--status-na-bg)' },
  REVIEW_ACTION: { color: 'var(--status-fail-ink)', bg: 'var(--status-fail-bg)' },
  EVIDENCE_SEARCH: { color: 'var(--accent)', bg: 'var(--accent-subtle)' },
  EVIDENCE_DOCUMENT: { color: 'var(--status-na-ink)', bg: 'var(--status-na-bg)' },
};

type AuditEvent = {
  id: string;
  index: number;
  time: string;
  date: string;
  event: string;
  actor: string;
  actorType: 'human' | 'system';
  claimId: string | null;
  runId: string | null;
  ruleId: string | null;
  ruleVersion: string | null;
  detail: string;
  reason: string | null;
  note: string | null;
  eventHash: string;
};

function toAuditEvent(event: BackendAuditEvent): AuditEvent {
  const timestamp = new Date(event.timestamp);
  const payload = event.payload;
  const status = typeof payload.status === 'string' ? payload.status : '';
  const ruleId = typeof payload.rule_id === 'string' ? payload.rule_id : null;
  const ruleVersion = typeof payload.rule_version === 'string' ? payload.rule_version : null;
  const eventName = event.event_type === 'rule_execution'
    ? 'RULE_EVALUATED'
    : event.event_type === 'human_decision'
      ? 'REVIEW_ACTION'
      : event.event_type === 'ai_decision'
        ? 'AI_EXPLANATION'
        : event.event_type === 'evidence_retrieval'
          ? 'EVIDENCE_SEARCH'
          : event.event_type.startsWith('evidence_document_')
            ? 'EVIDENCE_DOCUMENT'
            : event.event_type.toUpperCase();
  const detail = event.event_type === 'rule_execution'
    ? `Rule ${ruleId || 'unknown'} evaluated → ${status.replaceAll('_', ' ')}`
    : event.event_type === 'human_decision'
      ? `Review action: ${String(payload.action || 'decision recorded').replaceAll('_', ' ')}`
      : event.event_type === 'ai_decision'
        ? `${String(payload.provider || 'AI')} explanation recorded`
        : describeAuditEvent(event);

  return {
    id: `AUD-${event.index}`,
    index: event.index,
    time: Number.isNaN(timestamp.getTime()) ? '—' : timestamp.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }),
    date: Number.isNaN(timestamp.getTime()) ? '—' : timestamp.toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' }),
    event: eventName,
    actor: event.actor,
    actorType: event.actor === 'system' ? 'system' : 'human',
    claimId: event.claim_id || null,
    runId: null,
    ruleId,
    ruleVersion,
    detail,
    reason: null,
    note: null,
    eventHash: event.entry_hash,
  };
}

const AUDIT_TOPIC = ['audit'];

export default function AuditTrail() {
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [expandedEvent, setExpandedEvent] = useState<string | null>(null);
  const [filterClaim, setFilterClaim] = useState('');
  const [filterActor, setFilterActor] = useState('');
  const [filterEvent, setFilterEvent] = useState('');
  const [verifying, setVerifying] = useState(false);
  const [verification, setVerification] = useState<'loading' | 'verified' | 'invalid' | 'unavailable'>('loading');
  const [brokenIndex, setBrokenIndex] = useState<number | null>(null);
  // Live tail (the `audit` topic): an event names the new entries by index; they are fetched with
  // the same projection as the list (GET /audit/events?after=) and slide in at the top. A check of
  // the chain run anywhere updates the verification state; "verified" is only ever the server's
  // own answer against its trusted checkpoint, exactly as the Verify button gets it.
  const [fresh, setFresh] = useState<Set<string>>(new Set());
  const highest = useRef<number | null>(null);
  const tailing = useRef({ inFlight: false, again: false });
  // The newest index shown (-1 for an empty log once loaded; null while the first load runs).
  highest.current = events.length ? Math.max(highest.current ?? -1, ...events.slice(0, 50).map(e => e.index))
    : loading ? highest.current : highest.current ?? -1;
  const fetchNewer = () => {
    const state = tailing.current;
    if (highest.current === null) return; // the first load is still on its way: it brings them
    if (state.inFlight) { state.again = true; return; }
    state.inFlight = true;
    getAuditEvents(500, undefined, highest.current)
      .then(({ events: newer }) => {
        if (!newer.length) return;
        const added = newer.map(toAuditEvent);
        setEvents(current => {
          const known = new Set(current.map(e => e.id));
          return [...added.filter(e => !known.has(e.id)), ...current].slice(0, 1000);
        });
        setFresh(new Set(added.map(e => e.id)));
        window.setTimeout(() => setFresh(new Set()), 1800);
      })
      .catch(() => undefined)
      .finally(() => {
        state.inFlight = false;
        if (state.again) { state.again = false; fetchNewer(); }
      });
  };
  const onLive = (event: RealtimeEvent) => {
    if (event.type === 'audit.appended' || event.type === 'audit.batch_appended') fetchNewer();
    else if (event.type === 'audit.verified') {
      const status = event.data.status;
      if (status !== 'verified' && status !== 'invalid' && status !== 'unavailable') return;
      setVerification(status);
      setBrokenIndex(typeof event.data.first_broken_index === 'number' ? event.data.first_broken_index : null);
    }
  };
  useRealtime(AUDIT_TOPIC, onLive, fetchNewer);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError(null);
    Promise.allSettled([getAuditEvents(500, controller.signal), verifyAudit(controller.signal)])
      .then(([auditResult, verificationResult]) => {
        if (auditResult.status === 'fulfilled') setEvents(auditResult.value.events.map(toAuditEvent));
        else if (!(auditResult.reason instanceof DOMException && auditResult.reason.name === 'AbortError')) setLoadError('The audit history could not be loaded.');
        if (verificationResult.status === 'fulfilled') {
          setVerification(verificationResult.value.status);
          setBrokenIndex(verificationResult.value.first_broken_index);
        } else if (!(verificationResult.reason instanceof DOMException && verificationResult.reason.name === 'AbortError')) setVerification('unavailable');
        setLoading(false);
      });

    return () => controller.abort();
  }, []);

  const handleVerify = async () => {
    setVerifying(true);
    try {
      const result = await verifyAudit();
      setVerification(result.status);
      setBrokenIndex(result.first_broken_index);
    } catch {
      setVerification('unavailable');
      setBrokenIndex(null);
    } finally {
      setVerifying(false);
    }
  };

  const filtered = events.filter(e => {
    const matchClaim = !filterClaim || e.claimId?.toLowerCase().includes(filterClaim.toLowerCase());
    const matchActor = !filterActor || e.actorType === filterActor;
    const matchEvent = !filterEvent || e.event === filterEvent;
    return matchClaim && matchActor && matchEvent;
  });

  const uniqueEvents = Array.from(new Set(events.map(e => e.event)));

  return (
    <div className="page-shell">
      {/* Header */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', marginBottom: 28 }}>
        <div>
          <span className="sc-eyebrow"> Tamper-evident log</span>
          <h1 style={{ fontSize: '1.5rem', fontWeight: 700, letterSpacing: '-0.03em', color: 'var(--text-primary)', margin: '12px 0 4px' }}>
            Audit Trail
          </h1>
          <p style={{ fontSize: '0.9rem', color: 'var(--text-secondary)' }}>
            Trace system and reviewer actions across every claim.
          </p>
        </div>
        <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
          {/* Chain integrity indicator */}
          {verification === 'verified' && !verifying && (
            <div className="chain-verified">
              <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
                <circle cx="6" cy="6" r="5" fill="var(--status-pass)"/>
                <path d="M3.5 6l2 2 3-4" stroke="var(--card-bg)" strokeWidth="1.2" strokeLinecap="round" strokeLinejoin="round"/>
              </svg>
              Ledger integrity verified against its configured checkpoint
            </div>
          )}
          {verification === 'invalid' && !verifying && (
            <div role="alert" className="chain-integrity-warning">
              Integrity failure{brokenIndex !== null ? ` at event index ${brokenIndex}` : ''}. Do not rely on this audit history.
            </div>
          )}
          {verification === 'unavailable' && !verifying && (
            <div role="status" className="chain-verification-unavailable">
              Verification unavailable. The ledger could not be verified against a trusted checkpoint.
            </div>
          )}
          <button
            onClick={handleVerify}
            disabled={verifying || verification === 'loading'}
            style={{
              background: 'var(--card-bg)',
              border: '1px solid var(--border)',
              borderRadius: 7,
              padding: '7px 14px',
              fontSize: '0.8125rem',
              color: 'var(--text-secondary)',
              cursor: verifying ? 'not-allowed' : 'pointer',
              fontFamily: 'inherit',
              fontWeight: 500,
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              opacity: verifying ? 0.7 : 1,
            }}
          >
            {verifying ? (
              <>
                <div style={{ width: 12, height: 12, border: '1.5px solid var(--accent-ink)', borderTopColor: 'transparent', borderRadius: '50%', animation: 'sentinel-orbit 0.8s linear infinite' }} />
                Verifying...
              </>
            ) : (
              <>
                <svg width="14" height="14" viewBox="0 0 14 14" fill="none">
                  <path d="M7 1l6 2.5v4.5C13 11 10 13.5 7 14 4 13.5 1 11 1 8V3.5L7 1z" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round"/>
                </svg>
                Verify chain
              </>
            )}
          </button>
          <button style={{
            background: 'var(--card-bg)',
            border: '1px solid var(--border)',
            borderRadius: 7,
            padding: '7px 14px',
            fontSize: '0.8125rem',
            color: 'var(--text-secondary)',
            cursor: 'pointer',
            fontFamily: 'inherit',
            fontWeight: 500,
            display: 'flex',
            alignItems: 'center',
            gap: 6,
          }}>
            <svg width="14" height="14" viewBox="0 0 14 14" fill="none">
              <path d="M7 2v7M4 6l3 3 3-3" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round"/>
              <path d="M2 11h10" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round"/>
            </svg>
            Export
          </button>
        </div>
      </div>

      {/* Filters */}
      <div style={{ display: 'flex', gap: 10, marginBottom: 20, alignItems: 'center' }}>
        <div style={{ position: 'relative' }}>
          <svg style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)' }} width="14" height="14" viewBox="0 0 14 14" fill="none">
            <circle cx="6" cy="6" r="4.5" stroke="var(--text-tertiary)" strokeWidth="1.3"/>
            <path d="M9.5 9.5l3 3" stroke="var(--text-tertiary)" strokeWidth="1.3" strokeLinecap="round"/>
          </svg>
          <input
            type="text"
            placeholder="Filter by claim ID..."
            value={filterClaim}
            onChange={e => setFilterClaim(e.target.value)}
            style={{
              background: 'var(--card-bg)',
              border: '1px solid var(--border)',
              borderRadius: 7,
              padding: '7px 12px 7px 32px',
              fontSize: '0.875rem',
              color: 'var(--text-primary)',
              fontFamily: 'inherit',
              outline: 'none',
              width: 200,
            }}
          />
        </div>

        <select
          value={filterActor}
          onChange={e => setFilterActor(e.target.value)}
          style={{
            background: 'var(--card-bg)',
            border: '1px solid var(--border)',
            borderRadius: 7,
            padding: '7px 12px',
            fontSize: '0.875rem',
            color: filterActor ? 'var(--text-primary)' : 'var(--text-tertiary)',
            fontFamily: 'inherit',
            outline: 'none',
            cursor: 'pointer',
          }}
        >
          <option value="">All actors</option>
          <option value="human">Human</option>
          <option value="system">System</option>
        </select>

        <select
          value={filterEvent}
          onChange={e => setFilterEvent(e.target.value)}
          style={{
            background: 'var(--card-bg)',
            border: '1px solid var(--border)',
            borderRadius: 7,
            padding: '7px 12px',
            fontSize: '0.875rem',
            color: filterEvent ? 'var(--text-primary)' : 'var(--text-tertiary)',
            fontFamily: 'inherit',
            outline: 'none',
            cursor: 'pointer',
          }}
        >
          <option value="">All event types</option>
          {uniqueEvents.map(e => <option key={e} value={e}>{e}</option>)}
        </select>

        {(filterClaim || filterActor || filterEvent) && (
          <button
            onClick={() => { setFilterClaim(''); setFilterActor(''); setFilterEvent(''); }}
            style={{ background: 'transparent', border: 'none', fontSize: '0.8125rem', color: 'var(--text-tertiary)', cursor: 'pointer', fontFamily: 'inherit' }}
          >
            Clear
          </button>
        )}

        <div style={{ marginLeft: 'auto', fontSize: '0.8125rem', color: 'var(--text-tertiary)' }}>
          {filtered.length} events
        </div>
      </div>

      {/* Timeline */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 0 }}>
        {filtered.map((event, i) => {
          const cfg = EVENT_CONFIG[event.event] || EVENT_CONFIG.CLAIM_RECEIVED;
          const isExpanded = expandedEvent === event.id;

          return (
            <div key={event.id} className={`audit-event${fresh.has(event.id) ? ' audit-event-new' : ''}`} style={{ display: 'flex', gap: 16, position: 'relative' }}>
              {/* Timeline line */}
              {i < filtered.length - 1 && (
                <div style={{
                  position: 'absolute',
                  left: 19,
                  top: 36,
                  bottom: 0,
                  width: 1,
                  background: 'var(--canvas-bg-secondary)',
                  zIndex: 0,
                }} />
              )}

              {/* Event dot */}
              <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', zIndex: 1, flexShrink: 0 }}>
                <div style={{
                  width: 38,
                  height: 38,
                  borderRadius: '50%',
                  background: cfg.bg,
                  border: `1.5px solid color-mix(in srgb, ${cfg.color} 18%, transparent)`,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                }}>
                  <div style={{ width: 8, height: 8, borderRadius: '50%', background: cfg.color }} />
                </div>
              </div>

              {/* Event card */}
              <div style={{ flex: 1, marginBottom: 12 }}>
                <div
                  style={{
                    background: isExpanded ? 'var(--canvas-bg)' : 'transparent',
                    border: '0',
                    borderBottom: '1px solid var(--border)',
                    borderRadius: 0,
                    padding: '12px 10px',
                    cursor: 'pointer',
                    transition: 'all 0.15s ease',
                    boxShadow: 'none',
                  }}
                  role="button"
                  tabIndex={0}
                  aria-expanded={isExpanded}
                  onClick={() => setExpandedEvent(isExpanded ? null : event.id)}
                  onKeyDown={e => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      setExpandedEvent(isExpanded ? null : event.id);
                    }
                  }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                      <span style={{
                        fontFamily: "var(--font-sans)",
                        fontSize: '0.6875rem',
                        fontWeight: 700,
                        color: cfg.color,
                        background: cfg.bg,
                        border: `1px solid color-mix(in srgb, ${cfg.color} 15%, transparent)`,
                        borderRadius: 4,
                        padding: '2px 7px',
                        letterSpacing: '0.04em',
                        whiteSpace: 'nowrap',
                      }}>
                        {event.event}
                      </span>

                      {event.ruleId && (
                        <span style={{
                          fontFamily: "var(--font-sans)",
                          fontSize: '0.6875rem',
                          color: 'var(--accent-ink)',
                          background: 'var(--accent-subtle)',
                          border: '1px solid var(--status-review-border)',
                          borderRadius: 4,
                          padding: '2px 7px',
                          fontWeight: 600,
                        }}>
                          {event.ruleId}
                        </span>
                      )}

                      <span style={{ fontSize: '0.875rem', color: 'var(--text-primary)' }}>{event.detail}</span>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0, marginLeft: 12 }}>
                      <div style={{ textAlign: 'right' }}>
                        <div style={{ fontFamily: "var(--font-sans)", fontSize: '0.8125rem', fontWeight: 600, color: 'var(--text-primary)' }}>{event.time}</div>
                        <div style={{ fontSize: '0.6875rem', color: 'var(--text-tertiary)' }}>{event.date}</div>
                      </div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                        <div style={{
                          width: 22,
                          height: 22,
                          borderRadius: '50%',
                          background: event.actorType === 'human' ? 'var(--status-uta-bg)' : 'var(--status-pass-bg)',
                          border: event.actorType === 'human' ? '1px solid var(--status-uta-border)' : '1px solid var(--status-pass-border)',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'center',
                        }}>
                          {event.actorType === 'human' ? (
                            <svg width="11" height="11" viewBox="0 0 11 11" fill="none">
                              <circle cx="5.5" cy="3.5" r="2" stroke="var(--status-uta-ink)" strokeWidth="1.1"/>
                              <path d="M1 10c0-2.5 2-4.5 4.5-4.5S10 7.5 10 10" stroke="var(--status-uta-ink)" strokeWidth="1.1" strokeLinecap="round"/>
                            </svg>
                          ) : (
                            <svg width="11" height="11" viewBox="0 0 11 11" fill="none">
                              <rect x="1.5" y="2" width="8" height="7" rx="1.5" stroke="var(--status-pass-ink)" strokeWidth="1.1"/>
                              <path d="M3.5 5h4M3.5 7h2" stroke="var(--status-pass-ink)" strokeWidth="1.1" strokeLinecap="round"/>
                            </svg>
                          )}
                        </div>
                        <span style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>{event.actor}</span>
                      </div>
                      <svg
                        width="14"
                        height="14"
                        viewBox="0 0 14 14"
                        fill="none"
                        style={{ transform: isExpanded ? 'rotate(180deg)' : 'none', transition: 'transform 0.2s ease', color: 'var(--text-tertiary)', flexShrink: 0 }}
                      >
                        <path d="M3 5l4 4 4-4" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round"/>
                      </svg>
                    </div>
                  </div>

                  {/* Expanded detail */}
                  {isExpanded && (
                    <div style={{
                      marginTop: 14,
                      paddingTop: 14,
                      borderTop: '1px solid var(--border)',
                      animation: 'fade-in 0.2s ease-out',
                    }}>
                      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12, marginBottom: 14 }}>
                        {[
                          { label: 'Event ID', value: event.id, mono: true },
                          { label: 'Timestamp', value: `${event.date} ${event.time}`, mono: true },
                          { label: 'Actor', value: event.actor },
                          { label: 'Claim ID', value: event.claimId || '–', mono: true },
                          { label: 'Run ID', value: event.runId || '–', mono: true },
                          { label: 'Rule / version', value: event.ruleId ? [event.ruleId, event.ruleVersion].filter(Boolean).join(' · ') : '–', mono: true },
                        ].map(f => (
                          <div key={f.label}>
                            <div style={{ fontSize: '0.6875rem', fontWeight: 600, color: 'var(--text-tertiary)', textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: 3 }}>
                              {f.label}
                            </div>
                            <div style={{
                              fontSize: '0.8125rem',
                              color: 'var(--text-primary)',
                              fontFamily: f.mono ? "var(--font-sans)" : 'inherit',
                              fontWeight: f.mono ? 500 : 400,
                            }}>
                              {f.value}
                            </div>
                          </div>
                        ))}
                      </div>

                      {event.reason && (
                        <div style={{ marginBottom: 12 }}>
                          <div style={{ fontSize: '0.6875rem', fontWeight: 600, color: 'var(--text-tertiary)', textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: 4 }}>Reason</div>
                          <div style={{ fontSize: '0.8125rem', color: 'var(--text-primary)' }}>{event.reason}</div>
                        </div>
                      )}

                      {event.note && (
                        <div style={{ marginBottom: 12 }}>
                          <div style={{ fontSize: '0.6875rem', fontWeight: 600, color: 'var(--text-tertiary)', textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: 4 }}>Reviewer note</div>
                          <div style={{ fontSize: '0.8125rem', color: 'var(--text-primary)', fontStyle: 'italic' }}>{event.note}</div>
                        </div>
                      )}

                      {/* Hash chain */}
                      <div style={{ background: 'var(--card-bg)', border: '1px solid var(--border)', borderRadius: 6, padding: '12px 14px' }}>
                        <div style={{ display: 'flex', gap: 8, marginBottom: 8, alignItems: 'center' }}>
                          <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
                            <path d="M6 1l5 2v3c0 3-2.5 5.5-5 6C3.5 11.5 1 9 1 6V3L6 1z" stroke="var(--accent-ink)" strokeWidth="1.1" strokeLinejoin="round"/>
                          </svg>
                          <span style={{ fontSize: '0.6875rem', fontWeight: 700, color: 'var(--accent-ink)', textTransform: 'uppercase', letterSpacing: '0.08em' }}>Recorded event hash</span>
                        </div>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                          <div>
                            <div style={{ fontSize: '0.6rem', fontWeight: 600, color: 'var(--text-tertiary)', textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: 2 }}>Hash value (not independently verified)</div>
                            <div style={{ fontFamily: "var(--font-sans)", fontSize: '0.6875rem', color: 'var(--text-primary)', wordBreak: 'break-all', lineHeight: 1.4, fontWeight: 600 }}>{event.eventHash}</div>
                          </div>
                        </div>
                      </div>
                    </div>
                  )}
                </div>
              </div>
            </div>
          );
        })}
      </div>

      {loading && <ShieldLoader label="Loading audit history…" />}

      {filtered.length === 0 && !loading && (
        <div style={{ textAlign: 'center', padding: '64px 24px' }}>
          <div style={{ fontSize: '0.9375rem', fontWeight: 600, color: 'var(--text-primary)', marginBottom: 8 }}>
            {loadError ? 'Unable to load the audit trail' : 'No audit events found'}
          </div>
          <div style={{ fontSize: '0.875rem', color: 'var(--text-tertiary)' }}>{loadError ?? 'Try adjusting your filters'}</div>
        </div>
      )}
    </div>
  );
}
