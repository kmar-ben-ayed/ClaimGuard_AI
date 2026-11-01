import { useEffect, useMemo, useState } from 'react';
import { getConfig, type ConfigPolicy, type ConfigRule } from '../api/config';
import ShieldLoader from '../components/ShieldLoader';
import PageHeader from '../components/PageHeader';
import ErrorState from '../components/ErrorState';
import { friendlyError } from '../api/errors';

interface RulesProps {
  onNavigate?: (page: string) => void;
}

type RuleSeverity = 'HIGH' | 'MEDIUM' | 'LOW';

interface Rule {
  id: string;
  name: string;
  severity: RuleSeverity;
  version: string;
  reviewerAction: string;
  source: string;
}

interface Policy {
  id: string;
  version: string;
  config: ConfigPolicy;
  color: string;
}

// Every field of a policy the matrix shows and compares, in order. A value is either a list of
// items or a map of item -> value; each is compared across all policies, nothing is assumed.
type FieldValue = { kind: 'list'; items: string[] } | { kind: 'map'; entries: Record<string, string> };

const POLICY_FIELDS: Array<{ key: string; label: string; read: (policy: ConfigPolicy) => FieldValue }> = [
  { key: 'payer', label: 'Payer', read: p => ({ kind: 'list', items: [p.payer_id] }) },
  { key: 'currency', label: 'Currency', read: p => ({ kind: 'list', items: [p.currency] }) },
  { key: 'window', label: 'Submission window', read: p => ({ kind: 'list', items: [`${p.submission_window_days} days`] }) },
  { key: 'network', label: 'Network', read: p => ({ kind: 'list', items: [...(p.allowed_providers ?? [])].sort() }) },
  { key: 'auth', label: 'Authorization required', read: p => ({ kind: 'list', items: [...(p.auth_required_services ?? [])].sort() }) },
  { key: 'docs', label: 'Documentation required', read: p => ({ kind: 'map', entries: { ...(p.required_documents ?? {}) } }) },
  { key: 'price', label: 'Maximum unit price', read: p => ({ kind: 'map', entries: Object.fromEntries(Object.entries(p.max_unit_price ?? {}).map(([k, v]) => [k, `${v} ${p.currency}`])) }) },
  { key: 'quantity', label: 'Maximum quantity per line', read: p => ({ kind: 'map', entries: Object.fromEntries(Object.entries(p.max_quantity_per_line ?? {}).map(([k, v]) => [k, String(v)])) }) },
];

const same = (a: FieldValue, b: FieldValue) => JSON.stringify(a.kind === 'map' ? Object.entries(a.entries).sort() : a.items)
  === JSON.stringify(b.kind === 'map' ? Object.entries(b.entries).sort() : b.items);

/** Which fields differ between the policies, and for map fields which entries do. */
function differences(policies: Policy[]) {
  const fields = new Set<string>();
  const entries = new Map<string, Set<string>>();
  for (const field of POLICY_FIELDS) {
    const values = policies.map(policy => field.read(policy.config));
    if (values.every(value => same(value, values[0]))) continue;
    fields.add(field.key);
    if (values[0].kind === 'map') {
      const keys = new Set(values.flatMap(value => (value.kind === 'map' ? Object.keys(value.entries) : [])));
      const differing = new Set([...keys].filter(key => new Set(values.map(value => (value.kind === 'map' ? value.entries[key] ?? '—' : ''))).size > 1));
      entries.set(field.key, differing);
    }
  }
  return { fields, entries };
}

const COLORS = ['var(--accent-ink)', 'var(--status-review-ink)', 'var(--status-pass-ink)'];
const SEVERITIES = ['All severities', 'HIGH', 'MEDIUM', 'LOW'];

const SEV_STYLE: Record<RuleSeverity, { bg: string; text: string; border: string }> = {
  HIGH: { bg: 'var(--status-fail-bg)', text: 'var(--status-fail-ink)', border: 'var(--status-fail-border)' },
  MEDIUM: { bg: 'var(--status-uta-bg)', text: 'var(--status-uta-ink)', border: 'var(--status-uta-border)' },
  LOW: { bg: 'var(--status-pass-bg)', text: 'var(--status-pass-ink)', border: 'var(--status-pass-border)' },
};

function toRule(rule: ConfigRule): Rule {
  return {
    id: rule.rule_id,
    name: rule.title,
    severity: rule.severity.toUpperCase() as RuleSeverity,
    version: `v${rule.version}`,
    reviewerAction: rule.corrective_action,
    source: rule.source || 'Configured rule catalog',
  };
}

function toPolicy(policy: ConfigPolicy, index: number): Policy {
  return { id: policy.policy_id, version: `v${policy.version}`, config: policy, color: COLORS[index % COLORS.length] };
}

// The rule catalogue does not tie a rule to a policy: every rule runs on every claim, and a rule
// reads the claim's own policy (window, network, prices) when it needs one.
const RULE_SCOPE = 'All policies';

