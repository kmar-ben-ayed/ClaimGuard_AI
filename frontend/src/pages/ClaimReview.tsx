import { can } from '../api/permissions';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import StatusIcon from '../components/StatusIcon';
import ShieldLoader from '../components/ShieldLoader';
import ErrorState from '../components/ErrorState';
import { friendlyError, isAbort } from '../api/errors';
import StatusShield, { SHIELD_FOR_STATUS, type ShieldState } from '../components/StatusShield';
import DocumentsPanel from '../components/DocumentsPanel';
import FindingNote, { noteKind } from '../components/FindingNote';
import type { ReasonTarget } from '../components/SupportingPassages';
import { explanationKey, forgetStoredExplanations, requestExplanation, RESULT_LABEL, type Finding } from '../components/FindingInspector';
import { useRealtime } from '../hooks/useRealtime';
import { usePresence } from '../hooks/usePresence';
import { ApiError } from '../api/client';
import { getAuditEvents, type BackendAuditEvent } from '../api/audit';
import { listRules, type TrackRecord } from '../api/rules';
import { invalidateReviewQueue, loadReviewQueue, onlyActive } from '../api/reviewQueue';
import { announceCopilotContext } from '../api/learning';
import { ariaShortcut, claimReviewCommand, shortcutHint, type ClaimReviewCommand } from '../shortcuts';
import {
  exportFhirPayload,
  getDataset,
  getIngestedClaim,
  postReview,
  type BackendClaim,
  type EvaluationStatus,
  type FhirPayload,
  type RuleResult,
} from '../api/claims';
import { cardResult, claimStatus, loadCardContext, type CardContext, type CardRuleResult, type ClaimStatus } from '../api/claimCards';
import '../styles/claim-review.css';
import '../styles/claim-invoice.css';
import { applyClaimOverride, decideWorkflow, getWorkflow, recordPhysicianResponse, requestInformation, revalidateClaim, undoWorkflowAction, type WorkflowRecord, type WorkflowState } from '../api/workflow';

interface ClaimReviewProps {
  claimId: string;
  onNavigate: (page: string) => void;
}

// The margin notes, in the order a reviewer works through them; then the findings with nothing to do.
const NOTE_ORDER: CardRuleResult[] = ['FAIL', 'REVIEW', 'UNABLE'];
const REFERENCE_ORDER: CardRuleResult[] = ['PASS', 'NA'];

const STATUS_WORD: Record<ClaimStatus, string> = {
  Failed: 'is-fail',
  'Unable to assess': 'is-unable',
  'Needs review': 'is-review',
  Passed: 'is-pass',
};

const WORKFLOW_LABEL: Record<WorkflowRecord['workflow_state'], string> = {
  PENDING_REVIEW: 'Needs review',
  READY_TO_SUBMIT: 'Ready to submit',
  REJECTED: 'Rejected',
  WAITING_FOR_INFORMATION: 'Waiting for information',
  INFORMATION_RECEIVED: 'Information received',
};
const EDITABLE_FIELDS = [
  { key: 'invoice_number', label: 'Invoice number', type: 'text', nullable: true },
  { key: 'patient_id', label: 'Patient ID', type: 'text' },
  { key: 'member_id', label: 'Member ID', type: 'text', nullable: true },
  { key: 'provider_id', label: 'Provider ID', type: 'text' },
  { key: 'payer_id', label: 'Payer ID', type: 'text' },
  { key: 'policy_id', label: 'Policy ID', type: 'text' },
  { key: 'diagnosis_code', label: 'Diagnosis code', type: 'text', nullable: true },
  { key: 'submission_date', label: 'Submission date', type: 'date' },
  { key: 'currency', label: 'Currency', type: 'text' },
  { key: 'total_amount', label: 'Total amount', type: 'number', nullable: true },
  { key: 'notes', label: 'Claim notes', type: 'text' },
];

const ACTIONS = [
  { key: 'confirm' as const, api: 'confirm_issue', recorded: 'Confirmed' },
  { key: 'dismiss' as const, api: 'dismiss_with_reason', recorded: 'Dismissed' },
  { key: 'request' as const, api: 'request_information', recorded: 'Information requested' },
  { key: 'corrected' as const, api: 'mark_corrected_for_recheck', recorded: 'Corrected' },
];

// When a claim opens, the shield scans for one orbit (1.6s) before showing the
// claim's state. It never holds up the page, only the shield.
const SCAN_MS = 1600;
// How long the signing button must be held.
const HOLD_MS = 1100;

// A hand-drawn signature, traced when the reviewer signs.
const SIGNATURE_PATH = 'M4 44 C 18 10, 30 8, 30 30 S 22 56, 40 40 S 60 14, 66 30 S 70 50, 84 36 C 92 28, 98 30, 100 40 S 112 46, 120 30 C 126 20, 134 22, 136 34 S 150 44, 162 30 S 184 26, 206 34';

// Blanks the reviewer can fill in on the invoice, and how.
const BLANK_FIELDS: Record<string, { label: string; type: 'text' | 'number' | 'date' }> = {
  invoice_number: { label: 'invoice number', type: 'text' },
  member_id: { label: 'member ID', type: 'text' },
  diagnosis_code: { label: 'diagnosis code', type: 'text' },
  total_amount: { label: 'total', type: 'number' },
  service_date: { label: 'service date', type: 'date' },
  quantity: { label: 'quantity', type: 'number' },
  unit_price: { label: 'unit price', type: 'number' },
  net_amount: { label: 'amount', type: 'number' },
};

interface Loaded {
  claim: BackendClaim;
  results: RuleResult[];
  context: CardContext;
  ruleTitles: Map<string, string>;
  /** Rule ID -> its track record; undefined throughout when the rules could not be read. */
  ruleRecords: Map<string, TrackRecord | null | undefined>;
  ruleRevisions: Map<string, number | null>;
  /** Latest recorded review action per rule, from the audit trail. */
  recorded: Map<string, string>;
  /** Active rule IDs; results from other rules are left out. */
  active: Set<string>;
  workflow: WorkflowRecord;
  auditEvents: BackendAuditEvent[];
}

const WORKFLOW_ACTIVITY_TYPES = new Set([
  'reviewer_approval',
  'claim_rejection',
  'information_request_created',
  'physician_response_recorded',
  'claim_override',
  'claim_revalidated',
  'workflow_action_undone',
  'human_decision',
  'claim_decision',
  'ai_decision',
]);

function activityLabel(event: BackendAuditEvent): { label: string; kind: string } {
  const decision = typeof event.payload.decision === 'string' ? event.payload.decision : '';
  switch (event.event_type) {
    case 'reviewer_approval': return { label: 'Marked ready to submit', kind: 'success' };
    case 'claim_rejection': return { label: 'Rejected claim', kind: 'rejection' };
    case 'information_request_created': return { label: 'Requested information', kind: 'request' };
    case 'physician_response_recorded': return { label: 'Recorded physician response', kind: 'response' };
    case 'claim_override': return { label: 'Edited claim', kind: 'edit' };
    case 'claim_revalidated': return { label: 'Re-evaluated claim', kind: 'review' };
    case 'workflow_action_undone': return { label: 'Undid workflow decision', kind: 'undo' };
    case 'claim_decision': return { label: decision ? `Claim ${decision}` : 'Recorded claim decision', kind: decision === 'reject' ? 'rejection' : 'success' };
    case 'human_decision': {
      const action = typeof event.payload.action === 'string' ? event.payload.action.replaceAll('_', ' ') : 'review action';
      const rule = typeof event.payload.rule_id === 'string' ? ` on ${event.payload.rule_id}` : '';
      return { label: `Recorded ${action}${rule}`, kind: 'review' };
    }
    case 'ai_decision': return { label: 'Drafted AI explanation', kind: 'neutral' };
    default: return { label: event.event_type.replaceAll('_', ' '), kind: 'neutral' };
  }
}

