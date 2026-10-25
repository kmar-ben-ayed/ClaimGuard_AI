import { can } from '../api/permissions';
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import ShieldLoader from '../components/ShieldLoader';
import StatusShield, { SHIELD_FOR_STATUS } from '../components/StatusShield';
import DocumentsPanel from '../components/DocumentsPanel';
import type { ReasonTarget } from '../components/SupportingPassages';
import FindingInspector, { RESULT_LABEL, type Finding } from '../components/FindingInspector';
import { ApiError } from '../api/client';
import { getAuditEvents, type BackendAuditEvent } from '../api/audit';
import { listRules, type TrackRecord } from '../api/rules';
import { invalidateReviewQueue, loadReviewQueue, onlyActive } from '../api/reviewQueue';
import {
  exportFhirPayload,
  getDataset,
  getIngestedClaim,
  type BackendClaim,
  type FhirPayload,
  type RuleResult,
} from '../api/claims';
import { cardResult, claimStatus, loadCardContext, type CardContext, type CardRuleResult, type ClaimStatus } from '../api/claimCards';
import '../styles/claim-review.css';
import { applyClaimOverride, decideWorkflow, getWorkflow, recordPhysicianResponse, requestInformation, revalidateClaim, undoWorkflowAction, type WorkflowRecord, type WorkflowState } from '../api/workflow';

interface ClaimReviewProps {
  claimId: string;
  onNavigate: (page: string) => void;
}

// Findings groups, in the order a reviewer works through them.
const GROUPS: Array<{ result: CardRuleResult; openByDefault: boolean }> = [
  { result: 'FAIL', openByDefault: true },
  { result: 'REVIEW', openByDefault: true },
  { result: 'UNABLE', openByDefault: true },
  { result: 'PASS', openByDefault: false },
  { result: 'NA', openByDefault: false },
];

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