function Drawer({ rule, onClose, onNavigate }: { rule: Rule; onClose: () => void; onNavigate?: (page: string) => void }) {
  useEffect(() => {
    const handler = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [onClose]);

  const severity = SEV_STYLE[rule.severity];
  return (
    <>
      <div onClick={onClose} style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.18)', zIndex: 40 }} />
      <aside style={{ position: 'fixed', top: 0, right: 0, bottom: 0, width: 440, maxWidth: '100vw', background: 'var(--card-bg)', borderLeft: '1px solid var(--border)', zIndex: 50, display: 'flex', flexDirection: 'column', boxShadow: '-12px 0 40px rgba(0,0,0,0.08)' }}>
        <div style={{ padding: '20px 24px', borderBottom: '1px solid var(--border)', display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6 }}>
              <strong style={{ color: 'var(--accent)' }}>{rule.id}</strong>
              <span style={{ borderRadius: 4, padding: '2px 8px', fontSize: '0.6875rem', fontWeight: 700, border: `1px solid ${severity.border}`, background: severity.bg, color: severity.text }}>{rule.severity}</span>
            </div>
            <h2 style={{ fontSize: '1.0625rem', color: 'var(--text-primary)' }}>{rule.name}</h2>
          </div>
          <button onClick={onClose} aria-label="Close rule details" style={{ background: 'transparent', border: 'none', cursor: 'pointer', color: 'var(--text-tertiary)', fontSize: '1.25rem' }}>×</button>
        </div>
        <div style={{ flex: 1, overflow: 'auto', padding: '20px 24px', display: 'flex', flexDirection: 'column', gap: 20 }}>
          <section><Label>Configuration</Label><div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 14, border: '1px solid var(--border)', borderRadius: 8, padding: 14 }}>
            <Value label="Version" value={rule.version} /><Value label="Policies" value={RULE_SCOPE} /><Value label="Source" value={rule.source} />
          </div></section>
          <section><Label>Reviewer action</Label><p style={{ background: 'var(--status-uta-bg)', border: '1px solid var(--status-uta-border)', borderRadius: 6, padding: '10px 12px', lineHeight: 1.6 }}>{rule.reviewerAction}</p></section>
        </div>
        <div style={{ padding: '14px 24px', borderTop: '1px solid var(--border)', display: 'flex', gap: 8 }}>
          <button onClick={() => onNavigate?.('claims')} style={{ flex: 1, padding: '8px 14px' }}>View affected claims</button>
          <button onClick={onClose} style={{ flex: 1, padding: '8px 14px' }}>Close</button>
        </div>
      </aside>
    </>
  );
}

function Label({ children }: { children: React.ReactNode }) {
  return <div style={{ fontSize: '0.6875rem', fontWeight: 700, color: 'var(--text-tertiary)', textTransform: 'uppercase', letterSpacing: '0.08em', marginBottom: 6 }}>{children}</div>;
}

function Value({ label, value }: { label: string; value: string }) {
  return <div><Label>{label}</Label><div style={{ fontSize: '0.8125rem' }}>{value}</div></div>;
}