// Local time as "2026-10-23 13:16", matching the ISO dates on the invoice rather than the
// browser's locale (which mixed French month names into the English page).
function formatActivityTime(timestamp: string): string | null {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return null;
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

async function loadReview(claimId: string, signal: AbortSignal): Promise<Loaded> {
  const stored = getIngestedClaim(claimId, signal)
    .then((response) => ({ claim: response.claim, results: response.evaluation }))
    .catch(async (cause: unknown) => {
      if (!(cause instanceof ApiError && cause.status === 404)) throw cause;
      const dataset = await getDataset('development', 500, signal);
      return { claim: dataset.claims.find((item) => item.claim_id === claimId), results: dataset.evaluations[claimId] ?? [] };
    });
  const [{ claim, results }, context, rules, audit, workflow] = await Promise.all([
    stored,
    loadCardContext(signal),
    listRules(signal).catch(() => null),
    getAuditEvents(500, signal).catch(() => ({ total_count: 0, events: [] })),
    getWorkflow(claimId, signal),
  ]);
  const ruleList = rules ?? [];
  if (!claim) throw new Error('not-found');

  const active = new Set(ruleList.filter((rule) => rule.status === 'active').map((rule) => rule.rule_id));
  const displayedClaim = workflow.modified_claim ?? claim;
  const displayedResults = workflow.latest_evaluation ?? results;
  const recorded = new Map<string, string>();
  const latest = new Map<string, number>();
  for (const event of audit.events) {
    if (event.claim_id !== claimId || event.event_type !== 'human_decision') continue;
    const ruleId = typeof event.payload.rule_id === 'string' ? event.payload.rule_id : '';
    const action = ACTIONS.find((item) => item.api === event.payload.action);
    const at = new Date(event.timestamp).getTime();
    if (!ruleId || !action || at < (latest.get(ruleId) ?? 0)) continue;
    latest.set(ruleId, at);
    recorded.set(ruleId, action.recorded);
  }

  return {
    claim: displayedClaim,
    results: onlyActive(displayedResults, active),
    context,
    ruleTitles: new Map(ruleList.map((rule) => [rule.rule_id, rule.title])),
    // Undefined (not null) when the rules could not be read or predate track records: unknown, not "never measured".
    ruleRecords: new Map(ruleList.map((rule) => [rule.rule_id, rule.track_record])),
    ruleRevisions: new Map(ruleList.map((rule) => [rule.rule_id, rule.revision])),
    recorded,
    active,
    workflow,
    auditEvents: audit.events.filter((event) => event.claim_id === claimId && WORKFLOW_ACTIVITY_TYPES.has(event.event_type)),
  };
}

/**
 * The fresh pending queue, with the claim being reviewed kept where it was: once decided it is
 * no longer pending, but Previous, Next and "n of N" must still count from its place.
 */
function keepPlace(previous: string[] | null, fresh: string[], current: string): string[] {
  if (fresh.includes(current) || !previous?.includes(current)) return fresh;
  const after = previous.slice(previous.indexOf(current) + 1).find((id) => fresh.includes(id));
  const at = after === undefined ? fresh.length : fresh.indexOf(after);
  return [...fresh.slice(0, at), current, ...fresh.slice(at)];
}

function toFinding(
  result: RuleResult,
  titles: Map<string, string>,
  records: Map<string, TrackRecord | null | undefined>,
  revisions: Map<string, number | null>,
): Finding {
  const record = records.get(result.rule_id);
  const evidence = Array.isArray(result.evidence)
    ? (result.evidence as Array<{ path?: unknown; value?: unknown }>)
      .filter((item) => typeof item?.path === 'string')
      .map((item) => ({ path: item.path as string, value: item.value }))
    : [];
  return {
    ruleId: result.rule_id,
    title: titles.get(result.rule_id) || `Rule ${result.rule_id}`,
    result: cardResult(result),
    status: result.status,
    summary: typeof result.explanation === 'string' ? result.explanation : '',
    evidence,
    source: typeof result.rule_source === 'string' ? result.rule_source : '',
    correctiveAction: typeof result.corrective_action === 'string' ? result.corrective_action : '',
    // From the rule running now, like the basis beside it (a stored result may predate it).
    confidence: record?.confidence?.[result.status] ?? null,
    confidenceRecord: record ?? null,
    confidenceUnavailable: record === undefined,
    ruleRevision: revisions.get(result.rule_id) ?? null,
  };
}

function amount(value: unknown): string {
  if (typeof value !== 'number') return '—';
  return value.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function valueAt(claim: BackendClaim, path: string): unknown {
  let value: unknown = claim;
  for (const part of path.split('/').filter(Boolean)) {
    if (value === null || typeof value !== 'object') return undefined;
    value = (value as Record<string, unknown>)[part];
  }
  return value;
}

function withValueAt(claim: BackendClaim, path: string, next: unknown): BackendClaim {
  const copy = structuredClone(claim) as BackendClaim;
  const parts = path.split('/').filter(Boolean);
  let target = copy as unknown as Record<string, unknown>;
  for (const part of parts.slice(0, -1)) target = target[part] as Record<string, unknown>;
  target[parts[parts.length - 1]] = next;
  return copy;
}

const isBlank = (value: unknown) => value === null || value === undefined || value === '';
const blankField = (path: string) => BLANK_FIELDS[path.split('/').pop() ?? ''];

/**
 * Where a finding's thread lands on the invoice: its first evidence path that is shown there,
 * preferring a missing value. Paths the invoice does not show fall back to the nearest field.
 */
function anchorFor(finding: Finding, shown: Set<string>): string {
  const resolve = (path: string): string | null => {
    if (path.startsWith('/coverage') || path === '/payer_id') return '/policy_id';
    if (path.startsWith('/authorizations')) return shown.has('/lines/0/authorization_id') ? '/lines/0/authorization_id' : null;
    if (path === '/lines') return '/lines/0/service_code';
    for (let parts = path.split('/'); parts.length > 1; parts = parts.slice(0, -1)) {
      const candidate = parts.join('/');
      if (shown.has(candidate)) return candidate;
    }
    return null;
  };
  const ordered = [...finding.evidence.filter((item) => isBlank(item.value)), ...finding.evidence];
  for (const item of ordered) {
    const found = resolve(item.path);
    if (found) return found;
  }
  return '/claim_id';
}

function HoldButton({ className, onConfirm, children, shortcut }: { className: string; onConfirm: () => void; children: ReactNode; shortcut?: string }) {
  const [holding, setHolding] = useState(false);
  const timer = useRef(0);
  const cancel = () => {
    window.clearTimeout(timer.current);
    setHolding(false);
  };
  useEffect(() => () => window.clearTimeout(timer.current), []);
  return (
    <button
      type="button"
      className={`${className} iv-hold${holding ? ' is-holding' : ''}`}
      title={shortcut ? `Shortcut: ${shortcut}` : undefined}
      aria-keyshortcuts={shortcut}
      onPointerDown={(event) => {
        if (event.button !== 0) return;
        event.currentTarget.setPointerCapture?.(event.pointerId);
        setHolding(true);
        timer.current = window.setTimeout(() => {
          cancel();
          onConfirm();
        }, HOLD_MS);
      }}
      onPointerUp={cancel}
      onPointerCancel={cancel}
      onLostPointerCapture={cancel}
      onKeyDown={(event) => {
        // From the keyboard the press is the deliberate act.
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onConfirm();
        }
      }}
    >
      <span className="iv-hold-fill" aria-hidden="true" />
      {children}
    </button>
  );
}

// ── Decision dialogs ──
// One shell for every decision form: what it is, the fields, what gets recorded, the action.
function Modal({ tone, icon, title, subtitle, busy, onClose, note, actions, children, wide = false, steps, step = 0 }: {
  tone: 'fail' | 'accent' | 'pass';
  icon: ReactNode;
  title: string;
  subtitle?: string;
  busy: boolean;
  onClose: () => void;
  note: string;
  actions: ReactNode;
  children: ReactNode;
  wide?: boolean;
  steps?: string[];
  step?: number;
}) {
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape' && !busy) onClose(); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [busy, onClose]);
  return (
    <div className="iv-modal-scrim" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget && !busy) onClose(); }}>
      <section className={`iv-modal${wide ? ' is-wide' : ''}`} role="dialog" aria-modal="true" aria-labelledby="iv-modal-title">
        <header className="iv-modal-h">
          <span className={`iv-modal-ic is-${tone}`} aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">{icon}</svg>
          </span>
          <span className="iv-modal-titles">
            <h2 id="iv-modal-title">{title}</h2>
            {subtitle && <p>{subtitle}</p>}
          </span>
          <button type="button" className="iv-modal-x" aria-label="Close" disabled={busy} onClick={onClose}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18" /></svg>
          </button>
        </header>
        {steps && (
          <ol className="iv-steps" aria-label="Steps">
            {steps.map((label, index) => (
              <li key={label} className={index === step ? 'is-on' : index < step ? 'is-done' : ''} aria-current={index === step ? 'step' : undefined}>
                <span>{index < step ? '✓' : index + 1}</span>{label}
              </li>
            ))}
          </ol>
        )}
        <div className="iv-modal-body">{children}</div>
        <footer className="iv-modal-f">
          <p>{note}</p>
          <div className="iv-row-end">
            <button type="button" className="iv-btn is-ghost" disabled={busy} onClick={onClose}>Cancel</button>
            {actions}
          </div>
        </footer>
      </section>
    </div>
  );
}

function Field({ label, required = false, hint, changed = false, children }: {
  label: string;
  required?: boolean;
  hint?: string;
  changed?: boolean;
  children: ReactNode;
}) {
  return (
    <label className={`iv-field${changed ? ' is-changed' : ''}`}>
      <span className="iv-field-l">{label}{required && <em>Required</em>}</span>
      {children}
      {hint && <span className="iv-field-hint">{hint}</span>}
    </label>
  );
}

/** The open findings as one-tap reasons: each adds "R005: Provider ID is not allowed." to the text. */
function ReasonChips({ findings, onPick }: { findings: Finding[]; onPick: (text: string) => void }) {
  return (
    <div className="iv-chips" role="group" aria-label="Add a finding as a reason">
      <span>Add a finding</span>
      {findings.map((finding) => (
        <button key={finding.ruleId} type="button" className="iv-chip" onClick={() => onPick(`${finding.ruleId}: ${finding.summary || finding.title}`)}>
          <b className="mono">{finding.ruleId}</b>{finding.title}
        </button>
      ))}
    </div>
  );
}

const ICON = {
  fhir: <path d="M8 4c-2 0-3 1-3 3v2c0 1.5-1 2.5-2 3 1 .5 2 1.5 2 3v2c0 2 1 3 3 3M16 4c2 0 3 1 3 3v2c0 1.5 1 2.5 2 3-1 .5-2 1.5-2 3v2c0 2-1 3-3 3" />,
  export: <><path d="M12 4v11M7 10l5 5 5-5" /><path d="M5 20h14" /></>,
  audit: <><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></>,
  copy: <><rect x="8" y="8" width="12" height="12" rx="2" /><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2" /></>,
  close: <path d="M6 6l12 12M18 6 6 18" />,
};
function Icon({ name, size = 15 }: { name: keyof typeof ICON; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {ICON[name]}
    </svg>
  );
}

