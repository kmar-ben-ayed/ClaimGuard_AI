import { useEffect, useMemo, useState } from 'react';
import {
  datasetToClaimRows,
  getIngestedClaims,
  type ClaimRow,
  type EvaluationStatus,
  type RuleResult,
} from '../api/claims';

interface AnalyticsProps {
  onNavigate: (page: string) => void;
}

const OUTCOMES: EvaluationStatus[] = [
  'PASS',
  'FAIL',
  'UNABLE_TO_ASSESS',
  'NOT_APPLICABLE',
  'NOT_IMPLEMENTED',
];

const OUTCOME_LABELS: Record<EvaluationStatus, string> = {
  PASS: 'Passed',
  FAIL: 'Failed',
  UNABLE_TO_ASSESS: 'Unable to assess',
  NOT_APPLICABLE: 'Not applicable',
  NOT_IMPLEMENTED: 'Not implemented',
};

const OUTCOME_COLORS: Record<EvaluationStatus, string> = {
  PASS: 'var(--status-pass)',
  FAIL: 'var(--status-fail)',
  UNABLE_TO_ASSESS: 'var(--status-uta)',
  NOT_APPLICABLE: 'var(--status-na)',
  NOT_IMPLEMENTED: 'var(--text-tertiary)',
};

export default function Analytics({ onNavigate }: AnalyticsProps) {
  const [claims, setClaims] = useState<ClaimRow[]>([]);
  const [evaluations, setEvaluations] = useState<RuleResult[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    getIngestedClaims(undefined, controller.signal)
      .then((response) => {
        setClaims(datasetToClaimRows(response));
        setEvaluations(Object.values(response.evaluations).flat());
        setLoadError(null);
      })
      .catch((cause: unknown) => {
        if (controller.signal.aborted) return;
        setLoadError(cause instanceof Error ? cause.message : 'PostgreSQL analytics could not be loaded.');
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, []);

  const metrics = useMemo(() => {
    const counts = Object.fromEntries(OUTCOMES.map((outcome) => [outcome, 0])) as Record<EvaluationStatus, number>;
    for (const result of evaluations) counts[result.status] += 1;

    const evaluatedCount = evaluations.filter((result) => result.status !== 'NOT_IMPLEMENTED').length;
    const findingsByRule = new Map<string, number>();
    for (const result of evaluations) {
      if (result.status === 'FAIL' || result.status === 'UNABLE_TO_ASSESS') {
        findingsByRule.set(result.rule_id, (findingsByRule.get(result.rule_id) || 0) + 1);
      }
    }

    return {
      counts,
      evaluatedCount,
      passRate: evaluatedCount ? (counts.PASS / evaluatedCount) * 100 : 0,
      unableRate: evaluatedCount ? (counts.UNABLE_TO_ASSESS / evaluatedCount) * 100 : 0,
      reviewClaims: claims.filter((claim) => claim.status !== 'pass').length,
      findingsByRule: [...findingsByRule.entries()]
        .map(([ruleId, count]) => ({ ruleId, count }))
        .sort((left, right) => right.count - left.count || left.ruleId.localeCompare(right.ruleId))
        .slice(0, 8),
    };
  }, [claims, evaluations]);

  const outcomeTotal = OUTCOMES.reduce((total, outcome) => total + metrics.counts[outcome], 0);

  return (
    <div className="page-shell">
      <div style={{ marginBottom: 24 }}>
        <span className="sc-eyebrow">Insights · PostgreSQL</span>
        <h1 style={{ fontSize: '1.5rem', fontWeight: 700, letterSpacing: '-0.03em', color: 'var(--text-primary)', margin: '12px 0 4px' }}>
          Analytics
        </h1>
        <p style={{ fontSize: '0.9rem', color: 'var(--text-secondary)' }}>
          Live counts from claims and findings stored in the connected database.
        </p>
      </div>

      {loadError && (
        <div role="alert" style={{ marginBottom: 18, padding: 14, borderRadius: 9, color: 'var(--status-fail-ink)', background: 'var(--status-fail-bg)' }}>
          PostgreSQL analytics could not be loaded: {loadError}
        </div>
      )}

      {!loading && !loadError && claims.length === 0 && (
        <div style={{ padding: 24, border: '1px solid var(--border)', borderRadius: 10, background: 'var(--card-bg)', color: 'var(--text-secondary)' }}>
          <strong style={{ display: 'block', marginBottom: 6, color: 'var(--text-primary)' }}>No analytics yet</strong>
          Ingest claims into PostgreSQL to populate these metrics. Bundled sample data is not shown here.
        </div>
      )}

      {(loading || claims.length > 0) && (
        <>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, minmax(0, 1fr))', gap: 14, marginBottom: 20 }}>
            {[
              { label: 'Stored claims', value: loading ? '—' : claims.length.toLocaleString(), note: 'PostgreSQL claims', color: 'var(--accent)' },
              { label: 'Validation pass rate', value: loading || !metrics.evaluatedCount ? '—' : `${metrics.passRate.toFixed(1)}%`, note: `${metrics.counts.PASS.toLocaleString()} passed rule results`, color: 'var(--status-pass-ink)' },
              { label: 'Unable to assess', value: loading || !metrics.evaluatedCount ? '—' : `${metrics.unableRate.toFixed(1)}%`, note: `${metrics.counts.UNABLE_TO_ASSESS.toLocaleString()} rule results`, color: 'var(--status-uta-ink)' },
              { label: 'Needs review', value: loading ? '—' : metrics.reviewClaims.toLocaleString(), note: 'Stored claims with non-pass findings', color: 'var(--status-review-ink)' },
            ].map((item) => (
              <div key={item.label} className="kpi-card">
                <div style={{ fontFamily: 'var(--font-sans)', fontSize: '1.625rem', fontWeight: 700, color: item.color, letterSpacing: '-0.04em', marginBottom: 4 }}>
                  {item.value}
                </div>
                <div style={{ fontSize: '0.8125rem', fontWeight: 600, color: 'var(--text-primary)', marginBottom: 4 }}>{item.label}</div>
                <div style={{ fontSize: '0.75rem', color: 'var(--text-tertiary)' }}>{item.note}</div>
              </div>
            ))}
          </div>

          <section style={{ background: 'var(--card-bg)', border: '1px solid var(--border)', borderRadius: 10, padding: '20px 24px', marginBottom: 16, boxShadow: 'var(--card-shadow)' }}>
            <h2 style={{ fontSize: '0.9375rem', fontWeight: 700, color: 'var(--text-primary)', margin: '0 0 4px' }}>Stored rule outcomes</h2>
            <p style={{ fontSize: '0.8125rem', color: 'var(--text-tertiary)', margin: '0 0 18px' }}>
              Counts are derived from the current ingested claims and their persisted evaluations.
            </p>
            {loading ? (
              <p style={{ color: 'var(--text-secondary)' }}>Loading database findings…</p>
            ) : outcomeTotal === 0 ? (
              <p style={{ color: 'var(--text-secondary)' }}>No rule evaluations are stored for the current claims.</p>
            ) : (
              <>
                <div aria-label="Rule outcome distribution" style={{ display: 'flex', width: '100%', height: 10, overflow: 'hidden', borderRadius: 6, background: 'var(--canvas-bg-secondary)', marginBottom: 16 }}>
                  {OUTCOMES.map((outcome) => (
                    <div key={outcome} style={{ width: `${(metrics.counts[outcome] / outcomeTotal) * 100}%`, background: OUTCOME_COLORS[outcome] }} />
                  ))}
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: 12 }}>
                  {OUTCOMES.map((outcome) => (
                    <div key={outcome} style={{ display: 'flex', justifyContent: 'space-between', gap: 8, fontSize: '0.8125rem' }}>
                      <span style={{ color: 'var(--text-secondary)' }}>{OUTCOME_LABELS[outcome]}</span>
                      <strong style={{ color: OUTCOME_COLORS[outcome] }}>{metrics.counts[outcome].toLocaleString()}</strong>
                    </div>
                  ))}
                </div>
              </>
            )}
          </section>

          <section style={{ background: 'var(--card-bg)', border: '1px solid var(--border)', borderRadius: 10, padding: '20px 24px', boxShadow: 'var(--card-shadow)' }}>
            <div style={{ marginBottom: 14 }}>
              <h2 style={{ fontSize: '0.9375rem', fontWeight: 700, color: 'var(--text-primary)', margin: '0 0 4px' }}>Rules with findings</h2>
              <p style={{ fontSize: '0.8125rem', color: 'var(--text-tertiary)', margin: 0 }}>FAIL and unable-to-assess results in PostgreSQL.</p>
            </div>
            {loading ? (
              <p style={{ color: 'var(--text-secondary)' }}>Loading database findings…</p>
            ) : metrics.findingsByRule.length === 0 ? (
              <p style={{ color: 'var(--text-secondary)' }}>No stored findings require attention.</p>
            ) : (
              <div>
                {metrics.findingsByRule.map(({ ruleId, count }) => (
                  <button
                    key={ruleId}
                    type="button"
                    onClick={() => onNavigate('rules')}
                    style={{ display: 'grid', gridTemplateColumns: '64px 1fr 56px', alignItems: 'center', gap: 12, width: '100%', padding: '9px 0', border: 0, background: 'transparent', textAlign: 'left', cursor: 'pointer' }}
                  >
                    <strong style={{ color: 'var(--accent)' }}>{ruleId}</strong>
                    <span style={{ height: 8, borderRadius: 4, background: 'var(--canvas-bg-secondary)', overflow: 'hidden' }}>
                      <span style={{ display: 'block', width: `${(count / metrics.findingsByRule[0].count) * 100}%`, height: '100%', background: 'var(--status-fail)' }} />
                    </span>
                    <strong style={{ textAlign: 'right', color: 'var(--text-primary)' }}>{count.toLocaleString()}</strong>
                  </button>
                ))}
              </div>
            )}
          </section>
        </>
      )}
    </div>
  );
}
