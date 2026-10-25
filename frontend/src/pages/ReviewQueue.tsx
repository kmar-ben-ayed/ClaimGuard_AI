import { useEffect, useMemo, useRef, useState } from 'react';
import { can } from '../api/permissions';
import { createExplainJob, getExplanationSummary, type ExplanationCounts, type Job } from '../api/jobs';
import ExplanationSource from '../components/ExplanationSource';
import JobProgress from '../components/JobProgress';
import ShieldLoader from '../components/ShieldLoader';
import { ApiError } from '../api/client';
import { getAuditEvents, type BackendAuditEvent } from '../api/audit';
import { getDataset, getIngestedClaims, type DatasetResponse } from '../api/claims';
import { displayName, loadCardContext, timeAgo, toClaimCardData } from '../api/claimCards';
import { onlyActive } from '../api/reviewQueue';
import { listRules } from '../api/rules';
import '../styles/review-queue.css';
import { getWorkflowOverview, type WorkflowState } from '../api/workflow';
import { useRealtime, type RealtimeEvent } from '../hooks/useRealtime';

// ── Review queue ───────────────────────────────────────────────────────────
// Claims that need a reviewer, with rule findings kept separate from each
// claim's persisted workflow category.

interface ReviewQueueProps {
  onNavigate: (page: string, claimId?: string) => void;
}

type Stage = WorkflowState;
type Tab = WorkflowState;
type Sort = 'priority' | 'oldest' | 'recent';
type Priority = 'High' | 'Medium' | 'Low';

interface QueueItem {
  claimId: string;
  provider: string;
  submitted: string;
  fail: number;
  unable: number;
  priority: Priority;
  topFinding: { ruleId: string; title: string } | null;
  stage: Stage;
  lastEvent: BackendAuditEvent | null;
  ruleResult: 'PASSED' | 'FAILED' | 'UNABLE_TO_ASSESS';
}

const PAGE_SIZE = 25;

const STAGE_LABEL: Record<Stage, string> = {
  PENDING_REVIEW: 'Needs review',
  WAITING_FOR_INFORMATION: 'Waiting for information',
  INFORMATION_RECEIVED: 'Information received',
  READY_TO_SUBMIT: 'Ready to submit',
  REJECTED: 'Rejected',
};
const STAGE_CLASS: Record<Stage, string> = {
  PENDING_REVIEW: 'in-progress',
  WAITING_FOR_INFORMATION: 'waiting',
  INFORMATION_RECEIVED: 'information-received',
  READY_TO_SUBMIT: 'decided',
  REJECTED: 'rejected',
};

const TABS: Array<{ key: Tab; label: string }> = [
  { key: 'PENDING_REVIEW', label: 'Needs review' },
  { key: 'READY_TO_SUBMIT', label: 'Ready to submit' },
  { key: 'REJECTED', label: 'Rejected' },
  { key: 'WAITING_FOR_INFORMATION', label: 'Waiting for information' },
  { key: 'INFORMATION_RECEIVED', label: 'Information received' },
];

const ACTION_VERB: Record<string, string> = {
  confirm_issue: 'confirmed',
  dismiss_with_reason: 'dismissed',
  request_information: 'requested information on',
  mark_corrected_for_recheck: 'marked corrected',
};

