import { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import ClaimCard, { ClaimCardGrid } from '../components/ClaimCard';
import ShieldLoader from '../components/ShieldLoader';
import PageHeader from '../components/PageHeader';
import ErrorState from '../components/ErrorState';
import { friendlyError, isAbort } from '../api/errors';
import { ApiError } from '../api/client';
import { getDataset, getIngestedClaimsPage, type DatasetResponse } from '../api/claims';
import { loadCardContext, toClaimCardData, type CardContext, type ClaimCardData, type ClaimStatus } from '../api/claimCards';
import { getWorkflowOverview, undoWorkflowAction, type WorkflowState } from '../api/workflow';
import { invalidateReviewQueue } from '../api/reviewQueue';
import '../styles/claims-page.css';

interface ClaimsProps {
  onNavigate: (page: string, claimId?: string) => void;
}

type Filter = 'all' | Exclude<ClaimStatus, 'Needs review'>;

const FILTERS: Filter[] = ['all', 'Passed', 'Failed', 'Unable to assess'];
const WORKFLOW_FILTERS: Array<{ state: WorkflowState; label: string }> = [
  { state: 'PENDING_REVIEW', label: 'Needs review' },
  { state: 'READY_TO_SUBMIT', label: 'Ready to submit' },
  { state: 'REJECTED', label: 'Rejected' },
  { state: 'WAITING_FOR_INFORMATION', label: 'Waiting for information' },
  { state: 'INFORMATION_RECEIVED', label: 'Information received' },
];
const WORKFLOW_LABELS: Record<WorkflowState, string> = Object.fromEntries(WORKFLOW_FILTERS.map(({ state, label }) => [state, label])) as Record<WorkflowState, string>;

interface LoadedClaims {
  cards: ClaimCardData[];
  workflowStates: Record<string, WorkflowState>;
  workflowCounts: Record<WorkflowState, number>;
  /** Where the claims come from: the ingested batch, or the sample dataset. */
  source: string;
  /** Pages still to fetch (P1.2): the first page shows at once, the rest arrive behind it. */
  nextCursor: string | null;
  total: number;
  context: CardContext;
}

const FIRST_PAGE = 100;
const NEXT_PAGES = 500;

async function loadClaims(signal: AbortSignal): Promise<LoadedClaims> {
  const [dataset, context, workflow] = await Promise.all([
    getIngestedClaimsPage(FIRST_PAGE, null, signal).catch((cause: unknown) => {
      // Nothing ingested yet: show the development dataset instead.
      if (cause instanceof ApiError && cause.status === 404) return getDataset('development', 500, signal);
      throw cause;
    }),
    loadCardContext(signal),
    getWorkflowOverview(signal),
  ]);
  const { batch_id: batch, next_cursor: nextCursor, total_count: total } = dataset as DatasetResponse & {
    batch_id?: string; next_cursor?: string | null; total_count?: number;
  };
  return {
    nextCursor: nextCursor ?? null,
    total: total ?? dataset.claims.length,
    context,
    cards: dataset.claims.map((claim) => toClaimCardData(claim, dataset.evaluations[claim.claim_id] ?? [], context)),
    workflowStates: Object.fromEntries(workflow.claims.map((claim) => [claim.claim_id, claim.workflow_state])),
    workflowCounts: workflow.counts,
    source: batch ? `batch ${batch.slice(0, 8)}` : `the ${dataset.name || dataset.dataset} dataset`,
  };
}

function matches(card: ClaimCardData, needle: string): boolean {
  if (!needle) return true;
  return [card.claimId, card.patientId, card.diagnosis, card.providerName, card.providerId, card.serviceCode]
    .some((value) => value.toLowerCase().includes(needle));
}

export default function Claims({ onNavigate }: ClaimsProps) {
  const location = useLocation();
  const navigate = useNavigate();
  const [approvalNotice, setApprovalNotice] = useState<{ claimId: string; state: WorkflowState; error?: string } | null>(() => (location.state as { workflowNotice?: { claimId: string; state: WorkflowState } } | null)?.workflowNotice ?? null);
  const [undoing, setUndoing] = useState(false);
  const [loaded, setLoaded] = useState<LoadedClaims | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [filter, setFilter] = useState<Filter>('all');
  // Opens on the claims a reviewer still has to decide; the chip again shows every claim.
  const [workflowFilter, setWorkflowFilter] = useState<WorkflowState | null>('PENDING_REVIEW');
  const [search, setSearch] = useState('');
  const [provider, setProvider] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    const loadRest = async (first: LoadedClaims) => {
      let cursor = first.nextCursor;
      while (cursor && !controller.signal.aborted) {
        const page = await getIngestedClaimsPage(NEXT_PAGES, cursor, controller.signal);
        cursor = page.next_cursor ?? null;
        const more = page.claims.map((claim) => toClaimCardData(claim, page.evaluations[claim.claim_id] ?? [], first.context));
        const next = cursor;
        setLoaded((current) => current ? { ...current, cards: [...current.cards, ...more], nextCursor: next } : current);
      }
    };
    loadClaims(controller.signal)
      .then((first) => { setLoaded(first); return loadRest(first); })
      .catch((cause: unknown) => {
        if (isAbort(cause)) return;
        setError(friendlyError(cause, 'The claims service is unavailable.'));
      });
    return () => controller.abort();
  }, [attempt]);

  const cards = useMemo(() => loaded?.cards ?? [], [loaded]);
  const providers = useMemo(
    () => Array.from(new Set(cards.map((card) => card.providerName))).sort((a, b) => a.localeCompare(b)),
    [cards],
  );
  const counts = useMemo(() => {
    const result: Record<Filter, number> = { all: cards.length, Passed: 0, Failed: 0, 'Unable to assess': 0 };
    for (const card of cards) {
      if (card.status !== 'Needs review') result[card.status] += 1;
    }
    return result;
  }, [cards]);

  const workflowCounts = loaded?.workflowCounts;

  const needle = search.trim().toLowerCase();
  const visible = cards.filter((card) =>
    (filter === 'all' || card.status === filter)
    && (!workflowFilter || (loaded?.workflowStates[card.claimId] ?? 'PENDING_REVIEW') === workflowFilter)
    && (!provider || card.providerName === provider)
    && matches(card, needle));

  const undoApproval = async () => {
    if (!approvalNotice) return;
    setUndoing(true);
    try {
      const result = await undoWorkflowAction(approvalNotice.claimId);
      invalidateReviewQueue();
      setApprovalNotice(null);
      navigate(location.pathname, { replace: true, state: null });
      setLoaded((current) => current ? {
        ...current,
        workflowStates: { ...current.workflowStates, [approvalNotice.claimId]: result.workflow_state },
        workflowCounts: {
          ...current.workflowCounts,
          [approvalNotice.state]: Math.max(0, current.workflowCounts[approvalNotice.state] - 1),
          [result.workflow_state]: current.workflowCounts[result.workflow_state] + 1,
        },
      } : current);
    } catch (cause) {
      setApprovalNotice({ ...approvalNotice, error: cause instanceof Error ? cause.message : 'Undo failed.' });
    } finally { setUndoing(false); }
  };

  return (
    <div className="claims-page">
      <PageHeader
        eyebrow="Review queue"
        title="Claims"
        description={loaded
          ? loaded.nextCursor
            ? `${visible.length} of ${cards.length} claims loaded so far (${loaded.total} in all) from ${loaded.source}…`
            : `${visible.length} of ${cards.length} claims from ${loaded.source}`
          : error ? 'Claims could not be loaded' : 'Loading claims…'}
        actions={(
          <button type="button" className="claims-page-primary" onClick={() => onNavigate('ingest')}>
            Ingest claims
          </button>
        )}
      />

      {approvalNotice && (
        <div className="claim-approval-notice" role="status">
          <span><strong>{approvalNotice.claimId}</strong> is now in <strong>{WORKFLOW_LABELS[approvalNotice.state]}</strong>.</span>
          <button type="button" disabled={undoing} onClick={() => void undoApproval()}>{undoing ? 'Undoing…' : 'Undo'}</button>
          {approvalNotice.error && <span role="alert">{approvalNotice.error}</span>}
        </div>
      )}

      {/* Filters and search stay in reach while the cards scroll under them. */}
      <div className="claims-page-controls">
        <div className="claims-page-filters claims-page-workflow-filters" role="group" aria-label="Filter by workflow category">
          {WORKFLOW_FILTERS.map(({ state, label }) => (
            <button key={state} type="button" aria-pressed={workflowFilter === state} onClick={() => setWorkflowFilter(workflowFilter === state ? null : state)}>
              {label}<span className="claims-page-count">{workflowCounts?.[state] ?? 0}</span>
            </button>
          ))}
        </div>
        <div className="claims-page-filters" role="group" aria-label="Filter by rule result">
          {FILTERS.map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={filter === key}
              onClick={() => setFilter(key)}
            >
              {key === 'all' ? 'All' : key}
              <span className="claims-page-count">{counts[key]}</span>
            </button>
          ))}
        </div>

        <div className="claims-page-toolbar">
          <label className="claims-page-search">
            <span className="visually-hidden">Search claims</span>
            <input
              type="search"
              placeholder="Search claim ID, patient, diagnosis or provider"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
          </label>
          <label className="claims-page-provider">
            <span className="visually-hidden">Provider</span>
            <select value={provider} onChange={(event) => setProvider(event.target.value)}>
              <option value="">All providers</option>
              {providers.map((name) => <option key={name} value={name}>{name}</option>)}
            </select>
          </label>
        </div>
      </div>

      {error ? (
        <ErrorState title="Claims unavailable" message={error} onRetry={() => setAttempt((n) => n + 1)} />
      ) : !loaded ? (
        <ShieldLoader label="Loading claims…" />
      ) : visible.length === 0 ? (
        <p className="claims-page-message">No claims match these filters.</p>
      ) : (
        <ClaimCardGrid>
          {visible.map((card) => (
            <ClaimCard
              key={card.claimId}
              claim={card}
              to={`/app/claims/${encodeURIComponent(card.claimId)}`}
              workflowState={loaded.workflowStates[card.claimId]}
            />
          ))}
        </ClaimCardGrid>
      )}
    </div>
  );
}
