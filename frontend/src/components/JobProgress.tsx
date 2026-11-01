// A background job, followed live: a progress bar, accepted / rejected counters and the rejected
// records by reason. Events on the `jobs` topic drive it; while the live connection is down it
// polls GET /api/v1/jobs/{id} instead (one loader, never both at once).

import { useCallback, useEffect, useRef, useState } from 'react';
import { JOB_DONE, getJob, type Job } from '../api/jobs';
import { useRealtime } from '../hooks/useRealtime';

const POLL_MS = 2000;
const REASON_TEXT: Record<string, string> = {
  invalid_record: 'Not a claim record',
  envelope_invalid: 'Does not match the claim format',
  duplicate_claim_id: 'Claim ID appears twice',
  parse_error: 'Could not be read',
  fhir_invalid: 'FHIR bundle invalid',
  fhir_malformed: 'FHIR bundle malformed',
  claim_not_found: 'Claim not found',
  other: 'Other',
};
const JOBS_TOPIC = ['jobs'];

export default function JobProgress({ jobId, onDone }: { jobId: string; onDone: (job: Job) => void }) {
  const [job, setJob] = useState<Job | null>(null);
  const [rejectedRecords, setRejectedRecords] = useState<Array<{ index: number; reason: string }>>([]);
  const [error, setError] = useState<string | null>(null);
  const finished = useRef(false);
  const loading = useRef({ inFlight: false, again: false });
  const done = useRef(onDone);
  done.current = onDone;

  const settle = useCallback((next: Job) => {
    setJob(next);
    if (JOB_DONE(next.state) && !finished.current) {
      finished.current = true;
      done.current(next);
    }
  }, []);

  const load = useCallback(() => {
    const state = loading.current;
    if (state.inFlight) { state.again = true; return; }
    state.inFlight = true;
    getJob(jobId)
      .then(settle)
      .catch(cause => setError(cause instanceof Error ? cause.message : 'The job could not be read.'))
      .finally(() => {
        state.inFlight = false;
        if (state.again) { state.again = false; load(); }
      });
  }, [jobId, settle]);
  useEffect(load, [load]);

  const status = useRealtime(JOBS_TOPIC, event => {
    if (event.job_id !== jobId) return;
    if (event.type === 'job.state') {
      setJob(current => (current ? { ...current, ...(event.data as Partial<Job>) } : current));
      if (JOB_DONE(event.data.state as Job['state'])) load(); // the final counts and reasons, over REST
    } else if (event.type === 'job.progress') {
      const data = event.data as { index: number; outcome: string; reason?: string };
      if (data.outcome === 'rejected') {
        setRejectedRecords(current => [...current, { index: data.index, reason: data.reason ?? 'other' }].slice(-50));
      }
      setJob(current => current && {
        ...current,
        processed: Math.max(current.processed, data.index + 1),
        accepted: current.accepted + (data.outcome === 'rejected' ? 0 : 1),
        rejected: current.rejected + (data.outcome === 'rejected' ? 1 : 0),
      });
    }
  }, load);

  useEffect(() => {
    if (status === 'live' || (job && JOB_DONE(job.state))) return;
    const timer = window.setInterval(load, POLL_MS);
    return () => window.clearInterval(timer);
  }, [status, job, load]);

  if (error) return <p role="alert" style={{ color: 'var(--status-fail, #b42318)', fontSize: '0.875rem' }}>{error}</p>;
  if (!job) return <p style={{ color: '#94a3b8', fontSize: '0.875rem' }}>Starting the job…</p>;
  const share = job.total > 0 ? Math.min(100, Math.round((job.processed / job.total) * 100)) : 0;
  const reasons = Object.entries(job.rejected_reasons ?? {});

  return (
    <div style={{ width: '100%', maxWidth: 480, display: 'flex', flexDirection: 'column', gap: 14 }} aria-live="polite">
      <div>
        <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.8125rem', color: '#475569', marginBottom: 6 }}>
          <span>{job.state === 'queued' ? 'Waiting to start' : `${job.processed} of ${job.total || '…'} ${job.kind === 'explain' ? 'claims' : 'records'}`}</span>
          <span>{status === 'live' ? 'Live' : `Checking every ${POLL_MS / 1000} s`}</span>
        </div>
        <div role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={share} aria-label="Upload progress"
          style={{ height: 8, borderRadius: 999, background: 'var(--canvas-bg, #f1f5f9)', overflow: 'hidden' }}>
          <div style={{ width: `${share}%`, height: '100%', background: 'var(--accent, #0f7a82)', transition: 'width 0.25s ease' }} />
        </div>
      </div>
      <div style={{ display: 'flex', gap: 12 }}>
        {job.kind === 'explain' ? (
          <>
            <Counter label="AI-validated explanations" value={job.explained_llm} tone="pass" />
            <Counter label="Fallback only (model unavailable)" value={job.explained_fallback} tone="fail" />
          </>
        ) : (
          <>
            <Counter label="Accepted" value={job.accepted} tone="pass" />
            <Counter label="Rejected" value={job.rejected} tone="fail" />
          </>
        )}
      </div>
      {(reasons.length > 0 || rejectedRecords.length > 0) && (
        <div style={{ fontSize: '0.8125rem', color: '#475569' }}>
          <div style={{ fontWeight: 600, marginBottom: 4 }}>{job.kind === 'explain' ? 'Skipped claims' : 'Rejected records'}</div>
          <ul style={{ margin: 0, paddingLeft: 18, maxHeight: 140, overflowY: 'auto' }}>
            {(rejectedRecords.length > 0
              ? rejectedRecords.map(item => `Record ${item.index + 1}: ${REASON_TEXT[item.reason] ?? item.reason}`)
              : reasons.map(([reason, count]) => `${REASON_TEXT[reason] ?? reason}: ${count}`)
            ).map((text, index) => <li key={index}>{text}</li>)}
          </ul>
        </div>
      )}
      {job.state === 'failed' && job.failure_message && <p role="alert" style={{ margin: 0, fontSize: '0.8125rem', color: 'var(--status-fail, #b42318)' }}>{job.failure_message}</p>}
    </div>
  );
}

function Counter({ label, value, tone }: { label: string; value: number; tone: 'pass' | 'fail' }) {
  return (
    <div style={{ flex: 1, padding: '10px 12px', borderRadius: 8, border: '1px solid #e2e8f0' }}>
      <div style={{ fontSize: '1.25rem', fontWeight: 700, color: tone === 'pass' ? '#1a6a4f' : '#b42318' }}>{value}</div>
      <div style={{ fontSize: '0.75rem', color: '#94a3b8' }}>{label}</div>
    </div>
  );
}
