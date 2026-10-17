import { forwardRef, useEffect, useState } from 'react';
import { getExplanation, type BackendClaim, type ExplanationResponse } from '../api/claims';
import type { CardRuleResult } from '../api/claimCards';

// The right-hand column of the claim review: the selected rule's evidence
// and AI explanation.
export interface Finding {
  ruleId: string;
  title: string;
  result: CardRuleResult;
  status: string;
  summary: string;
  evidence: Array<{ path: string; value: unknown }>;
  source: string;
  correctiveAction: string;
}

export const RESULT_LABEL: Record<CardRuleResult, string> = {
  FAIL: 'Fail',
  REVIEW: 'Needs review',
  UNABLE: 'Unable to assess',
  PASS: 'Pass',
  NA: 'Not applicable',
};

function QualityIndicator({
  label,
  help,
  value,
  badge,
  tone,
  score,
}: {
  label: string;
  help: string;
  value: string;
  badge: string;
  tone: 'info' | 'warning' | 'muted';
  score?: number | null;
}) {
  const percent = score == null ? null : Math.max(0, Math.min(100, Math.round(score * 100)));
  return (
    <div className={`inspector-quality-item is-${tone}`}>
      <div className="inspector-quality-label">
        <dt>{label}</dt>
        <details className="inspector-quality-help">
          <summary aria-label={`About ${label}`}>i</summary>
          <p>{help}</p>
        </details>
      </div>
      <dd>
        <span className={`inspector-quality-badge is-${tone}`}>{badge}</span>
        <span className="inspector-quality-value">{value}</span>
        {percent !== null && (
          <span
            className="inspector-quality-meter"
            role="progressbar"
            aria-label={label}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent}
          >
            <span style={{ width: `${percent}%` }} />
          </span>
        )}
      </dd>
    </div>
  );
}

const explanationCache = new Map<string, ExplanationResponse>();