async function loadQueue(signal: AbortSignal): Promise<{ items: QueueItem[]; counts: Record<WorkflowState, number> }> {
  const [dataset, context, rules, audit, workflowOverview] = await Promise.all([
    getIngestedClaims(undefined, signal).catch((cause: unknown): Promise<DatasetResponse> => {
      if (cause instanceof ApiError && cause.status === 404) return getDataset('development', 500, signal);
      throw cause;
    }),
    loadCardContext(signal),
    listRules(signal).catch(() => []),
    getAuditEvents(500, signal).catch(() => ({ total_count: 0, events: [] })),
    getWorkflowOverview(signal),
  ]);
  const active = new Set(rules.filter((rule) => rule.status === 'active').map((rule) => rule.rule_id));
  const titles = new Map(rules.map((rule) => [rule.rule_id, rule.title]));
  const workflowById = new Map(workflowOverview.claims.map((claim) => [claim.claim_id, claim]));

  // Workflow categories come only from the persisted workflow store.
  const events = audit.events
    .filter((event) => ['human_decision', 'claim_decision', 'reviewer_approval', 'claim_rejection', 'information_request_created', 'physician_response_recorded', 'claim_override'].includes(event.event_type))
    .sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
  const lastEvent = new Map<string, BackendAuditEvent>();
  for (const event of events) {
    if (!event.claim_id) continue;
    lastEvent.set(event.claim_id, event);
  }

  const uniqueClaims = [...new Map(dataset.claims.map((claim) => [claim.claim_id, claim])).values()];
  const items = uniqueClaims.flatMap((claim) => {
    const results = onlyActive(dataset.evaluations[claim.claim_id] ?? [], active);
    const card = toClaimCardData(claim, results, context);
    const unable = results.filter((result) => result.status === 'UNABLE_TO_ASSESS').length;
    const top = card.findings[0];
    const workflowState: WorkflowState = workflowById.get(claim.claim_id)?.workflow_state ?? 'PENDING_REVIEW';
    return [{
      claimId: claim.claim_id,
      provider: card.providerName,
      submitted: claim.submission_date ?? '',
      fail: card.failedCount,
      unable,
      priority: (card.failedCount >= 3 ? 'High' : card.failedCount > 0 ? 'Medium' : 'Low') as Priority,
      topFinding: top ? { ruleId: top.ruleId, title: titles.get(top.ruleId) ?? top.text } : null,
      stage: workflowState,
      lastEvent: lastEvent.get(claim.claim_id) ?? null,
      ruleResult: workflowById.get(claim.claim_id)?.rule_result ?? 'UNABLE_TO_ASSESS',
    }];
  });
  return { items, counts: workflowOverview.counts };
}

function lastActionText(event: BackendAuditEvent | null): string {
  if (!event) return 'No action yet';
  const who = displayName(event.actor);
  if (event.event_type === 'reviewer_approval') return `${who} approved for the next submission step`;
  if (event.event_type === 'claim_rejection') return `${who} rejected the claim`;
  if (event.event_type === 'information_request_created') return `${who} recorded an information request`;
  if (event.event_type === 'physician_response_recorded') return `${who} recorded a physician response`;
  if (event.event_type === 'claim_override' || event.event_type === 'claim_revalidated') return `${who} updated the evaluation`;
  if (event.event_type === 'claim_decision') {
    const decision = String(event.payload.decision);
    return `${who} ${decision === 'approve' ? 'approved the claim' : decision === 'reject' ? 'rejected the claim' : 'reopened the claim'}`;
  }
  return `${who} ${ACTION_VERB[String(event.payload.action)] ?? 'reviewed'} ${String(event.payload.rule_id ?? '')}`.trim();
}

const ruleResultOf = (fail: number, unable: number): QueueItem['ruleResult'] =>
  fail > 0 ? 'FAILED' : unable > 0 ? 'UNABLE_TO_ASSESS' : 'PASSED';
const priorityOf = (fail: number): Priority => (fail >= 3 ? 'High' : fail > 0 ? 'Medium' : 'Low');
const LIVE_TYPES = new Set(['workflow.changed', 'claim.ingested', 'claim.evaluated']);
const QUEUE_TOPIC = ['queue'];

const formatDate = (date: string) =>
  date ? new Date(`${date}T00:00:00`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }) : '—';