function formatActivityTime(timestamp: string): string | null {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return null;
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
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

function Leader({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="sheet-leader">
      <dt>{label}</dt>
      <span className="sheet-dots" aria-hidden="true" />
      <dd>{children}</dd>
    </div>
  );
}

function money(amount: unknown, currency: unknown): string {
  if (typeof amount !== 'number') return '—';
  try {
    return new Intl.NumberFormat('en', { style: 'currency', currency: typeof currency === 'string' && currency ? currency : 'SAR' }).format(amount);
  } catch {
    return String(amount);
  }
}

export default function ClaimReview({ claimId }: ClaimReviewProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const inspectorRef = useRef<HTMLElement>(null);
  const [queue, setQueue] = useState<string[] | null>(null);
  const [claimNavigationDirection, setClaimNavigationDirection] = useState<'next' | 'previous' | null>(null);
  const [fhirStatus, setFhirStatus] = useState('');
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [openGroups, setOpenGroups] = useState<Record<string, boolean>>(
    () => Object.fromEntries(GROUPS.map((group) => [group.result, group.openByDefault])),
  );
  const [rerunning, setRerunning] = useState(false);
  const [rerunError, setRerunError] = useState<string | null>(null);
  const [fhirOpen, setFhirOpen] = useState(false);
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

  useEffect(() => {
    setApprovalNotice((location.state as { workflowNotice?: { claimId: string; state: WorkflowState } } | null)?.workflowNotice ?? null);
  }, [location.key, location.state]);

  useEffect(() => {
    if (loaded?.claim.claim_id === claimId) setClaimNavigationDirection(null);
  }, [claimId, loaded?.claim.claim_id]);
  // Bumped when the claim's documents change, so open evidence is searched again.
  const [documentsVersion, setDocumentsVersion] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const openedAt = performance.now();
    const scanFor = window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : SCAN_MS;
    let timer = 0;
    setLoadError(null);
    // Keep the current review visible while the next claim loads after a decision.
    setScanning(false);
    loadReview(claimId, controller.signal)
      .then((review) => {
        setLoaded(review);
        setPhysicianName(typeof review.claim.physician_name === 'string' ? review.claim.physician_name : '');
        setRecipientReference(typeof review.claim.physician_contact === 'string' ? review.claim.physician_contact : typeof review.claim.physician_id === 'string' ? review.claim.physician_id : '');
        setReviewFeedback(null);
        timer = window.setTimeout(() => setScanning(false), Math.max(0, scanFor - (performance.now() - openedAt)));
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        setScanning(false);
        setLoadError(cause instanceof Error && cause.message === 'not-found'
          ? 'This claim was not found in the latest ingested batch or the development dataset.'
          : 'The claim could not be loaded.');
      });
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [claimId]);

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

  const findings = useMemo(
    () => (loaded ? loaded.results.map((result) => toFinding(result, loaded.ruleTitles, loaded.ruleRecords, loaded.ruleRevisions)) : []),
    [loaded],
  );
  const selected = findings.find((finding) => finding.ruleId === selectedId)
    ?? findings.find((finding) => finding.result === 'FAIL')
    ?? findings.find((finding) => finding.result !== 'PASS' && finding.result !== 'NA')
    ?? findings[0];

  // Narrow screens stack the inspector under the sheet: once the newly selected
  // finding's inspector has rendered, bring it into view and move focus to it.
  const revealInspector = useRef(false);
  useEffect(() => {
    if (!revealInspector.current) return;
    revealInspector.current = false;
    const inspector = inspectorRef.current;
    if (!inspector || inspector.getBoundingClientRect().top < window.innerHeight * 0.6) return;
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    inspector.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
    inspector.focus({ preventScroll: true });
  }, [selectedId]);

  // Back to wherever the reviewer came from; direct links fall back to the claims list.
  const goBack = () => (location.key !== 'default' ? navigate(-1) : navigate('/app/claims'));

  if (loadError) {
    return (
      <div className="review-page">
        <button type="button" className="text-link" onClick={goBack}>Back</button>
        <p className="review-message" role="alert">{loadError}</p>
      </div>
    );
  }
  if (!loaded || !selected) {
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
  const actionable = findings.filter((finding) => finding.result !== 'PASS' && finding.result !== 'NA');
  const reviewedCount = actionable.filter((finding) => loaded.recorded.has(finding.ruleId)).length;
  const blockingFindings = loaded.results.filter((result) => result.status === 'FAIL' && result.severity === 'high').length;
  const approveBlocked = blockingFindings > 0;
  const mayReview = can('review');
  const approval = loaded.workflow.approval;
  const showingPreviousClaim = claim.claim_id !== claimId;
  const workflowState = loaded.workflow.workflow_state;
  const claimDecided = workflowState === 'READY_TO_SUBMIT' || workflowState === 'REJECTED';
  // Which decisions a passage can be cited in now: the same ones the review actions allow.
  const reasonTargets: ReasonTarget[] = !mayReview || showingPreviousClaim || reviewBusy || workflowState === 'INFORMATION_RECEIVED'
    ? []
    : claimDecided
      ? ['override']
      : workflowState === 'WAITING_FOR_INFORMATION'
        ? ['reject'] // an open request: no new request, no claim edits until its response is recorded
        : ['reject', 'information', 'override'];
  const ruleOutcome = failedCount ? 'FAILED' : unableCount ? 'UNABLE_TO_ASSESS' : 'PASSED';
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

  const selectFinding = (ruleId: string) => {
    revealInspector.current = true;
    setSelectedId(ruleId);
  };
  const backToFindings = () => {
    const row = document.querySelector<HTMLElement>('.finding-row.is-selected');
    row?.scrollIntoView({ block: 'start' });
    row?.focus({ preventScroll: true });
  };

  const decide = async () => {
    if (!window.confirm('Approve this claim for the next submission step? No external claim will be submitted.')) return;
    setReviewBusy(true);
    setReviewFeedback(null);
    try {
      const result = await decideWorkflow(claim.claim_id, 'approve', 'Reviewer approved for the next submission step.');
      setLoaded({ ...loaded, workflow: result });
      setApprovalNotice({ claimId: claim.claim_id, state: 'READY_TO_SUBMIT' });
      refreshQueue();
    } catch (cause) { setReviewFeedback(cause instanceof Error ? cause.message : 'Approval failed. No workflow change was confirmed.'); }
    finally { setReviewBusy(false); }
  };

  const submitRejection = async () => {
    const reason = rejectionReason.trim();
    if (!reason || !window.confirm('Reject this claim? This is a consequential decision.')) return;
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
        findings: findings.filter((item) => item.result !== 'PASS' && item.result !== 'NA').map((item) => item.ruleId),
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

  const submitOverride = async () => {
    let modified: BackendClaim;
    try { modified = JSON.parse(overrideJson) as BackendClaim; }
    catch { setReviewFeedback('The claim editor must contain valid JSON.'); return; }
    setReviewBusy(true);
    try {
      const result = await applyClaimOverride(claim.claim_id, modified, overrideJustification.trim());
      setLoaded({ ...loaded, claim: result.modified_claim, results: onlyActive(result.evaluation, loaded.active), workflow: result });
      setApprovalNotice({ claimId: claim.claim_id, state: 'PENDING_REVIEW' });
      setReviewModal(null); setReviewFeedback('Override saved and the rule engine reran. Claim is back in revalidation.');
    } catch (cause) { setReviewFeedback(cause instanceof Error ? cause.message : 'Override failed; no updated claim was confirmed.'); }
    finally { setReviewBusy(false); }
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

  // "Use as reason" on a passage: cite it in the decision the reviewer picked and open that form.
  // The reviewer still writes, reviews and submits the decision.
  const citing = (reference: string) => (text: string) =>
    text.includes(reference) ? text : text.trim() ? `${text.trim()}\n${reference}` : reference;
  const useEvidence = (reference: string, target: ReasonTarget) => {
    if (target === 'reject') {
      setRejectionReason(citing(reference));
      setReviewModal('reject');
    } else if (target === 'information') {
      setRequestReason(citing(reference));
      setRequestPreview(false);
      setReviewModal('information');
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

  return (
    <div className="review-page">
      {showingPreviousClaim && claimNavigationDirection && (
        <p className="review-page-transition" role="status">Heading to the {claimNavigationDirection} claim…</p>
      )}
      <div className="review-bar">
        <div className="review-bar-nav">
          <button type="button" className="text-link" onClick={goBack}>Back</button>
          {queue && queue.length > 0 && (
            <>
              <span className="review-queue-pos">
                {position >= 0 ? `${position + 1} of ${queue.length} in the queue` : `${queue.length} in the queue`}
              </span>
              <button type="button" className="button-secondary" disabled={!previousId} onClick={() => previousId && openClaim(previousId, 'previous')}>
                Previous
              </button>
              <button type="button" className="button-secondary" disabled={!nextId} onClick={() => nextId && openClaim(nextId, 'next')}>
                Next claim
              </button>
            </>
          )}
        </div>
        <div className="review-bar-actions">
          {rerunError && <span className="inspector-error" role="alert">{rerunError}</span>}
          <button type="button" className="button-secondary" onClick={rerun} disabled={rerunning || reviewBusy || loaded.workflow.workflow_state === 'WAITING_FOR_INFORMATION' || loaded.workflow.workflow_state === 'READY_TO_SUBMIT' || loaded.workflow.workflow_state === 'REJECTED'}>
            {rerunning ? 'Re-running…' : 'Re-run rules'}
          </button>
          <button type="button" className="button-secondary" onClick={exportClaim}>Export</button>
        </div>
      </div>

      <div className="review-layout">
        <article className="review-sheet">
          <div className="review-sheet-body">
            <header className="sheet-header">
              <div className="sheet-heading">
                <h1 className="sheet-provider">{context.providerNames.get(claim.provider_id || '') || claim.provider_id || 'Unknown provider'}</h1>
                <p className="sheet-service">
                  {context.serviceNames.get(firstCode) || 'Service not on file'}, <span className="mono">{firstCode || '—'}</span>
                </p>
              </div>
              {/* The claim's state, as the Sentinel shield. */}
              <div className="sheet-state">
                {scanning || rerunning ? (
                  <>
                    <StatusShield state="scanning" size={88} label="Checking the rules" />
                    <span className="result-word sheet-state-checking">Checking rules…</span>
                  </>
                ) : (
                  <>
                    <StatusShield state={SHIELD_FOR_STATUS[status]} size={88} label={`Claim status: ${status}`} />
                    <span className={`result-word ${STATUS_WORD[status]}`}>{status}</span>
                    <span className="sheet-state-detail">{failedCount} failed · {unableCount} unable</span>
                  </>
                )}
              </div>
            </header>

            <dl className="sheet-details">
              <Leader label="Claim ID"><span className="mono">{claim.claim_id}</span></Leader>
              <Leader label="Patient ID"><span className="mono">{claim.patient_id || '—'}</span></Leader>
              <Leader label="Member ID"><span className="mono">{claim.member_id || '—'}</span></Leader>
              <Leader label="Provider ID"><span className="mono">{claim.provider_id || '—'}</span></Leader>
              <Leader label="Payer plan"><span className="mono">{[claim.payer_id, claim.policy_id].filter(Boolean).join(' · ') || '—'}</span></Leader>
              <Leader label="Service date"><span className="mono">{lines[0]?.service_date || '—'}</span></Leader>
              <Leader label="Submitted"><span className="mono">{claim.submission_date || '—'}</span></Leader>
              <Leader label="Diagnosis"><span className="mono">{claim.diagnosis_code || '—'}</span></Leader>
            </dl>

            <table className="sheet-lines">
              <caption className="visually-hidden">Service lines</caption>
              <thead>
                <tr><th scope="col">Code</th><th scope="col">Description</th><th scope="col">Amount</th></tr>
              </thead>
              <tbody>
                {lines.map((line, index) => (
                  <tr key={line.line_id || index}>
                    <td className="mono">{line.service_code || '—'}</td>
                    <td>{context.serviceNames.get(line.service_code || '') || 'Service not on file'}</td>
                    <td className="mono">{money(line.net_amount, claim.currency)}</td>
                  </tr>
                ))}
              </tbody>
            </table>

            <button
              type="button"
              className="text-link"
              aria-expanded={fhirOpen}
              onClick={() => {
                setFhirStatus(fhirOpen ? '' : 'Building the FHIR payload…');
                setFhirOpen((open) => !open);
              }}
            >
              {fhirOpen ? 'Hide FHIR payload' : 'View FHIR payload'}
            </button>
            {/* Announce the state only; reading the whole payload aloud helps nobody. */}
            <span className="visually-hidden" role="status">{fhirStatus}</span>
            {fhirOpen && (
              <pre className="sheet-code">
                {fhir.state === 'loading' ? 'Building the FHIR payload…'
                  : fhir.state === 'error' ? 'The FHIR payload could not be built.'
                    : JSON.stringify(fhir.payload, null, 2)}
              </pre>
            )}

            <DocumentsPanel claim={claim} onChanged={() => setDocumentsVersion((version) => version + 1)} />

            <div className="findings-heading">
              <h2>Findings</h2>
              <span>{reviewedCount} of {actionable.length} reviewed</span>
            </div>

            {GROUPS.map(({ result }) => {
              const members = findings.filter((finding) => finding.result === result);
              if (members.length === 0) return null;
              const open = openGroups[result];
              return (
                <section key={result} className="findings-group">
                  <button
                    type="button"
                    className="findings-group-header"
                    aria-expanded={open}
                    onClick={() => setOpenGroups((current) => ({ ...current, [result]: !current[result] }))}
                  >
                    <span className={`result-word is-${result.toLowerCase()}`}>{RESULT_LABEL[result]}</span>
                    <span className="mono">{members.length}</span>
                    <span className={`findings-caret${open ? ' is-open' : ''}`} aria-hidden="true" />
                  </button>
                  {open && (
                    <ul className="findings-rows">
                      {members.map((finding) => {
                        const decisionText = finding.result === 'PASS' || finding.result === 'NA'
                          ? ''
                          : loaded.recorded.get(finding.ruleId) || 'Open';
                        return (
                          <li key={finding.ruleId}>
                            <button
                              type="button"
                              className={`finding-row${finding.ruleId === selected.ruleId ? ' is-selected' : ''}`}
                              aria-current={finding.ruleId === selected.ruleId || undefined}
                              onClick={() => selectFinding(finding.ruleId)}
                            >
                              <span className="mono finding-id">{finding.ruleId}</span>
                              <span className="finding-main">
                                <span className="finding-name">{finding.title}</span>
                                <span className="finding-summary">{finding.summary}</span>
                              </span>
                              {decisionText && (
                                <span className="finding-decision" data-state={ACTIONS.find((item) => item.recorded === decisionText)?.key ?? 'open'}>
                                  {decisionText}
                                </span>
                              )}
                            </button>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </section>
              );
            })}

            <div className="sheet-total">
              <span>Rules failed</span>
              <span className={`sheet-total-count${failedCount > 0 ? ' has-failures' : ''}`}>{failedCount}</span>
            </div>

            {loaded.workflow.responses?.length ? (() => {
              const latestResponse = loaded.workflow.responses[loaded.workflow.responses.length - 1];
              return (
                <section className="physician-response-panel" aria-labelledby="physician-response-heading">
                  <div className="physician-response-head">
                    <div><span className="workflow-status-badge">Information received</span><h2 id="physician-response-heading">Physician Response</h2></div>
                    <time dateTime={latestResponse.created_at}>{new Date(latestResponse.created_at).toLocaleString()}</time>
                  </div>
                  {latestResponse.sender && <p><strong>Sender:</strong> {latestResponse.sender}</p>}
                  <p className="physician-response-message">{latestResponse.response}</p>
                  <p className="inspector-muted">Recorded by {latestResponse.intake_actor}; sender details are reviewer supplied and have not been externally verified.</p>
                  {loaded.workflow.workflow_state === 'INFORMATION_RECEIVED' && (
                    <button type="button" className="button-primary" disabled={rerunning || reviewBusy} onClick={() => void rerun()}>
                      {rerunning ? 'Re-evaluating claim…' : 'Re-evaluate Claim'}
                    </button>
                  )}
                </section>
              );
            })() : null}

            <section className="claim-decision-panel" aria-label="Claim review decisions">
              <section className="claim-summary" aria-labelledby="claim-summary-heading">
                <div className="claim-summary-heading">
                  <h2 id="claim-summary-heading">Claim summary</h2>
                  <span className="claim-summary-id mono">{claim.claim_id}</span>
                </div>
                <div className="claim-summary-badges">
                  <span className="claim-status-badge" data-state={loaded.workflow.workflow_state.toLowerCase()}>
                    {WORKFLOW_LABEL[loaded.workflow.workflow_state]}
                  </span>
                  <span className="claim-rule-badge" data-result={ruleOutcome.toLowerCase()}>
                    Rule result: {ruleOutcome.replaceAll('_', ' ')}
                  </span>
                </div>
                <p className="claim-summary-meta">{findings.length} findings retained</p>
              </section>

              {approvalNotice && (
                <div className="claim-approval-notice" role="status">
                  <span>{latestActionIsClaimEdit && approvalNotice.claimId === claim.claim_id
                    ? 'Claim edits saved. Undo restores the previous claim details and refreshes its FHIR payload.'
                    : <><strong>{approvalNotice.claimId}</strong> is now in <strong>{WORKFLOW_LABEL[approvalNotice.state]}</strong>.</>}</span>
                  <button type="button" disabled={reviewBusy} onClick={() => void undoApproval()}>{reviewBusy ? 'Undoing…' : latestActionIsClaimEdit && approvalNotice.claimId === claim.claim_id ? 'Undo edit' : 'Undo'}</button>
                  {approvalNotice.error && <span role="alert">{approvalNotice.error}</span>}
                </div>
              )}
              {!approvalNotice && latestActionIsClaimEdit && (
                <div className="claim-approval-notice" role="status">
                  <span>Claim edits are saved. Undo restores the previous claim details and refreshes its FHIR payload.</span>
                  <button type="button" disabled={reviewBusy || showingPreviousClaim} onClick={() => void undoApproval(claim.claim_id)}>
                    {reviewBusy ? 'Undoing…' : 'Undo edit'}
                  </button>
                </div>
              )}

              <section className="claim-action-section" aria-labelledby="claim-decision-heading">
                <h2 id="claim-decision-heading">Review actions</h2>
                {approval && (approval.claim_unchanged === false || approval.rules_unchanged === false) && (
                  <p className="claim-decision-hint" role="status">
                    {approval.claim_unchanged === false
                      ? 'This claim changed after it was approved: the approval no longer covers it.'
                      : 'The rules changed after this claim was approved: re-run them before it is submitted.'}
                  </p>
                )}
                {!mayReview ? (
                  <p className="claim-decision-hint">Your role reads claims and their history. Reviewers and administrators record decisions.</p>
                ) : loaded.workflow.workflow_state === 'READY_TO_SUBMIT' || loaded.workflow.workflow_state === 'REJECTED' ? (
                  <div className="claim-decided">
                    <p>Claim is {WORKFLOW_LABEL[loaded.workflow.workflow_state].toLowerCase()}. Previous findings remain available above.</p>
                    {loaded.workflow.rejection && <p><strong>Rejection reason:</strong> {loaded.workflow.rejection.reason}{loaded.workflow.rejection.notes && <> · <strong>Notes:</strong> {loaded.workflow.rejection.notes}</>}</p>}
                    <button type="button" className="button-secondary" disabled={reviewBusy} onClick={startOverride}>Correct and reopen for review</button>
                    {(!approvalNotice || approvalNotice.claimId !== claim.claim_id) && (
                      <button type="button" className="button-secondary claim-undo-decision" disabled={reviewBusy || showingPreviousClaim} onClick={() => void undoApproval(claim.claim_id)}>
                        {reviewBusy ? 'Undoing…' : 'Undo decision'}
                      </button>
                    )}
                  </div>
                ) : loaded.workflow.workflow_state === 'INFORMATION_RECEIVED' ? (
                  <p className="claim-decision-hint">Review the physician response above and re-evaluate the claim before choosing a workflow outcome.</p>
                ) : (
                  <div className="claim-review-actions">
                    <button type="button" className="button-primary" disabled={showingPreviousClaim || approveBlocked || reviewBusy || loaded.workflow.workflow_state !== 'PENDING_REVIEW'} onClick={() => void decide()}>{reviewBusy ? 'Saving…' : 'Ready to Submit'}</button>
                    <button type="button" className="button-secondary" disabled={showingPreviousClaim || reviewBusy || loaded.workflow.workflow_state === 'WAITING_FOR_INFORMATION'} onClick={() => { setRequestPreview(false); setReviewModal('information'); }}>Request Information</button>
                    <button type="button" className="button-secondary button-danger" disabled={showingPreviousClaim || reviewBusy} onClick={() => setReviewModal('reject')}>Reject Claim</button>
                    <button type="button" className="button-secondary" disabled={showingPreviousClaim || reviewBusy || loaded.workflow.workflow_state === 'WAITING_FOR_INFORMATION'} title={loaded.workflow.workflow_state === 'WAITING_FOR_INFORMATION' ? 'Record the physician response before editing the claim' : undefined} onClick={startOverride}>Override / Edit Claim</button>
                  </div>
                )}
                {mayReview && loaded.workflow.workflow_state === 'WAITING_FOR_INFORMATION' && <button type="button" className="button-secondary" disabled={reviewBusy} onClick={() => setReviewModal('response')}>Record received physician response</button>}
                {approveBlocked && <p className="claim-decision-hint">Approval is unavailable while {blockingFindings} high severity failed rule{blockingFindings === 1 ? ' remains' : 's remain'}.</p>}
                {reviewFeedback && <p className="claim-decision-hint" role="status">{reviewFeedback}</p>}
                {loaded.workflow.latest_request && <div className="claim-latest-request"><strong>Latest information request:</strong> {String(loaded.workflow.latest_request.message)} <span>({String(loaded.workflow.latest_request.delivery_status).replaceAll('_', ' ')})</span></div>}
              </section>

              <section className="claim-activity" aria-labelledby="claim-activity-heading">
                <div className="claim-activity-heading">
                  <h2 id="claim-activity-heading">Recent activity</h2>
                  <Link to="/app/audit">View full audit trail</Link>
                </div>
                {recentActivity.length ? (
                  <ol className="claim-activity-list">
                    {recentActivity.map(({ event, formattedTime }) => {
                      const activity = activityLabel(event);
                      return (
                        <li key={event.index} data-kind={activity.kind}>
                          <span className="claim-activity-marker" aria-hidden="true" />
                          <div className="claim-activity-copy">
                            <strong>{activity.label}</strong>
                            <span>{event.actor}</span>
                          </div>
                          <time dateTime={event.timestamp}>{formattedTime}</time>
                        </li>
                      );
                    })}
                  </ol>
                ) : (
                  <p className="claim-activity-empty">No recent activity for this claim.</p>
                )}
              </section>
            </section>
          </div>
        </article>

        <FindingInspector
          ref={inspectorRef}
          key={selected.ruleId}
          claim={claim}
          finding={selected}
          onBack={backToFindings}
          documentsVersion={documentsVersion}
          reasonTargets={reasonTargets}
          onUseEvidence={useEvidence}
        />
      </div>
      {reviewModal && <div className="review-modal-backdrop" role="presentation">
        <section className="review-modal" role="dialog" aria-modal="true" aria-labelledby="review-modal-title">
          {reviewModal === 'reject' ? <>
            <h2 id="review-modal-title">Reject claim</h2>
            <p>Rejection is a consequential decision and will be recorded in the audit trail.</p>
            <label>Rejection reason<textarea required value={rejectionReason} onChange={(event) => setRejectionReason(event.target.value)} /></label>
            <label>Additional notes (optional)<textarea value={rejectionNotes} onChange={(event) => setRejectionNotes(event.target.value)} /></label>
            <div className="claim-decision-buttons"><button type="button" className="button-secondary" onClick={() => setReviewModal(null)}>Cancel</button><button type="button" className="button-primary" disabled={!rejectionReason.trim() || reviewBusy} onClick={() => void submitRejection()}>{reviewBusy ? 'Saving…' : 'Confirm rejection'}</button></div>
          </> : reviewModal === 'information' ? <>
            <h2 id="review-modal-title">Request information</h2>
            {!requestPreview ? <>
              <label>Physician name<input required value={physicianName} onChange={(event) => setPhysicianName(event.target.value)} /></label>
              <label>Physician identifier or contact reference<input required value={recipientReference} onChange={(event) => setRecipientReference(event.target.value)} /></label>
              <label>Information requested<textarea required value={requestMessage} onChange={(event) => setRequestMessage(event.target.value)} /></label>
              <label>Reason for request<textarea required value={requestReason} onChange={(event) => setRequestReason(event.target.value)} /></label>
              <p>Relevant findings: {findings.filter((item) => item.result !== 'PASS' && item.result !== 'NA').map((item) => item.ruleId).join(', ') || 'None identified'}</p>
              <div className="claim-decision-buttons"><button type="button" className="button-secondary" onClick={() => setReviewModal(null)}>Cancel</button><button type="button" className="button-primary" disabled={!physicianName.trim() || !recipientReference.trim() || !requestMessage.trim() || !requestReason.trim()} onClick={() => setRequestPreview(true)}>Preview request</button></div>
            </> : <>
              <p><strong>To:</strong> {physicianName} ({recipientReference})</p><p><strong>Request:</strong> {requestMessage}</p><p><strong>Reason:</strong> {requestReason}</p>
              <p>This request will be recorded for follow-up. No delivery service is configured, so it will not be sent to the physician.</p>
              <div className="claim-decision-buttons"><button type="button" className="button-secondary" disabled={reviewBusy} onClick={() => setRequestPreview(false)}>Edit</button><button type="button" className="button-primary" disabled={reviewBusy} onClick={() => void submitInformationRequest()}>{reviewBusy ? 'Recording…' : 'Record request'}</button></div>
            </>}
          </> : reviewModal === 'response' ? <>
            <h2 id="review-modal-title">Record physician response</h2>
            <p>Use this form after a response has actually arrived through your external channel. Saving records it for review; it does not verify the sender.</p>
            <label>Sender or physician identity (optional)<input value={responseSender} onChange={(event) => setResponseSender(event.target.value)} autoComplete="off" /></label>
            <label>Response message<textarea required value={physicianResponse} onChange={(event) => setPhysicianResponse(event.target.value)} /></label>
            <div className="claim-decision-buttons"><button type="button" className="button-secondary" disabled={reviewBusy} onClick={() => setReviewModal(null)}>Cancel</button><button type="button" className="button-primary" disabled={!physicianResponse.trim() || reviewBusy} onClick={() => void submitPhysicianResponse()}>{reviewBusy ? 'Recording…' : 'Record response'}</button></div>
          </> : <>
            <h2 id="review-modal-title">Override / edit claim</h2>
            <p>Changes are saved with before and after values, your justification, and a new rule evaluation. The deterministic findings remain in the audit history.</p>
            <button type="button" className="text-link override-mode-toggle" aria-expanded={overrideAdvanced} onClick={() => setOverrideAdvanced((current) => !current)}>{overrideAdvanced ? 'Use structured fields' : 'Advanced: edit full claim JSON'}</button>
            {overrideAdvanced ? (
              <label>Full claim JSON<textarea required className="review-claim-json" aria-invalid={overrideParseError} value={overrideJson} onChange={(event) => setOverrideJson(event.target.value)} /></label>
            ) : (
              <>
                <p>Edit common claim fields here. Use advanced JSON for coverage, service lines, authorizations, and attachment data.</p>
                <div className="override-field-grid">
                  {EDITABLE_FIELDS.map((field) => (
                    <label key={field.key}>{field.label}<input
                      type={field.type}
                      value={overrideDraft[field.key] == null ? '' : String(overrideDraft[field.key])}
                      onChange={(event) => updateOverrideField(field.key, event.target.value, field.type === 'number', 'nullable' in field && field.nullable)}
                    /></label>
                  ))}
                </div>
              </>
            )}
            {overrideParseError && <p className="inspector-error" role="alert">The claim JSON is invalid. Correct it before saving.</p>}
            <div className="override-change-list">
              <strong>Proposed before → after changes</strong>
              {changedOverrideFields.length ? <ul>{changedOverrideFields.map((key) => (
                <li key={key}><code>{key}</code>: <span>{JSON.stringify((claim as unknown as Record<string, unknown>)[key]) ?? 'missing'}</span> → <span>{JSON.stringify(overrideDraft[key]) ?? 'missing'}</span></li>
              ))}</ul> : <p>No changes yet.</p>}
            </div>
            <label>Justification<textarea required value={overrideJustification} onChange={(event) => setOverrideJustification(event.target.value)} /></label>
            <div className="claim-decision-buttons"><button type="button" className="button-secondary" onClick={() => setReviewModal(null)}>Cancel</button><button type="button" className="button-primary" disabled={!overrideJustification.trim() || overrideParseError || changedOverrideFields.length === 0 || reviewBusy} onClick={() => void submitOverride()}>{reviewBusy ? 'Saving and revalidating…' : 'Save and rerun rules'}</button></div>
          </>}
        </section>
      </div>}
    </div>
  );
}