function formatValue(value: unknown): string {
  if (value === undefined) return 'missing';
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

interface InspectorProps {
  claim: BackendClaim;
  finding: Finding;
  onBack: () => void;
}

const FindingInspector = forwardRef<HTMLElement, InspectorProps>(function FindingInspector(
  { claim, finding, onBack },
  ref,
) {
  const [explanation, setExplanation] = useState<ExplanationResponse | null>(null);
  const [explanationError, setExplanationError] = useState(false);
  const assessment = explanation?.assessment;
  const completeness = assessment?.evidence_completeness ?? null;
  const grounding = assessment?.explanation_grounding ?? null;
  const completenessWarning = assessment?.escalation_reasons.includes('low_evidence_completeness') ?? false;
  const groundingWarning = assessment?.escalation_reasons.includes('weak_grounding') ?? false;
  const assessmentUnavailable = !assessment && explanationError;
  const unavailableBadge = assessmentUnavailable ? 'Unavailable' : 'Not assessed';
  const percentText = (value: number | null, unit: 'values' | 'paths') => {
    if (value === null) return assessmentUnavailable ? 'Assessment unavailable' : 'Not measured for this finding';
    return unit === 'values'
      ? `${Math.round(value * 100)}% of inspected values present`
      : `${Math.round(value * 100)}% of applicable paths cited`;
  };

  useEffect(() => {
    const controller = new AbortController();
    const key = `${claim.claim_id}:${finding.ruleId}:${JSON.stringify(claim)}`;
    setExplanationError(false);
    const cachedExplanation = explanationCache.get(key);
    setExplanation(cachedExplanation ?? null);
    if (cachedExplanation) return;
    getExplanation(claim, finding.ruleId, 'openai', controller.signal)
      .then((response) => {
        explanationCache.set(key, response);
        setExplanation(response);
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        setExplanationError(true);
      });
    return () => controller.abort();
  }, [claim, finding.ruleId]);

  return (
    <aside ref={ref} tabIndex={-1} className="inspector" aria-label={`Inspecting finding ${finding.ruleId}`}>
      <button type="button" className="text-link inspector-back" onClick={onBack}>Back to findings</button>
      <h2 className="inspector-title">
        <span className="mono">{finding.ruleId}</span> {finding.title}
      </h2>
      <p className="inspector-meta">
        <span className={`result-word is-${finding.result.toLowerCase()}`}>{RESULT_LABEL[finding.result]}</span>
        {finding.source && <> · <span className="mono">{finding.source}</span></>}
      </p>

      <section className="inspector-section">
        <h3>Evidence</h3>
        <pre className="inspector-evidence">
          {finding.evidence.length === 0
            ? 'No fields were read for this result.'
            : finding.evidence.map((item) => `${item.path}: ${formatValue(item.value)}`).join('\n')}
          {`\nresult: ${finding.status}`}
        </pre>
      </section>

      <section className="inspector-section">
        <h3>Explanation</h3>
        <div className="inspector-explanation">
          {explanation ? (
            <p>{explanation.explanation}</p>
          ) : explanationError ? (
            <p>The explanation service is unavailable. The engine reported: {finding.summary || 'no message'}.</p>
          ) : (
            <p className="inspector-muted" role="status">Drafting an explanation…</p>
          )}
        </div>
        {explanation && (
          <div className="inspector-grounding">
            {explanation.fallback_used && <p>The language model was unavailable; this text comes from the engine.</p>}
            {explanation.cited_evidence_paths.length > 0 && (
              <p>
                Grounded in{' '}
                {explanation.cited_evidence_paths.map((path) => <span key={path} className="inspector-ref mono">{path}</span>)}
              </p>
            )}
            <p>Drafted by AI. It explains the finding; the rule result is deterministic.</p>
          </div>
        )}
      </section>

      <section className="inspector-section inspector-quality" aria-labelledby="inspector-quality-heading">
        <h3 id="inspector-quality-heading">Evidence &amp; Explanation Quality</h3>
        <dl className="inspector-quality-grid">
          <QualityIndicator
            label="Evidence completeness"
            help="For findings with insufficient evidence, this is the share of inspected evidence values that are present. It does not measure claim validity."
            value={percentText(completeness, 'values')}
            badge={!assessment ? unavailableBadge : completeness === null ? 'Not assessed' : completenessWarning ? 'Review missing values' : 'No threshold warning'}
            tone={!assessment ? 'muted' : completenessWarning ? 'warning' : 'info'}
            score={completeness}
          />
          <QualityIndicator
            label="Explanation grounding"
            help="This compares evidence paths cited by the explanation with the paths available to support the finding. A strong match does not prove the claim is valid."
            value={percentText(grounding, 'paths')}
            badge={!assessment ? unavailableBadge : grounding === null ? 'Not assessed' : assessment.explanation_source === 'fallback' ? 'Fallback text' : groundingWarning ? 'Check citations' : 'No threshold warning'}
            tone={!assessment ? 'muted' : groundingWarning ? 'warning' : 'info'}
            score={grounding}
          />
          <QualityIndicator
            label="Explanation consistency"
            help="A text check looks for wording that appears to conflict with the deterministic rule result. It can miss subtle contradictions and does not change the result."
            value={!assessment ? (assessmentUnavailable ? 'Assessment unavailable' : 'Waiting for assessment') : assessment.explanation_contradicts_status ? 'Potential mismatch with rule result' : 'No mismatch detected'}
            badge={!assessment ? unavailableBadge : assessment.explanation_contradicts_status ? 'Review wording' : 'No mismatch detected'}
            tone={!assessment ? 'muted' : assessment.explanation_contradicts_status ? 'warning' : 'info'}
          />
        </dl>
        <p className="inspector-quality-note">These indicators describe evidence and explanation quality only. They do not establish that a claim is valid or payable.</p>
      </section>

      <section className="inspector-section">
        <h3>Corrective suggestion</h3>
        <p className="inspector-suggestion">
          {explanation
            ? explanation.recommendation
            : explanationError
              ? 'The AI corrective suggestion is unavailable for this finding.'
              : 'Generating an AI corrective suggestion…'}
        </p>
      </section>
    </aside>
  );
});

export default FindingInspector;