export default function ReviewQueue({ onNavigate }: ReviewQueueProps) {
  const [items, setItems] = useState<QueueItem[] | null>(null);
  const [persistedCounts, setPersistedCounts] = useState<Record<WorkflowState, number> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>('PENDING_REVIEW');
  const [sort, setSort] = useState<Sort>('priority');
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(0);
  const [ruleFilter, setRuleFilter] = useState<'All' | 'PASSED' | 'FAILED' | 'UNABLE_TO_ASSESS'>('All');
  // Where each claim's stored explanations came from (a background job wrote them), and the job
  // explaining the open findings, if one was started here.
  const [explained, setExplained] = useState<ExplanationCounts>({});
  const [explainJob, setExplainJob] = useState<string | null>(null);
  const [explainError, setExplainError] = useState<string | null>(null);
  const refreshExplained = (ids: string[]) => {
    getExplanationSummary(ids.slice(0, 500)).then(setExplained).catch(() => undefined);
  };
  useEffect(() => {
    if (items) refreshExplained(items.map((item) => item.claimId));
  }, [items]);

  // Live updates (the `queue` topic): a claim's new state and counts are applied in place, so the
  // list keeps its order and nothing reloads in front of the reviewer; the details (last action,
  // top finding, a new claim) follow from a quiet reload a moment later.
  const reload = useRef<() => void>(() => undefined);
  const itemsRef = useRef(items);
  itemsRef.current = items;
  const reloadTimer = useRef(0);
  const [changed, setChanged] = useState<Set<string>>(new Set());
  const reloadSoon = (delay = 1500) => {
    window.clearTimeout(reloadTimer.current);
    reloadTimer.current = window.setTimeout(() => reload.current(), delay);
  };
  const applyLive = (event: RealtimeEvent) => {
    if (event.type === 'queue.bulk_changed') { reloadSoon(300); return; }
    if (!LIVE_TYPES.has(event.type) || !event.claim_id) return;
    const claimId = event.claim_id;
    const stage = String(event.data.state ?? '').toUpperCase() as Stage;
    const counts = typeof event.data.failed === 'number' && typeof event.data.unable === 'number'
      ? { fail: event.data.failed, unable: event.data.unable } : null;
    // Read from the list as shown, not inside an updater (React may run those later).
    const previous = itemsRef.current?.find(item => item.claimId === claimId)?.stage ?? null;
    const known = previous !== null;
    setItems(current => current && current.map(item => {
      if (item.claimId !== claimId) return item;
      const next = { ...item, stage: STAGE_LABEL[stage] ? stage : item.stage };
      if (counts) Object.assign(next, { ...counts, priority: priorityOf(counts.fail), ruleResult: ruleResultOf(counts.fail, counts.unable) });
      return next;
    }));
    setPersistedCounts(current => {
      if (!current || !previous || previous === stage || !STAGE_LABEL[stage]) return current;
      return { ...current, [previous]: Math.max(0, current[previous] - 1), [stage]: current[stage] + 1 };
    });
    setChanged(current => new Set(current).add(claimId));
    window.setTimeout(() => setChanged(current => { const next = new Set(current); next.delete(claimId); return next; }), 2400);
    reloadSoon(known ? 1500 : 300);
  };
  const live = useRealtime(QUEUE_TOPIC, applyLive, () => reload.current());
  const liveRef = useRef(live);
  liveRef.current = live;
  useEffect(() => () => window.clearTimeout(reloadTimer.current), []);

  useEffect(() => {
    let controller: AbortController | null = null;
    const refresh = () => {
      controller?.abort();
      controller = new AbortController();
      loadQueue(controller.signal)
        .then(({ items: nextItems, counts: nextCounts }) => { setItems(nextItems); setPersistedCounts(nextCounts); setError(null); })
        .catch((cause: unknown) => {
          if (cause instanceof DOMException && cause.name === 'AbortError') return;
          setError('The review queue could not be loaded.');
        });
    };
    reload.current = refresh;
    const refreshWhenVisible = () => { if (!document.hidden) refresh(); };
    refresh();
    window.addEventListener('focus', refreshWhenVisible);
    document.addEventListener('visibilitychange', refreshWhenVisible);
    // Polling only while live updates are not connected.
    const timer = window.setInterval(() => { if (liveRef.current !== 'live') refreshWhenVisible(); }, 30_000);
    return () => {
      controller?.abort();
      window.clearInterval(timer);
      window.removeEventListener('focus', refreshWhenVisible);
      document.removeEventListener('visibilitychange', refreshWhenVisible);
    };
  }, []);

  // Any change to what is shown starts again at the first page.
  useEffect(() => setPage(0), [tab, sort, query, ruleFilter]);

  const counts = useMemo(() => {
    return persistedCounts ?? Object.fromEntries(TABS.map(({ key }) => [key, 0])) as Record<WorkflowState, number>;
  }, [persistedCounts]);

  const shown = useMemo(() => {
    if (!items) return [];
    const needle = query.trim().toLowerCase();
    const inTab = items.filter((item) => item.stage === tab);
    const byRuleResult = ruleFilter === 'All' ? inTab : inTab.filter((item) => item.ruleResult === ruleFilter);
    const matching = needle
      ? byRuleResult.filter((item) => item.claimId.toLowerCase().includes(needle) || item.provider.toLowerCase().includes(needle))
      : byRuleResult;
    const lastAt = (item: QueueItem) => (item.lastEvent ? Date.parse(item.lastEvent.timestamp) : 0);
    return [...matching].sort((a, b) =>
      sort === 'oldest'
        ? a.submitted.localeCompare(b.submitted) || b.fail - a.fail
        : sort === 'recent'
          ? lastAt(b) - lastAt(a) || b.fail - a.fail
          : b.fail * 100 + b.unable - (a.fail * 100 + a.unable) || a.submitted.localeCompare(b.submitted));
  }, [items, tab, sort, query, ruleFilter]);

  if (error) {
    return (
      <div className="page-shell rq-page">
        <h1>Review queue</h1>
        <p className="rq-error" role="alert">{error}</p>
      </div>
    );
  }
  if (!items) {
    return (
      <div className="page-shell rq-page">
        <ShieldLoader label="Building the review queue…" />
      </div>
    );
  }

  const pages = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
  const current = Math.min(page, pages - 1);
  const rows = shown.slice(current * PAGE_SIZE, current * PAGE_SIZE + PAGE_SIZE);
  const open = (claimId: string) => onNavigate('claim-review', claimId);

  return (
    <div className="page-shell rq-page">
      <header className="rq-head">
        <div>
          <h1>Review queue</h1>
          <p>
            {counts.PENDING_REVIEW === 0
              ? 'No claims need a reviewer decision.'
              : `${counts.PENDING_REVIEW.toLocaleString('en')} claim${counts.PENDING_REVIEW === 1 ? '' : 's'} need review, most failed rules first.`}
          </p>
        </div>
        {counts.PENDING_REVIEW > 0 && (
          <button
            type="button"
            className="rq-primary"
            onClick={() => {
              // Always the most urgent open claim, whatever tab or sort is showing.
              const next = items
                .filter((item) => item.stage === 'PENDING_REVIEW')
                .sort((a, b) => b.fail * 100 + b.unable - (a.fail * 100 + a.unable))[0];
              if (next) open(next.claimId);
            }}
          >
            Start reviewing
          </button>
        )}
      </header>

      {can('review') && (
        <div className="rq-explain">
          {explainJob ? (
            <JobProgress jobId={explainJob} onDone={(job: Job) => {
              setExplainJob(null);
              if (job.state === 'failed') setExplainError(job.failure_message ?? 'The explanations could not be written.');
              refreshExplained(items.map((item) => item.claimId));
            }} />
          ) : (
            <button
              type="button"
              className="rq-explain-btn"
              onClick={() => {
                setExplainError(null);
                const open = items.filter((item) => item.stage === 'PENDING_REVIEW' && item.fail + item.unable > 0).map((item) => item.claimId).slice(0, 200);
                if (open.length === 0) { setExplainError('No open claim has a finding to explain.'); return; }
                createExplainJob(open).then((job) => setExplainJob(job.job_id))
                  .catch((cause: unknown) => setExplainError(cause instanceof Error ? cause.message : 'The job could not be started.'));
              }}
            >
              Explain open findings
            </button>
          )}
          {explainError && <span className="rq-explain-error" role="alert">{explainError}</span>}
        </div>
      )}

      <dl className="rq-summary">
        {TABS.map(({ key, label }) => <div key={key}><dt>{label}</dt><dd>{counts[key].toLocaleString('en')}</dd><span>Persisted workflow status</span></div>)}
      </dl>

      <div className="rq-toolbar">
        <div className="rq-tabs" role="group" aria-label="Queue view">
          {TABS.map(({ key, label }) => (
            <button
              key={key}
              type="button"
              aria-pressed={tab === key}
              className="rq-tab"
              onClick={() => setTab(key)}
            >
              {label} <span className="rq-tab-count">{counts[key].toLocaleString('en')}</span>
            </button>
          ))}
        </div>
        <div className="rq-tools">
          <label className="rq-search">Rule result
            <select value={ruleFilter} onChange={(event) => setRuleFilter(event.target.value as typeof ruleFilter)}>
              <option>All</option><option value="PASSED">Passed</option><option value="FAILED">Failed</option><option value="UNABLE_TO_ASSESS">Unable to Assess</option>
            </select>
          </label>
          <label className="rq-search">
            <span className="visually-hidden">Search by claim ID or provider</span>
            <input type="search" placeholder="Claim ID or provider" value={query} onChange={(event) => setQuery(event.target.value)} />
          </label>
          <label className="rq-sort">
            <span>Sort</span>
            <select value={sort} onChange={(event) => setSort(event.target.value as Sort)}>
              <option value="priority">Most failed rules</option>
              <option value="oldest">Oldest submission</option>
              <option value="recent">Recently worked on</option>
            </select>
          </label>
        </div>
      </div>

      <section className="rq-card" aria-label="Claims">
        {rows.length === 0 ? (
          <p className="rq-empty">
            {query
              ? 'No claims match this search.'
              : `No claims are in ${STAGE_LABEL[tab].toLowerCase()}.`}
          </p>
        ) : (
          <div className="rq-scroll">
            <table className="rq-table">
              <thead>
                <tr>
                  <th scope="col">Claim</th>
                  <th scope="col">Provider</th>
                  <th scope="col">Findings</th>
                  <th scope="col">Top finding</th>
                  <th scope="col">Stage</th>
                  <th scope="col">Submitted</th>
                  <th scope="col">Last action</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((item) => (
                  <tr key={item.claimId} className={changed.has(item.claimId) ? 'rq-row-live' : undefined} onClick={() => open(item.claimId)}>
                    <th scope="row">
                      {/* The row is clickable for the mouse; this button is the keyboard and screen-reader target. */}
                      <button type="button" className="rq-claim" onClick={(event) => { event.stopPropagation(); open(item.claimId); }}>
                        {item.claimId}
                      </button>
                      <span className={`rq-priority is-${item.priority.toLowerCase()}`}>{item.priority}</span>
                      {explained[item.claimId] && (
                        <ExplanationSource origin={explained[item.claimId].fallback > 0 ? 'fallback' : 'llm'} className="rq-source" />
                      )}
                    </th>
                    <td className="rq-provider">{item.provider}</td>
                    <td className="rq-findings">
                      {item.fail > 0 && <span className="is-fail">{item.fail} failed</span>}
                      {item.fail > 0 && item.unable > 0 && ' · '}
                      {item.unable > 0 && <span className="is-unable">{item.unable} unable</span>}
                      {item.fail === 0 && item.unable === 0 && <span>Flagged for review</span>}
                    </td>
                    <td className="rq-top">
                      {item.topFinding ? (
                        <><span className="rq-rule">{item.topFinding.ruleId}</span> {item.topFinding.title}</>
                      ) : '—'}
                    </td>
                    <td>
                      <span className={`rq-stage is-${STAGE_CLASS[item.stage]}`}>
                        {STAGE_LABEL[item.stage]}
                      </span>
                    </td>
                    <td className="rq-date">{formatDate(item.submitted)}</td>
                    <td className="rq-last">
                      {lastActionText(item.lastEvent)}
                      {item.lastEvent && <span>{timeAgo(new Date(item.lastEvent.timestamp))}</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {shown.length > 0 && (
          <footer className="rq-foot">
            <span>
              {(current * PAGE_SIZE + 1).toLocaleString('en')}–{Math.min(shown.length, (current + 1) * PAGE_SIZE).toLocaleString('en')} of {shown.length.toLocaleString('en')}
            </span>
            {pages > 1 && (
              <div className="rq-pager">
                <button type="button" disabled={current === 0} onClick={() => setPage(current - 1)}>Previous</button>
                <span aria-live="polite">Page {current + 1} of {pages}</span>
                <button type="button" disabled={current >= pages - 1} onClick={() => setPage(current + 1)}>Next</button>
              </div>
            )}
          </footer>
        )}
      </section>
    </div>
  );
}