export default function ClaimReview({ claimId }: ClaimReviewProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const [queue, setQueue] = useState<string[] | null>(null);
  const [claimNavigationDirection, setClaimNavigationDirection] = useState<'next' | 'previous' | null>(null);
  const [fhirStatus, setFhirStatus] = useState('');
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [loadError, setLoadError] = useState<{ notFound: boolean; message: string } | null>(null);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [rerunning, setRerunning] = useState(false);
  const [rerunError, setRerunError] = useState<string | null>(null);
  const [fhirOpen, setFhirOpen] = useState(false);
  const [fhirCopied, setFhirCopied] = useState(false);
  const [fhir, setFhir] = useState<{ state: 'loading' | 'ready' | 'error'; payload?: FhirPayload }>({ state: 'loading' });
  const [scanning, setScanning] = useState(true);
  const [reviewModal, setReviewModal] = useState<'reject' | 'information' | 'response' | 'override' | null>(null);
  const [reviewBusy, setReviewBusy] = useState(false);
  const [reviewFeedback, setReviewFeedback] = useState<string | null>(null);
  const [approvalNotice, setApprovalNotice] = useState<{ claimId: string; state: WorkflowState; error?: string } | null>(() => location.state?.workflowNotice ?? null);
  const [rejectionReason, setRejectionReason] = useState('');
  const [rejectionNotes, setRejectionNotes] = useState('');
  const [physicianName, setPhysicianName] = useState('');
  const [recipientReference, setRecipientReference] = useState('');
  const [requestMessage, setRequestMessage] = useState('');
  const [requestReason, setRequestReason] = useState('');
  const [requestPreview, setRequestPreview] = useState(false);
  const [physicianResponse, setPhysicianResponse] = useState('');
  const [responseSender, setResponseSender] = useState('');
  const [overrideAdvanced, setOverrideAdvanced] = useState(false);
  const [overrideJson, setOverrideJson] = useState('');
  const [overrideJustification, setOverrideJustification] = useState('');
  // The invoice and its margin notes.
  const [openId, setOpenId] = useState<string | null>(null);
  const [hoverId, setHoverId] = useState<string | null>(null);
  const [citedPath, setCitedPath] = useState<string | null>(null);
  const [openGroups, setOpenGroups] = useState<Record<string, boolean>>({ PASS: false, NA: false });
  const [inlineEdit, setInlineEdit] = useState<{ path: string; value: string; reason: string } | null>(null);
  const [justSigned, setJustSigned] = useState(false);
  const deskRef = useRef<HTMLDivElement>(null);
  const paperRef = useRef<HTMLElement>(null);
  const marginRef = useRef<HTMLElement>(null);
  const threadsRef = useRef<SVGSVGElement>(null);
  const signatureRef = useRef<SVGPathElement>(null);

  useEffect(() => {
    setApprovalNotice((location.state as { workflowNotice?: { claimId: string; state: WorkflowState } } | null)?.workflowNotice ?? null);
  }, [location.key, location.state]);

  useEffect(() => {
    if (loaded?.claim.claim_id === claimId) setClaimNavigationDirection(null);
  }, [claimId, loaded?.claim.claim_id]);
  // Bumped when the claim's documents change, so open evidence is searched again.
  const [documentsVersion, setDocumentsVersion] = useState(0);
  // Live updates (claim:<id>): when a background job upgrades a finding's explanation to one the
  // model wrote and the guards passed, that note fetches it again (the event carries no text).
  const [explanationVersions, setExplanationVersions] = useState<Record<string, number>>({});
  // A workflow change made elsewhere (another reviewer, another tab) updates the state shown here;
  // one this page made itself is already shown, so its event changes nothing.
  const shownState = useRef<WorkflowState | null>(null);
  useRealtime(claimId ? [`claim:${claimId}`] : [], event => {
    if (event.type === 'workflow.changed') {
      const state = String(event.data.state).toUpperCase() as WorkflowState;
      if (state === shownState.current) return;
      getWorkflow(claimId).then(workflow => {
        // By now this page's own action (if it was one) has been applied: nothing to say then.
        if (workflow.workflow_state === shownState.current) return;
        setLoaded(current => (current && current.claim.claim_id === claimId ? { ...current, workflow } : current));
        setReviewFeedback(`This claim was moved to ${WORKFLOW_LABEL[workflow.workflow_state]} elsewhere.`);
      }).catch(() => undefined);
      return;
    }
    if (event.type !== 'explanation.stage' || event.data.source !== 'llm') return;
    const ruleId = String(event.data.rule_id);
    forgetStoredExplanations(claimId);
    setExplanationVersions(current => ({ ...current, [ruleId]: (current[ruleId] ?? 0) + 1 }));
  });
  // Who else has this claim open (advisory: nothing is locked; the server's checks decide).
  const viewers = usePresence(claimId, can('review'));
  const others = viewers.filter(viewer => !viewer.you);

  useEffect(() => {
    const controller = new AbortController();
    const openedAt = performance.now();
    const scanFor = window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : SCAN_MS;
    let timer = 0;
    setLoadError(null);
    setOpenId(null);
    setInlineEdit(null);
    // Keep the current review visible while the next claim loads after a decision.
    setScanning((current) => current && !loaded);
    loadReview(claimId, controller.signal)
      .then((review) => {
        setLoaded(review);
        setPhysicianName(typeof review.claim.physician_name === 'string' ? review.claim.physician_name : '');
        setRecipientReference(typeof review.claim.physician_contact === 'string' ? review.claim.physician_contact : typeof review.claim.physician_id === 'string' ? review.claim.physician_id : '');
        setReviewFeedback(null);
        timer = window.setTimeout(() => setScanning(false), Math.max(0, scanFor - (performance.now() - openedAt)));
      })
      .catch((cause: unknown) => {
        if (isAbort(cause)) return;
        setScanning(false);
        setLoadError(cause instanceof Error && cause.message === 'not-found'
          ? { notFound: true, message: 'This claim was not found in the latest ingested batch or the development dataset.' }
          : { notFound: false, message: friendlyError(cause, 'The claim could not be loaded.') });
      });
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [claimId, loadAttempt]);

  // The review queue, for previous / next.
  useEffect(() => {
    const controller = new AbortController();
    loadReviewQueue(controller.signal).then(setQueue).catch(() => setQueue(null));
    return () => controller.abort();
  }, [claimId]);

  useEffect(() => {
    if (!fhirOpen || !loaded) return;
    const controller = new AbortController();
    setFhir({ state: 'loading' });
    exportFhirPayload(loaded.claim, controller.signal)
      .then((payload) => {
        setFhir({ state: 'ready', payload });
        setFhirStatus('FHIR payload ready.');
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        setFhir({ state: 'error' });
        setFhirStatus('The FHIR payload could not be built.');
      });
    return () => controller.abort();
  }, [fhirOpen, loaded]);

  // Plain feedback fades after a while; a notice with Undo stays until it is used or closed.
  useEffect(() => {
    if (!reviewFeedback) return;
    const timer = window.setTimeout(() => setReviewFeedback(null), 7000);
    return () => window.clearTimeout(timer);
  }, [reviewFeedback]);

  const findings = useMemo(
    () => (loaded ? loaded.results.map((result) => toFinding(result, loaded.ruleTitles, loaded.ruleRecords, loaded.ruleRevisions)) : []),
    [loaded],
  );
  const actionable = useMemo(
    () => findings.filter((finding) => NOTE_ORDER.includes(finding.result)),
    [findings],
  );
  const severity = useMemo(
    () => new Map((loaded?.results ?? []).map((result) => [result.rule_id, typeof result.severity === 'string' ? result.severity : ''])),
    [loaded],
  );

  // Paths the invoice shows a value for, so every note has a field to point at,
  // in the order they appear on the paper.
  const shownPaths = useMemo(() => {
    const paths = new Set(['/claim_id', '/provider_id', '/invoice_number', '/submission_date', '/patient_id', '/member_id', '/policy_id', '/diagnosis_code', '/currency']);
    (loaded?.claim.lines ?? []).forEach((_, index) => {
      for (const field of ['service_code', 'authorization_id', 'service_date', 'quantity', 'unit_price', 'net_amount']) paths.add(`/lines/${index}/${field}`);
    });
    for (const path of ['/total_amount', '/attachments']) paths.add(path);
    return paths;
  }, [loaded]);
  const anchors = useMemo(() => new Map(actionable.map((finding) => [finding.ruleId, anchorFor(finding, shownPaths)])), [actionable, shownPaths]);
  // Within each group, notes are numbered top to bottom as their fields appear on the paper,
  // so the footnote numbers read in order and the threads do not cross.
  const notes = useMemo(() => {
    const rank = new Map([...shownPaths].map((path, index) => [path, index]));
    const place = (finding: Finding) => rank.get(anchors.get(finding.ruleId) ?? '') ?? rank.size;
    return NOTE_ORDER.flatMap((result) => actionable.filter((finding) => finding.result === result).sort((a, b) => place(a) - place(b)));
  }, [actionable, anchors, shownPaths]);

  // Blobby's suggestions follow the rules of this claim's findings, passed ones included (ids only),
  // and stop when it closes.
  const noteRuleIds = findings.map((finding) => finding.ruleId).join(',');
  useEffect(() => {
    announceCopilotContext(noteRuleIds ? noteRuleIds.split(',') : []);
    return () => announceCopilotContext([]);
  }, [noteRuleIds]);

  // Once the scan ends, the first note still to review opens.
  useEffect(() => {
    if (scanning || !loaded || openId !== null) return;
    const first = notes.find((finding) => !loaded.recorded.has(finding.ruleId)) ?? null;
    if (first && window.matchMedia('(min-width: 1181px)').matches) setOpenId(first.ruleId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scanning, loaded?.claim.claim_id]);

  // While a note is open, the next one's explanation is drafted in the background: hosted models
  // can queue a request for many seconds, and this way the wait overlaps the reviewer's reading.
  useEffect(() => {
    if (!loaded || !openId) return;
    const index = notes.findIndex((finding) => finding.ruleId === openId);
    const next = index >= 0 ? notes.slice(index + 1).find((finding) => !loaded.recorded.has(finding.ruleId)) : undefined;
    if (!next) return;
    const timer = window.setTimeout(() => {
      requestExplanation(explanationKey(loaded.claim, next), loaded.claim, next.ruleId).catch(() => undefined);
    }, 1500);
    return () => window.clearTimeout(timer);
  }, [openId, notes, loaded]);

  // ── Threads: from each field's footnote marker to its note in the margin ──
  const threadState = useRef({ openId, hoverId, notes, anchors });
  threadState.current = { openId, hoverId, notes, anchors };
  const drawThreads = useCallback(() => {
    const svg = threadsRef.current, desk = deskRef.current, paper = paperRef.current, margin = marginRef.current;
    if (!svg || !desk || !paper || !margin) return;
    if (!window.matchMedia('(min-width: 1181px)').matches) { svg.replaceChildren(); return; }
    const { openId: open, hoverId: hover, notes: list } = threadState.current;
    const deskBox = desk.getBoundingClientRect(), paperBox = paper.getBoundingClientRect();
    // Built as elements, never as an HTML string (no raw HTML anywhere: security plan T9).
    const paths: SVGPathElement[] = [];
    for (const finding of list) {
      const note = margin.querySelector<HTMLElement>(`[data-note="${CSS.escape(finding.ruleId)}"]`);
      const mark = paper.querySelector<HTMLElement>(`[data-mark="${CSS.escape(finding.ruleId)}"]`);
      if (!note || !mark) continue;
      const noteBox = note.getBoundingClientRect();
      const by = noteBox.top - deskBox.top + 27;
      const markBox = mark.getBoundingClientRect();
      // Down from the marker to its row's bottom rule, along it to the paper's edge, then into the note's number.
      const row = (mark.closest('tr, .iv-fld, .iv-sub-meta, .iv-att, .iv-totals') ?? mark) as HTMLElement;
      const ax = markBox.left - deskBox.left + markBox.width / 2;
      const ay = markBox.bottom - deskBox.top + 1;
      const ly = Math.max(ay + 4, row.getBoundingClientRect().bottom - deskBox.top - 1);
      const ex = paperBox.right - deskBox.left;
      const bx = noteBox.left - deskBox.left;
      const on = open === finding.ruleId || hover === finding.ruleId;
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('class', `is-${noteKind(finding)}${on ? ' is-on' : ''}`);
      path.setAttribute('d', `M${ax} ${ay} L${ax} ${ly - 4} Q${ax} ${ly} ${ax + 4} ${ly} L${ex + 6} ${ly} C${ex + 34} ${ly} ${bx - 34} ${by} ${bx} ${by}`);
      paths.push(path);
    }
    svg.replaceChildren(...paths);
  }, []);
  useLayoutEffect(() => { drawThreads(); });
  useEffect(() => {
    let frame = 0;
    const redraw = () => { cancelAnimationFrame(frame); frame = requestAnimationFrame(drawThreads); };
    const margin = marginRef.current;
    // The page scrolls inside the app shell, not the window: catch every scroll on the way down.
    document.addEventListener('scroll', redraw, { capture: true, passive: true });
    window.addEventListener('resize', redraw);
    const observer = new ResizeObserver(redraw);
    if (paperRef.current) observer.observe(paperRef.current);
    if (margin) observer.observe(margin);
    document.fonts?.ready.then(redraw).catch(() => undefined);
    return () => {
      cancelAnimationFrame(frame);
      document.removeEventListener('scroll', redraw, { capture: true });
      window.removeEventListener('resize', redraw);
      observer.disconnect();
    };
  }, [drawThreads, loaded !== null]);

  // The signature traces itself once, right after signing.
  useEffect(() => {
    const path = signatureRef.current;
    if (!justSigned || !path) return;
    setJustSigned(false);
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const length = path.getTotalLength();
    path.style.strokeDasharray = `${length}`;
    path.animate([{ strokeDashoffset: length }, { strokeDashoffset: 0 }], { duration: 900, easing: 'cubic-bezier(.77,0,.175,1)', fill: 'forwards' });
  }, [justSigned, loaded]);

  // Keyboard: the latest commands, read by one listener.
  const commands = useRef<Partial<Record<ClaimReviewCommand, () => void>>>({});
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey || event.defaultPrevented) return;
      const target = event.target as HTMLElement | null;
      if (target?.closest('input, textarea, select, [contenteditable="true"], [role="dialog"]')) return;
      if (document.querySelector('.iv-modal-scrim')) return;
      // Which command a key means comes from the shared list the Help menu shows (shortcuts.ts).
      const name = claimReviewCommand(event);
      const command = name ? commands.current[name] : undefined;
      if (command) {
        event.preventDefault();
        command();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, []);

  // Back to wherever the reviewer came from; direct links fall back to the claims list.
  const goBack = () => (location.key !== 'default' ? navigate(-1) : navigate('/app/claims'));

  if (loadError) {
    return (
      <div className="review-page">
        <button type="button" className="text-link" onClick={goBack}>Back</button>
        <ErrorState
          title={loadError.notFound ? 'Claim not found' : 'This claim could not be loaded'}
          message={loadError.message}
          onRetry={loadError.notFound ? undefined : () => setLoadAttempt((n) => n + 1)}
        />
      </div>
    );
  }
  if (!loaded) {
    return (
      <div className="review-page">
        <ShieldLoader label="Checking the claim…" />
      </div>
    );
  }

  const { claim, context } = loaded;
  const status = claimStatus(loaded.results);
  const lines = Array.isArray(claim.lines) ? claim.lines : [];
  const firstCode = lines[0]?.service_code || '';
  const failedCount = loaded.results.filter((result) => result.status === 'FAIL').length;
  const unableCount = loaded.results.filter((result) => result.status === 'UNABLE_TO_ASSESS').length;
  const reviewedCount = notes.filter((finding) => loaded.recorded.has(finding.ruleId)).length;
  const blockingRules = loaded.results.filter((result) => result.status === 'FAIL' && result.severity === 'high').map((result) => result.rule_id);
  const approveBlocked = blockingRules.length > 0;
  // Auditors read claims and their history; only reviewers and administrators act (the API enforces it).
  const mayReview = can('review');
  // Does an earlier approval still cover this claim and the current rules (approval_stale)?
  const approvalCheck = loaded.workflow.approval;
  const showingPreviousClaim = claim.claim_id !== claimId;
  const workflowState = loaded.workflow.workflow_state;
  shownState.current = workflowState;
  const claimDecided = workflowState === 'READY_TO_SUBMIT' || workflowState === 'REJECTED';
  // Which decisions a passage can be cited in now: the same ones the review actions allow.
  const reasonTargets: ReasonTarget[] = !mayReview || showingPreviousClaim || reviewBusy || workflowState === 'INFORMATION_RECEIVED'
    ? []
    : claimDecided
      ? ['override']
      : workflowState === 'WAITING_FOR_INFORMATION'
        ? ['reject'] // an open request: no new request, no claim edits until its response is recorded
        : ['reject', 'information', 'override'];
  const recentActivity = loaded.auditEvents
    .flatMap((event) => {
      const formattedTime = formatActivityTime(event.timestamp);
      return formattedTime
        ? [{ event, formattedTime, epoch: new Date(event.timestamp).getTime() }]
        : [];
    })
    .sort((a, b) => b.epoch - a.epoch || b.event.index - a.event.index)
    .slice(0, 3);
  const latestWorkflowEvent = loaded.workflow.history[loaded.workflow.history.length - 1];
  const latestActionIsClaimEdit = latestWorkflowEvent?.event_type === 'claim_override';
  const approval = [...loaded.workflow.history].reverse().find((event) => event.event_type === 'reviewer_approval');

  // What the reviewer may do right now.
  const idle = mayReview && !showingPreviousClaim && !reviewBusy;
  const canApprove = idle && !scanning && !rerunning && workflowState === 'PENDING_REVIEW' && !approveBlocked;
  const canRequest = idle && workflowState === 'PENDING_REVIEW';
  const canReject = idle && (workflowState === 'PENDING_REVIEW' || workflowState === 'WAITING_FOR_INFORMATION');
  const canEdit = idle && workflowState !== 'WAITING_FOR_INFORMATION' && workflowState !== 'INFORMATION_RECEIVED';
  const canRerun = mayReview && !rerunning && !reviewBusy && workflowState !== 'WAITING_FOR_INFORMATION' && !claimDecided;

  const position = queue ? queue.indexOf(claim.claim_id) : -1;
  const previousId = queue && position > 0 ? queue[position - 1] : null;
  const nextId = queue ? ((position >= 0 ? queue[position + 1] : queue.find((id) => id !== claim.claim_id)) ?? null) : null;
  const openClaim = (id: string, direction: 'next' | 'previous') => {
    setClaimNavigationDirection(direction);
    navigate(`/app/claims/${encodeURIComponent(id)}`);
  };
  // After a decision: the reviewer stays on this claim, and Next leads to a claim still pending.
  const refreshQueue = () => {
    invalidateReviewQueue();
    loadReviewQueue()
      .then((fresh) => setQueue((previous) => keepPlace(previous, fresh, claim.claim_id)))
      .catch(() => undefined); // the queue already shown stays usable
  };
  const undoApproval = async (claimIdToUndo = approvalNotice?.claimId) => {
    if (!claimIdToUndo) return;
    const notice = approvalNotice?.claimId === claimIdToUndo ? approvalNotice : null;
    setReviewBusy(true);
    try {
      const result = await undoWorkflowAction(claimIdToUndo);
      invalidateReviewQueue();
      if (claimIdToUndo === claim.claim_id) {
        setLoaded((current) => current ? {
          ...current,
          workflow: result,
          claim: result.modified_claim ?? current.claim,
          results: result.latest_evaluation ? onlyActive(result.latest_evaluation, current.active) : current.results,
        } : current);
      }
      setApprovalNotice(null);
      navigate(location.pathname, { replace: true, state: null });
      setReviewFeedback(`Undo complete. ${claimIdToUndo} is back in ${WORKFLOW_LABEL[result.workflow_state]}.`);
    } catch (cause) {
      setApprovalNotice({
        claimId: claimIdToUndo,
        state: notice?.state ?? loaded.workflow.workflow_state,
        error: cause instanceof Error ? cause.message : 'Undo failed.',
      });
    } finally { setReviewBusy(false); }
  };

  // Approving is signing the invoice: holding the button is the confirmation.
  const approve = async () => {
    if (!canApprove) return;
    setReviewBusy(true);
    setReviewFeedback(null);
    try {
      const result = await decideWorkflow(claim.claim_id, 'approve', 'Reviewer approved for the next submission step.');
      setLoaded({ ...loaded, workflow: result });
      setApprovalNotice({ claimId: claim.claim_id, state: 'READY_TO_SUBMIT' });
      setJustSigned(true);
      refreshQueue();
    } catch (cause) { setReviewFeedback(cause instanceof Error ? cause.message : 'Approval failed. No workflow change was confirmed.'); }
    finally { setReviewBusy(false); }
  };

  const submitRejection = async () => {
    const reason = rejectionReason.trim();
    // Holding the button is the confirmation, as for signing.
    if (!reason) return;
    setReviewBusy(true);
    try {
      const result = await decideWorkflow(claim.claim_id, 'reject', reason, rejectionNotes.trim());
      setLoaded({ ...loaded, workflow: result }); setReviewModal(null);
      setApprovalNotice({ claimId: claim.claim_id, state: 'REJECTED' });
      refreshQueue();
    } catch (cause) { setReviewFeedback(cause instanceof Error ? cause.message : 'Rejection failed. No workflow change was confirmed.'); }
    finally { setReviewBusy(false); }
  };

  const submitInformationRequest = async () => {
    setReviewBusy(true);
    try {
      const result = await requestInformation(claim.claim_id, {
        physician_name: physicianName.trim(), recipient_reference: recipientReference.trim(),
        message: requestMessage.trim(), reason: requestReason.trim(),
        findings: notes.map((item) => item.ruleId),
      });
      setLoaded({ ...loaded, workflow: result }); setReviewModal(null); setRequestPreview(false);
      setApprovalNotice({ claimId: claim.claim_id, state: 'WAITING_FOR_INFORMATION' });
      refreshQueue();
    } catch (cause) { setReviewFeedback(cause instanceof Error ? cause.message : 'The request could not be saved.'); }
    finally { setReviewBusy(false); }
  };

  const submitPhysicianResponse = async () => {
    setReviewBusy(true);
    setReviewFeedback(null);
    try {
      const result = await recordPhysicianResponse(claim.claim_id, physicianResponse.trim(), responseSender.trim() || undefined);
      setLoaded({ ...loaded, workflow: result });
      setReviewModal(null);
      setReviewFeedback('Physician response recorded for review.');
      setPhysicianResponse('');
      setResponseSender('');
    } catch (cause) {
      setReviewFeedback(cause instanceof Error ? cause.message : 'The physician response could not be recorded.');
    } finally { setReviewBusy(false); }
  };

  const saveOverride = async (modified: BackendClaim, justification: string, message: string) => {
    setReviewBusy(true);
    try {
      const result = await applyClaimOverride(claim.claim_id, modified, justification);
      setLoaded({ ...loaded, claim: result.modified_claim, results: onlyActive(result.evaluation, loaded.active), workflow: result });
      setApprovalNotice({ claimId: claim.claim_id, state: 'PENDING_REVIEW' });
      setReviewModal(null);
      setInlineEdit(null);
      setOpenId(null);
      setReviewFeedback(message);
      return true;
    } catch (cause) {
      setReviewFeedback(cause instanceof Error ? cause.message : 'Override failed; no updated claim was confirmed.');
      return false;
    } finally { setReviewBusy(false); }
  };

  const submitOverride = async () => {
    let modified: BackendClaim;
    try { modified = JSON.parse(overrideJson) as BackendClaim; }
    catch { setReviewFeedback('The claim editor must contain valid JSON.'); return; }
    await saveOverride(modified, overrideJustification.trim(), 'Override saved and the rule engine reran. Claim is back in revalidation.');
  };

  // A blank filled in on the invoice is a claim edit like any other: before and after, a reason, a re-run.
  // An "often fixed by" field (lists as *): edit it in place when it is a blank field the inline
  // editor knows, else open the full claim editor; without edit rights, just show where it is.
  const openFixPath = (pattern: string) => {
    let path = pattern;
    if (pattern.includes('/*/')) {
      const count = Array.isArray(claim.lines) ? claim.lines.length : 0;
      const blank = Array.from({ length: count }, (_, index) => pattern.replace('/*/', `/${index}/`))
        .find((candidate) => isBlank(valueAt(claim, candidate)));
      path = blank ?? pattern.replace('/*/', '/0/');
    }
    cite(path, 'go');
    if (!canEdit) return;
    if (blankField(path) && isBlank(valueAt(claim, path))) startInlineEdit(path);
    else startOverride();
  };
  const startInlineEdit = (path: string) => {
    if (!canEdit) {
      setReviewFeedback(!mayReview ? 'Your role reads claims; reviewers and administrators edit them.' : workflowState === 'WAITING_FOR_INFORMATION' || workflowState === 'INFORMATION_RECEIVED'
        ? 'Record and re-evaluate the physician response before editing the claim.'
        : 'The claim cannot be edited right now.');
      return;
    }
    setInlineEdit({ path, value: '', reason: '' });
    window.requestAnimationFrame(() => document.getElementById('iv-blank-input')?.focus());
  };
  const saveInlineEdit = async () => {
    if (!inlineEdit) return;
    const field = blankField(inlineEdit.path);
    const raw = inlineEdit.value.trim();
    const next = field?.type === 'number' ? Number(raw) : raw;
    if (raw === '' || (field?.type === 'number' && !Number.isFinite(next as number)) || !inlineEdit.reason.trim()) return;
    await saveOverride(
      withValueAt(claim, inlineEdit.path, next),
      inlineEdit.reason.trim(),
      `Filled in ${inlineEdit.path} and re-ran the rules.`,
    );
  };

  const rerun = async () => {
    setRerunning(true);
    setRerunError(null);
    try {
      const result = await revalidateClaim(claim.claim_id, claim);
      setLoaded({ ...loaded, workflow: result, results: onlyActive(result.evaluation, loaded.active) });
    } catch (cause) {
      setRerunError(cause instanceof Error ? cause.message : 'The rules could not be re-run.');
    } finally {
      setRerunning(false);
    }
  };

  const startOverride = () => {
    setOverrideJson(JSON.stringify(claim, null, 2));
    setOverrideJustification('');
    setOverrideAdvanced(false);
    setReviewModal('override');
  };
  const startInformationRequest = (reason?: string) => {
    if (reason) setRequestReason((current) => citing(reason)(current));
    setRequestPreview(false);
    setReviewModal('information');
  };

  // "Use as reason" on a passage: cite it in the decision the reviewer picked and open that form.
  // The reviewer still writes, reviews and submits the decision.
  const citing = (reference: string) => (text: string) =>
    text.includes(reference) ? text : text.trim() ? `${text.trim()}\n${reference}` : reference;
  const useEvidence = (reference: string, target: ReasonTarget) => {
    if (target === 'reject') {
      setRejectionReason(citing(reference));
      setReviewModal('reject');
    } else if (target === 'information') {
      startInformationRequest(reference);
    } else {
      startOverride();
      setOverrideJustification(reference);
    }
  };

  const exportClaim = () => {
    const body = JSON.stringify({ claim, results: loaded.results }, null, 2);
    const url = URL.createObjectURL(new Blob([body], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `${claim.claim_id}.json`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
  };
  const toggleFhir = (open = !fhirOpen) => {
    setFhirStatus(open ? 'Building the FHIR payload…' : '');
    setFhirOpen(open);
    if (open) window.requestAnimationFrame(() => document.getElementById('iv-fhir')?.scrollIntoView({ block: 'nearest' }));
  };
  const copyFhir = () => {
    if (fhir.state !== 'ready' || !navigator.clipboard) return;
    navigator.clipboard.writeText(JSON.stringify(fhir.payload, null, 2)).then(() => {
      setFhirCopied(true);
      window.setTimeout(() => setFhirCopied(false), 1600);
    }, () => undefined);
  };

  // ── Notes ──
  // Opening a note closes the one before it, which moves everything under it: once the new
  // layout is in, bring the opened note's top back into view if it left it.
  const openNote = (ruleId: string | null) => {
    setOpenId(ruleId);
    if (!ruleId) return;
    window.requestAnimationFrame(() => window.requestAnimationFrame(() => {
      const note = marginRef.current?.querySelector<HTMLElement>(`[data-note="${CSS.escape(ruleId)}"]`);
      if (!note) return;
      const top = note.getBoundingClientRect().top;
      if (top >= 8 && top <= window.innerHeight - 160) return;
      const behavior = window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
      note.scrollIntoView({ block: 'start', behavior });
    }));
  };
  const stepNote = (direction: 1 | -1) => {
    const index = notes.findIndex((finding) => finding.ruleId === openId);
    const next = notes[index + direction];
    if (next) openNote(next.ruleId);
  };
  const cite = (path: string, mode: 'on' | 'off' | 'go') => {
    const shown = [...shownPaths].find((candidate) => path === candidate || path.startsWith(`${candidate}/`)) ?? path;
    setCitedPath(mode === 'off' ? null : shown);
    if (mode === 'go') {
      const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      paperRef.current?.querySelector(`[data-path="${CSS.escape(shown)}"]`)?.scrollIntoView({ block: 'center', behavior: reduce ? 'auto' : 'smooth' });
    }
  };
  const firstBlank = [...anchors.values()].find((path) => blankField(path) && isBlank(valueAt(claim, path)));

  commands.current = {
    next: nextId ? () => openClaim(nextId, 'next') : undefined,
    previous: previousId ? () => openClaim(previousId, 'previous') : undefined,
    approve: canApprove ? () => void approve() : undefined,
    request: canRequest ? () => startInformationRequest() : undefined,
    reject: canReject ? () => setReviewModal('reject') : undefined,
    edit: canEdit ? startOverride : undefined,
    fillBlank: firstBlank ? () => startInlineEdit(firstBlank) : undefined,
    openNote: notes[0] ? () => openNote(notes.find((finding) => !loaded.recorded.has(finding.ruleId))?.ruleId ?? notes[0].ruleId) : undefined,
    rerun: canRerun ? () => void rerun() : undefined,
    closeNote: openId ? () => setOpenId(null) : undefined,
  };

  // ── The invoice ──
  const openFinding = notes.find((finding) => finding.ruleId === openId);
  const lit = new Set<string>();
  // The open note's field, and any value it found missing; a rule may read many more.
  if (openFinding) {
    lit.add(anchors.get(openFinding.ruleId)!);
    for (const item of openFinding.evidence) if (shownPaths.has(item.path) && isBlank(item.value)) lit.add(item.path);
  }
  if (hoverId && anchors.get(hoverId)) lit.add(anchors.get(hoverId)!);
  if (citedPath) lit.add(citedPath);
  const marks = new Map<string, Array<{ number: number; finding: Finding }>>();
  notes.forEach((finding, index) => {
    const path = anchors.get(finding.ruleId)!;
    marks.set(path, [...(marks.get(path) ?? []), { number: index + 1, finding }]);
  });
  const markers = (path: string) => (marks.get(path) ?? []).map(({ number, finding }) => (
    <button
      key={finding.ruleId}
      type="button"
      className={`iv-fn is-${noteKind(finding)}${loaded.recorded.has(finding.ruleId) ? ' is-done' : ''}`}
      data-mark={finding.ruleId}
      aria-label={`Note ${number}, ${finding.ruleId}`}
      onClick={() => openNote(finding.ruleId)}
    >
      {number}
    </button>
  ));
  const field = (path: string, display: ReactNode, editing = true) => {
    const value = valueAt(claim, path);
    const blank = editing && blankField(path) && isBlank(value);
    const content = inlineEdit?.path === path ? (
      <input
        id="iv-blank-input"
        className="iv-blank-in mono"
        type={blankField(path)!.type}
        step={blankField(path)!.type === 'number' ? '0.01' : undefined}
        aria-label={`Fill in the ${blankField(path)!.label}`}
        value={inlineEdit.value}
        onChange={(event) => setInlineEdit({ ...inlineEdit, value: event.target.value })}
        onKeyDown={(event) => {
          if (event.key === 'Escape') setInlineEdit(null);
          if (event.key === 'Enter') void saveInlineEdit();
        }}
      />
    ) : blank && canEdit ? (
      <button type="button" className="iv-blank" aria-label={`Fill in the ${blankField(path)!.label}`} onClick={() => startInlineEdit(path)}>fill in</button>
    ) : display;
    // The value and its footnote markers stay together, so a marker is read as belonging to it.
    return (
      <span className={`iv-val${marks.has(path) ? ' has-marks' : ''}`}>
        <span className={`iv-anchor${lit.has(path) ? ' is-lit' : ''}`} data-path={path}>{content}</span>
        {marks.has(path) && <span className="iv-fns">{markers(path)}</span>}
      </span>
    );
  };
  // Number columns keep a slot on the right for footnote markers, as wide as the most markers
  // any row has in that column, so every value (and the header) stays in one straight column.
  const slot = (name: string) => {
    const most = Math.max(0, ...lines.map((_, index) => marks.get(`/lines/${index}/${name}`)?.length ?? 0));
    return most ? { paddingRight: `${most * 19 + 4}px` } : undefined;
  };
  const inlineFix = (paths: (path: string) => boolean) => inlineEdit && paths(inlineEdit.path) && (
    <div className="iv-inline-fix">
      <span className="iv-small"><b>Fill in the {blankField(inlineEdit.path)?.label}.</b> Saved with before and after values and your reason; the rules re-run.</span>
      <label className="visually-hidden" htmlFor="iv-blank-reason">Reason for the change</label>
      <textarea
        id="iv-blank-reason"
        placeholder="Why this value? For example: confirmed with the clinic."
        value={inlineEdit.reason}
        onChange={(event) => setInlineEdit({ ...inlineEdit, reason: event.target.value })}
      />
      <div className="iv-row-end">
        <button type="button" className="iv-btn" onClick={() => setInlineEdit(null)}>Cancel</button>
        <button
          type="button"
          className="iv-btn is-primary"
          disabled={reviewBusy || inlineEdit.value.trim() === '' || !inlineEdit.reason.trim()}
          onClick={() => void saveInlineEdit()}
        >
          {reviewBusy ? 'Saving…' : 'Save and re-run'}
        </button>
      </div>
    </div>
  );

  // The claim's state: the Sentinel shield, then where the workflow stands.
  const stamp: { shield: ShieldState; word: string; detail: string; tone: string } = scanning || rerunning
    ? { shield: 'scanning', word: 'Checking rules…', detail: `${loaded.results.length} rules`, tone: '' }
    : workflowState === 'READY_TO_SUBMIT'
      ? { shield: 'pass', word: 'Approved', detail: 'ready to submit', tone: 'is-pass' }
      : workflowState === 'REJECTED'
        ? { shield: 'fail', word: 'Rejected', detail: 'by the reviewer', tone: 'is-fail' }
        : workflowState === 'WAITING_FOR_INFORMATION'
          ? { shield: 'uncertain', word: 'On hold', detail: 'information requested', tone: 'is-unable' }
          : { shield: SHIELD_FOR_STATUS[status], word: status, detail: `${failedCount} failed · ${unableCount} unable`, tone: STATUS_WORD[status] };
  const lineTotal = lines.reduce((sum, line) => sum + (typeof line.net_amount === 'number' ? line.net_amount : 0), 0);
  const dockTitle = `${WORKFLOW_LABEL[workflowState]}${scanning || rerunning
    ? ' · checking rules'
    : workflowState === 'PENDING_REVIEW' && approveBlocked
      ? ` · ${blockingRules.join(', ')} ${blockingRules.length === 1 ? 'blocks' : 'block'} signing`
      : canApprove ? ' · ready to sign' : ''}`;
  const signedBy = approval ? String(approval.actor ?? '') : '';
  const signedAt = approval && typeof approval.timestamp === 'string' ? formatActivityTime(approval.timestamp) : null;
  const latestResponse = loaded.workflow.responses?.[loaded.workflow.responses.length - 1];

  let overrideDraft: Record<string, unknown> = {};
  let overrideParseError = false;
  try {
    const parsed: unknown = JSON.parse(overrideJson);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) overrideDraft = parsed as Record<string, unknown>;
    else overrideParseError = true;
  } catch { overrideParseError = true; }
  const updateOverrideField = (key: string, value: string, numeric = false, nullable = false) => {
    if (overrideParseError) return;
    const nextValue = value === '' && nullable ? null : numeric && value !== '' ? Number(value) : value;
    setOverrideJson(JSON.stringify({ ...overrideDraft, [key]: nextValue }, null, 2));
  };
  const changedOverrideFields = overrideParseError ? [] : Object.keys(overrideDraft).filter((key) => JSON.stringify(overrideDraft[key]) !== JSON.stringify((claim as unknown as Record<string, unknown>)[key]));

  // One finding in the margin: a numbered note to work through, or (index -1) one kept for reference.
  const renderNote = (finding: Finding, index: number) => {
    const reference = index < 0;
    const path = anchors.get(finding.ruleId);
    return (
      <FindingNote
        key={finding.ruleId}
        claim={claim}
        finding={finding}
        number={index + 1}
        total={notes.length}
        reference={reference}
        explanationVersion={explanationVersions[finding.ruleId] ?? 0}
        expanded={finding.ruleId === openId}
        recorded={reference ? undefined : loaded.recorded.get(finding.ruleId)}
        onToggle={() => openNote(openId === finding.ruleId ? null : finding.ruleId)}
        onStep={stepNote}
        onHover={(on) => setHoverId(on && !reference ? finding.ruleId : null)}
        onCite={cite}
        fix={reference ? null : path && blankField(path) && isBlank(valueAt(claim, path)) && canEdit
          ? { label: `Fill in the ${blankField(path)!.label}`, onClick: () => startInlineEdit(path) }
          : canEdit ? { label: 'Edit the claim', onClick: startOverride } : null}
        onAsk={!reference && canRequest ? () => startInformationRequest(`${finding.ruleId}: ${finding.summary || finding.title}`) : null}
        onUseText={reference ? null : reasonTargets.includes('information')
          ? (text) => startInformationRequest(text)
          : reasonTargets.includes('reject')
            ? (text) => { setRejectionReason(citing(text)); setReviewModal('reject'); }
            : null}
        documentsVersion={documentsVersion}
        reasonTargets={reasonTargets}
        onUseEvidence={useEvidence}
        onFixPath={reference ? null : openFixPath}
        onVerdict={reference || !mayReview || showingPreviousClaim ? null : async (action, reason, verdict) => {
          // Audited first on the server; a dismissal's verdict also feeds learning (docs/LEARNING.md).
          await postReview(claim.claim_id, finding.ruleId, action, reason,
            finding.status as Exclude<EvaluationStatus, 'NOT_IMPLEMENTED'>, undefined, verdict);
          const label = ACTIONS.find((item) => item.api === action)?.recorded ?? 'Recorded';
          setLoaded((current) => current ? { ...current, recorded: new Map(current.recorded).set(finding.ruleId, label) } : current);
        }}
      />
    );
  };

  return (
    <div className="review-page invoice-review">
      <div className="iv-desk-bg" aria-hidden="true" />
      {showingPreviousClaim && claimNavigationDirection && (
        <p className="review-page-transition" role="status">Heading to the {claimNavigationDirection} claim…</p>
      )}
      <div className="iv-top">
        <div className="iv-crumb">
          <button type="button" className="iv-link" onClick={goBack}>Back</button>
          <span aria-hidden="true">/</span>
          <b className="mono">{claim.claim_id}</b>
          {queue && queue.length > 0 && (
            <span>· {position >= 0 ? `${position + 1} of ${queue.length} in the queue` : `${queue.length} in the queue`}</span>
          )}
        </div>
        {queue && queue.length > 0 && (
          <>
            <button type="button" className="iv-btn" title={shortcutHint('previous')} aria-keyshortcuts={ariaShortcut('previous')} disabled={!previousId} onClick={() => previousId && openClaim(previousId, 'previous')}>Previous <kbd>K</kbd></button>
            <button type="button" className="iv-btn" title={shortcutHint('next')} aria-keyshortcuts={ariaShortcut('next')} disabled={!nextId} onClick={() => nextId && openClaim(nextId, 'next')}>Next claim <kbd>J</kbd></button>
          </>
        )}
        {others.length > 0 && (
          <span className="iv-presence" role="status" title="Advisory only: both of you can still act; the server refuses a decision that no longer applies.">
            <span className="iv-presence-dot" aria-hidden="true" />
            {others.length === 1
              ? `${others[0].display_name} is reviewing this claim`
              : `${others[0].display_name} and ${others.length - 1} other${others.length > 2 ? 's' : ''} are reviewing this claim`}
          </span>
        )}
        <span className="iv-spacer" />
        {rerunError && <span className="iv-err" role="alert">{rerunError}</span>}
        <button type="button" className="iv-btn" title={shortcutHint('rerun')} aria-keyshortcuts={ariaShortcut('rerun')} onClick={() => void rerun()} disabled={!canRerun}>
          {rerunning ? 'Re-running…' : <>Re-run rules <kbd>⇧R</kbd></>}
        </button>
      </div>

      <div className="iv-desk" ref={deskRef}>
        <svg className="iv-threads" ref={threadsRef} aria-hidden="true" />

        <article className="iv-paper" ref={paperRef} aria-label="Claim invoice">
          <header className="iv-head">
            <div>
              {/* The claim is the subject of the page; the provider is who sent it. */}
              <h1 className="iv-claim-id">{field('/claim_id', claim.claim_id, false)}</h1>
              <span className="iv-sub">
                <b className="iv-provider">{context.providerNames.get(claim.provider_id || '') || claim.provider_id || 'Unknown provider'}</b>
                {' · '}Provider {field('/provider_id', <span className="mono">{claim.provider_id || '—'}</span>, false)}
                {' · '}{context.serviceNames.get(firstCode) || 'Service not on file'}
              </span>
              <span className="iv-sub iv-sub-meta">
                Invoice <b>{field('/invoice_number', claim.invoice_number || '—')}</b>
                {' · '}Submitted <b>{field('/submission_date', claim.submission_date || '—', false)}</b>
              </span>
            </div>
            <div className="iv-sentinel">
              <StatusShield state={stamp.shield} size={56} label={`Claim status: ${stamp.word}`} />
              <b className={stamp.tone}>{stamp.word}</b>
              <small>{stamp.detail}</small>
            </div>
          </header>

          <section className="iv-parties" aria-label="Parties">
            <div className="iv-fld"><span className="iv-label">Patient</span><b>{field('/patient_id', claim.patient_id || '—', false)}</b></div>
            <div className="iv-fld"><span className="iv-label">Member</span><b>{field('/member_id', claim.member_id || '—')}</b></div>
            <div className="iv-fld"><span className="iv-label">Payer plan</span><b>{field('/policy_id', [claim.payer_id, claim.policy_id].filter(Boolean).join(' · ') || '—', false)}</b></div>
            <div className="iv-fld"><span className="iv-label">Diagnosis</span><b>{field('/diagnosis_code', claim.diagnosis_code || '—')}</b></div>
            <div className="iv-fld"><span className="iv-label">Coverage</span><b>{claim.coverage?.status || '—'}{claim.coverage?.end_date ? ` to ${claim.coverage.end_date}` : ''}</b></div>
            <div className="iv-fld"><span className="iv-label">Currency</span><b>{field('/currency', claim.currency || '—', false)}</b></div>
          </section>
          {inlineFix((path) => !path.startsWith('/lines') && path !== '/total_amount')}

          <section aria-label="Service lines">
            <div className="iv-table-wrap">
              <table className="iv-lines">
                <thead>
                  <tr>
                    <th scope="col">Service</th>
                    <th scope="col" className="is-r" style={slot('service_date')}>Date</th>
                    <th scope="col" className="is-r" style={slot('quantity')}>Qty</th>
                    <th scope="col" className="is-r" style={slot('unit_price')}>Unit {claim.currency || ''}</th>
                    <th scope="col" className="is-r" style={slot('net_amount')}>Amount {claim.currency || ''}</th>
                  </tr>
                </thead>
                <tbody>
                  {lines.map((line, index) => (
                    <tr key={line.line_id || index}>
                      <td>
                        <span className="iv-code">{line.line_id ? `${line.line_id} · ` : ''}{field(`/lines/${index}/service_code`, line.service_code || '—', false)}</span>
                        <span className="iv-desc">
                          {context.serviceNames.get(line.service_code || '') || 'Service not on file'}
                          {' · '}{field(`/lines/${index}/authorization_id`, line.authorization_id ? `auth ${line.authorization_id}` : 'no authorization', false)}
                        </span>
                      </td>
                      <td className="is-r mono" style={slot('service_date')}>{field(`/lines/${index}/service_date`, line.service_date || '—')}</td>
                      <td className="is-r mono" style={slot('quantity')}>{field(`/lines/${index}/quantity`, line.quantity ?? '—')}</td>
                      <td className="is-r mono" style={slot('unit_price')}>{field(`/lines/${index}/unit_price`, amount(line.unit_price))}</td>
                      <td className="is-r mono" style={slot('net_amount')}>{field(`/lines/${index}/net_amount`, amount(line.net_amount))}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {inlineFix((path) => path.startsWith('/lines'))}
          </section>

          <section className="iv-totals" aria-label="Totals">
            <span className="iv-small">Line total</span><span className="mono is-r">{amount(lineTotal)}</span>
            <span className="iv-grand">Total {claim.currency || ''}</span>
            <span className="iv-grand mono is-r">{field('/total_amount', amount(claim.total_amount))}</span>
          </section>
          {inlineFix((path) => path === '/total_amount')}

          <DocumentsPanel claim={claim} onChanged={() => setDocumentsVersion((version) => version + 1)} />
          {markers('/attachments').length > 0 && <div className="iv-att-marks">Notes on the attachments {markers('/attachments')}</div>}

          {(latestResponse || loaded.workflow.latest_request) && (
            <section className="iv-letters" aria-labelledby="iv-letters-heading">
              <h2 id="iv-letters-heading" className="iv-label">Correspondence</h2>
              {loaded.workflow.latest_request && (
                <div className="iv-letter">
                  <b>Information requested</b> <span className="iv-small">({String(loaded.workflow.latest_request.delivery_status).replaceAll('_', ' ')})</span>
                  <p>{String(loaded.workflow.latest_request.message)}</p>
                </div>
              )}
              {latestResponse && (
                <div className="iv-letter is-reply">
                  <b>Physician response</b>{' '}
                  <time className="iv-small" dateTime={latestResponse.created_at}>{formatActivityTime(latestResponse.created_at) ?? latestResponse.created_at}</time>
                  {latestResponse.sender && <p className="iv-small">From {latestResponse.sender}</p>}
                  <p>{latestResponse.response}</p>
                  <p className="iv-small">Recorded by {latestResponse.intake_actor}; sender details are reviewer supplied and have not been externally verified.</p>
                </div>
              )}
            </section>
          )}

          <footer className="iv-foot">
            <div>
              <span className="iv-label">History</span>
              {recentActivity.length ? (
                <ol className="iv-history">
                  {recentActivity.map(({ event, formattedTime }) => (
                    <li key={event.index}><time dateTime={event.timestamp}>{formattedTime}</time>{activityLabel(event).label} · {event.actor}</li>
                  ))}
                </ol>
              ) : <p className="iv-small">No recent activity for this claim.</p>}
              {recentActivity.length > 0 && <Link className="iv-link iv-history-all" to="/app/audit">Show all activity</Link>}
              <div className="iv-tools" role="toolbar" aria-label="Document tools">
                <button type="button" className="iv-tool" aria-expanded={fhirOpen} aria-controls="iv-fhir" onClick={() => toggleFhir()}><Icon name="fhir" />FHIR payload</button>
                <button type="button" className="iv-tool" onClick={exportClaim}><Icon name="export" />Export</button>
                <Link className="iv-tool" to="/app/audit"><Icon name="audit" />Audit trail</Link>
              </div>
            </div>

            <div className="iv-signature">
              {workflowState === 'READY_TO_SUBMIT' ? (
                <>
                  <span className="iv-label">Reviewer signature</span>
                  <div className="iv-sign-line"><svg viewBox="0 0 220 60" aria-hidden="true"><path ref={signatureRef} d={SIGNATURE_PATH} /></svg></div>
                  <span className="iv-small">
                    {signedBy || 'Reviewer'}{signedAt ? ` · approved ${signedAt}` : ''}
                    {(!approvalNotice || approvalNotice.claimId !== claim.claim_id) && (
                      <> · <button type="button" className="iv-link" disabled={reviewBusy || showingPreviousClaim} onClick={() => void undoApproval(claim.claim_id)}>Undo decision</button></>
                    )}
                  </span>
                </>
              ) : workflowState === 'REJECTED' ? (
                <>
                  <span className="iv-label">Rejected</span>
                  {loaded.workflow.rejection && (
                    <p className="iv-rejected">{loaded.workflow.rejection.reason}{loaded.workflow.rejection.notes && <> · {loaded.workflow.rejection.notes}</>}</p>
                  )}
                  <div className="iv-row">
                    <button type="button" className="iv-btn" disabled={!canEdit} onClick={startOverride}>Correct and reopen</button>
                    {(!approvalNotice || approvalNotice.claimId !== claim.claim_id) && (
                      <button type="button" className="iv-btn" disabled={reviewBusy || showingPreviousClaim} onClick={() => void undoApproval(claim.claim_id)}>Undo decision</button>
                    )}
                  </div>
                </>
              ) : null}
            </div>
          </footer>

          {fhirOpen && (
            <section className="iv-fhir" id="iv-fhir" aria-label="FHIR payload">
              <div className="iv-fhir-h">
                <span><b>FHIR R4 Bundle</b><small>Claim and coverage, built from this invoice</small></span>
                <span className="iv-row">
                  <button type="button" className="iv-tool" disabled={fhir.state !== 'ready'} onClick={copyFhir}><Icon name="copy" size={14} />{fhirCopied ? 'Copied' : 'Copy'}</button>
                  <button type="button" className="iv-tool is-icon" aria-label="Close FHIR payload" onClick={() => toggleFhir(false)}><Icon name="close" size={14} /></button>
                </span>
              </div>
              <pre className="iv-fhir-code">
                {fhir.state === 'loading' ? 'Building the FHIR payload…'
                  : fhir.state === 'error' ? 'The FHIR payload could not be built.'
                    : JSON.stringify(fhir.payload, null, 2)}
              </pre>
            </section>
          )}
          {/* Announce the state only; reading the whole payload aloud helps nobody. */}
          <span className="visually-hidden" role="status">{fhirStatus}</span>
        </article>

        <aside className="iv-margin" ref={marginRef} aria-label="Rule findings">
          <div className="iv-margin-h">
            <h2>Findings</h2>
            <span className="iv-small">{scanning ? '' : notes.length ? `${reviewedCount} of ${notes.length} reviewed` : 'all clear'}</span>
          </div>
          <div className="iv-notes">
            {scanning ? (
              <div className="iv-note is-scanning">
                <StatusShield state="scanning" size={40} label="Checking the rules" />
                <span><b>Checking {loaded.results.length} rules</b><span className="iv-small">Notes appear beside the fields they are about.</span></span>
              </div>
            ) : (
              <>
                {NOTE_ORDER.map((result) => {
                  const members = notes.filter((finding) => finding.result === result);
                  if (members.length === 0) return null;
                  return (
                    <div key={result} className="iv-group">
                      <div className="iv-group-h">
                        <span className={`result-word is-${result.toLowerCase()}`}><StatusIcon result={result} />{RESULT_LABEL[result]}</span>
                        <span className="mono">{members.length}</span>
                      </div>
                      {members.map((finding) => renderNote(finding, notes.indexOf(finding)))}
                    </div>
                  );
                })}
                {REFERENCE_ORDER.map((result) => {
                  const members = findings.filter((finding) => finding.result === result);
                  if (members.length === 0) return null;
                  const open = openGroups[result];
                  return (
                    <div key={result} className="iv-group">
                      <button
                        type="button"
                        className="iv-group-h is-toggle"
                        aria-expanded={open}
                        onClick={() => setOpenGroups((current) => ({ ...current, [result]: !current[result] }))}
                      >
                        <span className={`result-word is-${result.toLowerCase()}`}><StatusIcon result={result} />{RESULT_LABEL[result]}</span>
                        <span className="mono">{members.length}</span>
                        <span className="iv-small">{open ? 'Hide' : 'Show'}</span>
                        <svg className="iv-chev" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6" /></svg>
                      </button>
                      {open && members.map((finding) => renderNote(finding, -1))}
                    </div>
                  );
                })}
              </>
            )}
          </div>
        </aside>
      </div>

      {(approvalNotice || reviewFeedback) && (
        <div className="iv-toast" role="status">
          {approvalNotice ? (
            <>
              <span>{latestActionIsClaimEdit && approvalNotice.claimId === claim.claim_id
                ? 'Claim edits saved and the rules re-ran.'
                : <><strong>{approvalNotice.claimId}</strong> is now in <strong>{WORKFLOW_LABEL[approvalNotice.state]}</strong>.</>}</span>
              <button type="button" disabled={reviewBusy} onClick={() => void undoApproval()}>{reviewBusy ? 'Undoing…' : latestActionIsClaimEdit && approvalNotice.claimId === claim.claim_id ? 'Undo edit' : 'Undo'}</button>
              {approvalNotice.error && <span role="alert">{approvalNotice.error}</span>}
              <button type="button" className="is-icon" aria-label="Close" onClick={() => setApprovalNotice(null)}><Icon name="close" size={13} /></button>
            </>
          ) : <span>{reviewFeedback}</span>}
        </div>
      )}

      <div className="iv-decide" aria-label="Review actions">
        <div className="iv-decide-in">
          <div className="iv-decide-state">
            <StatusShield state={stamp.shield} size={30} />
            <span>
              <b key={dockTitle}>{dockTitle}</b>
            </span>
          </div>
          {approvalCheck && (approvalCheck.claim_unchanged === false || approvalCheck.rules_unchanged === false) && (
            <span className="iv-small" role="status">
              {approvalCheck.claim_unchanged === false
                ? 'This claim changed after it was approved: the approval no longer covers it.'
                : 'The rules changed after this claim was approved: re-run them before it is submitted.'}
            </span>
          )}
          {!mayReview ? (
            <span className="iv-small">Your role reads claims and their history. Reviewers and administrators record decisions.</span>
          ) : <>
          {workflowState === 'WAITING_FOR_INFORMATION' && (
            <button type="button" className="iv-dbtn" disabled={reviewBusy} onClick={() => setReviewModal('response')}>Record response</button>
          )}
          {workflowState === 'INFORMATION_RECEIVED' ? (
            <button type="button" className="iv-dbtn is-primary" disabled={rerunning || reviewBusy} onClick={() => void rerun()}>
              {rerunning ? 'Re-evaluating…' : 'Re-evaluate claim'}
            </button>
          ) : (
            <>
              <button type="button" className="iv-dbtn" disabled={!canEdit} aria-keyshortcuts={claimDecided ? undefined : ariaShortcut('edit')} title={workflowState === 'WAITING_FOR_INFORMATION' ? 'Record the physician response before editing the claim' : claimDecided ? undefined : shortcutHint('edit')} onClick={startOverride}>
                {claimDecided ? 'Correct and reopen' : <>Edit claim <kbd>E</kbd></>}
              </button>
              {!claimDecided && (
                <>
                  <button type="button" className="iv-dbtn" title={shortcutHint('request')} aria-keyshortcuts={ariaShortcut('request')} disabled={!canRequest} onClick={() => startInformationRequest()}>Request info <kbd>I</kbd></button>
                  <button type="button" className="iv-dbtn is-danger" title={shortcutHint('reject')} aria-keyshortcuts={ariaShortcut('reject')} disabled={!canReject} onClick={() => setReviewModal('reject')}>Reject <kbd>X</kbd></button>
                  {canApprove
                    ? <HoldButton className="iv-dbtn is-primary" shortcut={ariaShortcut('approve')} onConfirm={() => void approve()}><span>Hold to sign</span><kbd>A</kbd></HoldButton>
                    : <button type="button" className="iv-dbtn is-primary" disabled>{reviewBusy ? 'Saving…' : 'Sign'}</button>}
                </>
              )}
              {claimDecided && <button type="button" className="iv-dbtn is-primary" disabled>{workflowState === 'READY_TO_SUBMIT' ? 'Signed' : 'Rejected'}</button>}
            </>
          )}
          </>}
        </div>
      </div>

      {reviewModal === 'reject' && (
        <Modal
          tone="fail"
          icon={<><circle cx="12" cy="12" r="9" /><path d="m9 9 6 6M15 9l-6 6" /></>}
          title="Reject claim"
          subtitle={`${claim.claim_id} · ${context.providerNames.get(claim.provider_id || '') || claim.provider_id || 'Unknown provider'}`}
          busy={reviewBusy}
          onClose={() => setReviewModal(null)}
          note="Recorded in the audit trail with your name. You can undo it right after."
          actions={rejectionReason.trim() && !reviewBusy
            ? <HoldButton className="iv-btn is-danger" onConfirm={() => void submitRejection()}><span>Hold to reject</span></HoldButton>
            : <button type="button" className="iv-btn is-danger" disabled>{reviewBusy ? 'Saving…' : 'Hold to reject'}</button>}
        >
          <Field label="Reason" required hint="The clinic sees this reason. Say what is wrong and what would fix it.">
            <textarea className="iv-input" rows={4} autoFocus value={rejectionReason} onChange={(event) => setRejectionReason(event.target.value)} placeholder="For example: the service date is after the coverage end date." />
          </Field>
          {notes.length > 0 && (
            <ReasonChips findings={notes} onPick={(text) => setRejectionReason((current) => citing(text)(current))} />
          )}
          <Field label="Internal notes" hint="Only reviewers see these.">
            <textarea className="iv-input" rows={2} value={rejectionNotes} onChange={(event) => setRejectionNotes(event.target.value)} />
          </Field>
        </Modal>
      )}

      {reviewModal === 'information' && (
        <Modal
          tone="accent"
          icon={<path d="M4 5h16v11H8l-4 4z" />}
          title="Request information"
          subtitle="From the treating physician or the clinic"
          busy={reviewBusy}
          onClose={() => setReviewModal(null)}
          steps={['Write', 'Review']}
          step={requestPreview ? 1 : 0}
          note="Recorded for follow-up. No delivery service is configured, so nothing is sent."
          actions={requestPreview ? (
            <>
              <button type="button" className="iv-btn" disabled={reviewBusy} onClick={() => setRequestPreview(false)}>Back to edit</button>
              <button type="button" className="iv-btn is-primary" disabled={reviewBusy} onClick={() => void submitInformationRequest()}>{reviewBusy ? 'Recording…' : 'Record request'}</button>
            </>
          ) : (
            <button
              type="button"
              className="iv-btn is-primary"
              disabled={!physicianName.trim() || !recipientReference.trim() || !requestMessage.trim() || !requestReason.trim()}
              onClick={() => setRequestPreview(true)}
            >
              Review request
            </button>
          )}
        >
          {!requestPreview ? (
            <>
              <div className="iv-field-row">
                <Field label="Physician" required>
                  <input className="iv-input" autoFocus value={physicianName} onChange={(event) => setPhysicianName(event.target.value)} placeholder="Name" />
                </Field>
                <Field label="Contact or ID" required>
                  <input className="iv-input" value={recipientReference} onChange={(event) => setRecipientReference(event.target.value)} placeholder="Email, phone or physician ID" />
                </Field>
              </div>
              <Field label="What you need" required hint="Be specific: the document, the value and the line it is about.">
                <textarea className="iv-input" rows={3} value={requestMessage} onChange={(event) => setRequestMessage(event.target.value)} placeholder="For example: the unit price of line 1 (SVC-DENTAL, 2026-04-14)." />
              </Field>
              <Field label="Why" required>
                <textarea className="iv-input" rows={2} value={requestReason} onChange={(event) => setRequestReason(event.target.value)} />
              </Field>
              {notes.length > 0 && (
                <ReasonChips findings={notes} onPick={(text) => setRequestReason((current) => citing(text)(current))} />
              )}
            </>
          ) : (
            <article className="iv-letter-preview" aria-label="Request preview">
              <dl>
                <div><dt>To</dt><dd>{physicianName} <span className="iv-faint">· {recipientReference}</span></dd></div>
                <div><dt>About</dt><dd className="mono">{claim.claim_id}</dd></div>
              </dl>
              <p className="iv-letter-body">{requestMessage}</p>
              <p className="iv-letter-why"><b>Why:</b> {requestReason}</p>
              {notes.length > 0 && <p className="iv-letter-why"><b>Findings:</b> {notes.map((item) => item.ruleId).join(', ')}</p>}
            </article>
          )}
        </Modal>
      )}

      {reviewModal === 'response' && (
        <Modal
          tone="pass"
          icon={<path d="M4 6h16v12H4zM4 7l8 6 8-6" />}
          title="Record physician response"
          subtitle="After it arrives through your own channel"
          busy={reviewBusy}
          onClose={() => setReviewModal(null)}
          note="Saved for review. The sender is not verified."
          actions={(
            <button type="button" className="iv-btn is-primary" disabled={!physicianResponse.trim() || reviewBusy} onClick={() => void submitPhysicianResponse()}>
              {reviewBusy ? 'Recording…' : 'Record response'}
            </button>
          )}
        >
          {loaded.workflow.latest_request && (
            <p className="iv-quote-block"><b>You asked:</b> {String(loaded.workflow.latest_request.message)}</p>
          )}
          <Field label="Response" required>
            <textarea className="iv-input" rows={5} autoFocus value={physicianResponse} onChange={(event) => setPhysicianResponse(event.target.value)} />
          </Field>
          <Field label="From" hint="Who sent it, as you received it.">
            <input className="iv-input" value={responseSender} onChange={(event) => setResponseSender(event.target.value)} autoComplete="off" />
          </Field>
        </Modal>
      )}

      {reviewModal === 'override' && (
        <Modal
          tone="accent"
          wide
          icon={<path d="M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4" />}
          title="Edit claim"
          subtitle="Saved with before and after values; the rules run again"
          busy={reviewBusy}
          onClose={() => setReviewModal(null)}
          note="Tip: blanks can also be filled in straight on the invoice."
          actions={(
            <button
              type="button"
              className="iv-btn is-primary"
              disabled={!overrideJustification.trim() || overrideParseError || changedOverrideFields.length === 0 || reviewBusy}
              onClick={() => void submitOverride()}
            >
              {reviewBusy ? 'Saving and re-running…' : `Save ${changedOverrideFields.length || ''} change${changedOverrideFields.length === 1 ? '' : 's'} and re-run`}
            </button>
          )}
        >
          <div className="iv-switch" role="group" aria-label="Edit mode">
            <button type="button" aria-pressed={!overrideAdvanced} onClick={() => setOverrideAdvanced(false)}>Fields</button>
            <button type="button" aria-pressed={overrideAdvanced} onClick={() => setOverrideAdvanced(true)}>Full JSON</button>
          </div>
          {overrideAdvanced ? (
            <Field label="Claim JSON" hint="For coverage, service lines, authorizations and attachments.">
              <textarea className="iv-input is-code" rows={14} aria-invalid={overrideParseError} value={overrideJson} onChange={(event) => setOverrideJson(event.target.value)} />
            </Field>
          ) : (
            <div className="iv-field-grid">
              {EDITABLE_FIELDS.map((item) => {
                const before = (claim as unknown as Record<string, unknown>)[item.key];
                const changed = changedOverrideFields.includes(item.key);
                return (
                  <Field key={item.key} label={item.label} changed={changed} hint={changed ? `Was ${before == null || before === '' ? 'empty' : String(before)}` : undefined}>
                    <input
                      className="iv-input"
                      type={item.type}
                      value={overrideDraft[item.key] == null ? '' : String(overrideDraft[item.key])}
                      onChange={(event) => updateOverrideField(item.key, event.target.value, item.type === 'number', 'nullable' in item && item.nullable)}
                    />
                  </Field>
                );
              })}
            </div>
          )}
          {overrideParseError && <p className="iv-err" role="alert">The claim JSON is not valid. Correct it before saving.</p>}
          {changedOverrideFields.length > 0 && (
            <table className="iv-diff">
              <caption>Changes</caption>
              <thead><tr><th scope="col">Field</th><th scope="col">Before</th><th scope="col">After</th></tr></thead>
              <tbody>
                {changedOverrideFields.map((key) => (
                  <tr key={key}>
                    <td className="mono">{key}</td>
                    <td className="mono is-before">{JSON.stringify((claim as unknown as Record<string, unknown>)[key]) ?? 'missing'}</td>
                    <td className="mono is-after">{JSON.stringify(overrideDraft[key]) ?? 'missing'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <Field label="Why you are changing it" required hint="Kept in the audit trail with the change.">
            <textarea className="iv-input" rows={2} value={overrideJustification} onChange={(event) => setOverrideJustification(event.target.value)} />
          </Field>
        </Modal>
      )}
    </div>
  );
}