export default function Rules({ onNavigate }: RulesProps) {
  const [rules, setRules] = useState<Rule[]>([]);
  const [policies, setPolicies] = useState<Policy[]>([]);
  const [search, setSearch] = useState('');
  const [severity, setSeverity] = useState('All severities');
  const [selectedRule, setSelectedRule] = useState<Rule | null>(null);
  const [compareMode, setCompareMode] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    Promise.all([
      getConfig<ConfigRule[]>('rules.json', controller.signal),
      getConfig<Record<string, ConfigPolicy>>('policies.json', controller.signal),
    ]).then(([configuredRules, configuredPolicies]) => {
      setRules(configuredRules.map(toRule));
      setPolicies(Object.values(configuredPolicies).map(toPolicy));
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(friendlyError(reason, 'The policy configuration could not be loaded.'));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [attempt]);

  const filtered = useMemo(() => rules.filter(rule => {
    const query = search.toLowerCase();
    return (!query || `${rule.id} ${rule.name} ${rule.reviewerAction}`.toLowerCase().includes(query))
      && (severity === 'All severities' || rule.severity === severity);
  }), [rules, search, severity]);

  const diff = useMemo(() => differences(policies), [policies]);
  const differingLabels = POLICY_FIELDS.filter(field => diff.fields.has(field.key)).map(field => field.label.toLowerCase());
  // Compare mode shows only the fields that differ; otherwise every field, differences marked.
  const shownFields = compareMode ? POLICY_FIELDS.filter(field => diff.fields.has(field.key)) : POLICY_FIELDS;

  const header = (
    <PageHeader
      eyebrow="Policy library"
      title="Policy & rules"
      description="Review the policies, validation rules, versions and evidence requirements used by ClaimGuard."
      actions={error || loading ? undefined : <div className="rules-header-meta"><div><span>Policies</span><strong>{policies.length}</strong></div><div><span>Configured rules</span><strong>{rules.length}</strong></div></div>}
    />
  );

  if (loading) return <div className="page-shell rules-page">{header}<ShieldLoader label="Loading policy configuration…" /></div>;

  if (error) {
    return (
      <div className="page-shell rules-page">
        {header}
        <ErrorState title="Policy configuration unavailable" message={error} onRetry={() => setAttempt(n => n + 1)} />
      </div>
    );
  }

  return (
    <div className="page-shell rules-page">
      {header}
      <div className="rules-panel" style={{ background: 'var(--card-bg)', border: '1px solid var(--border)', borderRadius: 10, overflow: 'hidden', marginBottom: 24 }}>
        <div className="rules-panel-heading" style={{ padding: '16px 20px', borderBottom: '1px solid var(--border)', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}><div><h2>Policy Matrix</h2><p>Policy-specific constraints applied during claim validation.</p></div><button onClick={() => setCompareMode(value => !value)} disabled={policies.length < 2} aria-pressed={compareMode}>{compareMode ? 'Show all fields' : 'Show differences only'}</button></div>
        {policies.length > 1 && (
          <div className="rules-compare-banner" role="status">
            {differingLabels.length
              ? `${differingLabels.length} of ${POLICY_FIELDS.length} fields differ between policies: ${differingLabels.join(', ')}. Differences are marked below.`
              : `The policies are identical on all ${POLICY_FIELDS.length} fields.`}
          </div>
        )}
        {policies.length === 0 ? <p style={{ padding: 20 }}>No policies configured.</p> : <div style={{ padding: 20, display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(280px, 1fr))', gap: 16 }}>
          {policies.map(item => <div className="rules-policy-card" key={item.id} style={{ border: '1px solid var(--border)', borderRadius: 8, overflow: 'hidden' }}>
            <div className="rules-policy-heading" style={{ padding: '12px 16px', borderBottom: '1px solid var(--border)' }}><div><strong style={{ color: item.color }}>{item.id}</strong><div>Policy version {item.version}</div></div><span title="The rule catalogue applies every rule to every policy">{rules.length} rules apply</span></div>
            <div style={{ padding: '12px 16px', display: 'flex', flexDirection: 'column', gap: 10 }}>
              {shownFields.length === 0 && <div className="rules-muted">No differences: every field is the same in every policy.</div>}
              {shownFields.map(field => {
                const value = field.read(item.config);
                const differs = diff.fields.has(field.key);
                return (
                  <div key={field.key} className={differs ? 'rules-diff-field' : ''}>
                    <Label>{field.label}{differs && <span className="rules-diff-tag"> · differs</span>}</Label>
                    {value.kind === 'list'
                      ? <div><strong>{value.items.join(' · ') || 'None configured'}</strong></div>
                      : Object.keys(value.entries).length
                        ? Object.entries(value.entries).sort().map(([key, entry]) => (
                          <div key={key} className={diff.entries.get(field.key)?.has(key) ? 'rules-diff-entry' : undefined}>{key} → {entry}</div>
                        ))
                        : <div>None configured</div>}
                  </div>
                );
              })}
            </div>
          </div>)}
        </div>}
      </div>
      <div className="rules-panel" style={{ background: 'var(--card-bg)', border: '1px solid var(--border)', borderRadius: 10, overflow: 'hidden' }}>
        <div className="rules-panel-heading rules-catalog-heading" style={{ padding: '16px 20px', borderBottom: '1px solid var(--border)' }}><div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}><div><h2>Validation Rules</h2><p>Configured deterministic checks. Showing {filtered.length} of {rules.length} rules.</p></div><span className="rules-active-count">{rules.length} configured</span></div><div className="rules-filters"><input placeholder="Search rules…" value={search} onChange={event => setSearch(event.target.value)} /><select value={severity} onChange={event => setSeverity(event.target.value)}>{SEVERITIES.map(item => <option key={item}>{item}</option>)}</select></div></div>
        <div style={{ overflowX: 'auto' }}><table className="data-table rules-table" style={{ width: '100%', borderCollapse: 'collapse' }}><thead><tr><th>ID</th><th>Rule</th><th>Severity</th><th>Version</th><th>Policies</th></tr></thead><tbody>{filtered.map(rule => <tr key={rule.id} onClick={() => setSelectedRule(rule)} style={{ cursor: 'pointer' }}><td>{rule.id}</td><td><strong>{rule.name}</strong></td><td><span className="rules-severity" style={{ color: SEV_STYLE[rule.severity].text }}>{rule.severity}</span></td><td>{rule.version}</td><td>{RULE_SCOPE}</td></tr>)}</tbody></table></div>
      </div>
      {selectedRule && <Drawer rule={selectedRule} onClose={() => setSelectedRule(null)} onNavigate={onNavigate} />}
    </div>
  );
}
