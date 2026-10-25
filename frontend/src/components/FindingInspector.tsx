import { forwardRef, useEffect, useState } from 'react';
import { ApiError } from '../api/client';
import { getExplanation, type BackendClaim, type ExplanationResponse } from '../api/claims';
import { getClaimExplanations, type StoredExplanation } from '../api/jobs';
import type { CardRuleResult } from '../api/claimCards';
import type { TrackRecord } from '../api/rules';
import SupportingPassages, { type ReasonTarget } from './SupportingPassages';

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
  confidence: number | null;
  /** The rule's track record behind the confidence; null when the rule was never measured. */
  confidenceRecord: TrackRecord | null;
  /** The track record could not be read (rules service unavailable): unknown, not unmeasured. */
  confidenceUnavailable: boolean;
  /** The running revision of the rule, so an explanation is never reused across rule changes. */
  ruleRevision: number | null;
}

export const RESULT_LABEL: Record<CardRuleResult, string> = {
  FAIL: 'Fail',
  REVIEW: 'Needs review',
  UNABLE: 'Unable to assess',
  PASS: 'Pass',
  NA: 'Not applicable',
};

export function QualityIndicator({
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

// One request per finding: a request already on its way is shared, never sent twice.
// Aborting would not help, because the server has already started the model call and
// writes its audit entry either way (React runs effects twice in development).
const explanationRequests = new Map<string, Promise<ExplanationResponse>>();
// The explanations a background job stored for a claim (docs/REALTIME.md, "Jobs"), fetched once.
const storedExplanations = new Map<string, Promise<StoredExplanation[]>>();

/** Forget a claim's stored explanations, e.g. after a live event says one was upgraded. */
export function forgetStoredExplanations(claimId: string): void {
  storedExplanations.delete(claimId);
}

function storedFor(claimId: string): Promise<StoredExplanation[]> {
  let stored = storedExplanations.get(claimId);
  if (!stored) {
    stored = getClaimExplanations(claimId).catch(() => []); // a claim not stored yet has none
    storedExplanations.set(claimId, stored);
  }
  return stored;
}

export function requestExplanation(key: string, claim: BackendClaim, ruleId: string): Promise<ExplanationResponse> {
  let request = explanationRequests.get(key);
  if (!request) {
    // An AI-validated explanation a job already stored for this exact claim and rules is used as
    // is; otherwise the model is asked now (and falls back to the engine's text by itself).
    request = storedFor(claim.claim_id).then(stored => {
      const ready = stored.find(item => item.rule_id === ruleId && item.current && item.source === 'llm');
      return ready ? ready.explanation : getExplanation(claim, ruleId, 'openai');
    });
    explanationRequests.set(key, request);
    request.catch(() => explanationRequests.delete(key)); // a failed request can be tried again
  }
  return request;
}

/** The cache key of a finding's explanation: drafted again after the claim or the rule changes. */
export function explanationKey(claim: BackendClaim, finding: Pick<Finding, 'ruleId' | 'ruleRevision'>): string {
  return `${claim.claim_id}:${finding.ruleId}@${finding.ruleRevision ?? '?'}:${JSON.stringify(claim)}`;
}

/** Drop a finished explanation so the next request drafts a new one. */
export function forgetExplanation(key: string): void {
  explanationRequests.delete(key);
}

export function formatValue(value: unknown): string {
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
  /** Changes when the claim's documents change, so evidence is searched again. */
  documentsVersion?: number;
  /** Claim decisions a passage can be cited in right now (none: no "Use as reason"). */
  reasonTargets?: ReasonTarget[];
  onUseEvidence?: (reference: string, target: ReasonTarget) => void;
}

const RESULT_WORD: Record<string, string> = {
  PASS: 'pass', FAIL: 'fail', UNABLE_TO_ASSESS: 'unable to assess', NOT_APPLICABLE: 'not applicable',
};

/** Why a finding's confidence is what it is, in plain sentences. */
export function confidenceReason(finding: Finding): string[] {
  const record = finding.confidenceRecord;
  if (finding.confidenceUnavailable) {
    return ['The rules service did not answer, so the figure could not be loaded. Reload the page to try again.'];
  }
  if (!record || finding.confidence === null) {
    return [`${finding.ruleId} has not been checked against any claim whose correct outcome is known, so no figure can be given yet.`];
  }
  const word = `"${RESULT_WORD[finding.status] ?? finding.status}"`;
  const known = record.method === 'official'
    ? 'claims whose correct outcome is known'
    : 'test claims whose correct outcome its author confirmed';
  const given = record.by_status?.[finding.status];
  const sentences: string[] = [];
  if (given) {
    sentences.push(given.right === given.total
      ? `${finding.ruleId} has given ${word} on ${given.total} ${known}, and was right on all ${given.total}.`
      : `${finding.ruleId} has given ${word} on ${given.total} ${known}, and was right on ${given.right}.`);
  } else {
    sentences.push(`${finding.ruleId} has never given ${word} on ${known}; across all its ${record.total} results there it was right on ${record.right}, so that record is used.`);
  }
  if (record.contradicted > 0) {
    sentences.push(`Its author also gave ${record.contradicted} outcome${record.contradicted === 1 ? '' : 's'} it disagrees with, counted as wrong.`);
  }
  // The figure counts every known outcome, the contradicted ones included
  // (record.total already does; a status's own total does not).
  const sample = given ? given.total + record.contradicted : record.total;
  const percent = Math.round(finding.confidence * 100);
  const capped = finding.status === 'UNABLE_TO_ASSESS' && finding.confidence >= (record.unable_cap ?? 0.4);
  sentences.push(capped
    ? `So "unable to assess" is very likely the right outcome here. The figure is kept at ${percent}% on purpose: a result that reached no decision should never look as solid as a pass or a fail.`
    : `With ${sample} outcome${sample === 1 ? '' : 's'} to judge from, its true accuracy could be as low as ${percent}%, so that cautious figure is shown.`);
  return sentences;
}

function ResultConfidence({ finding, resultChanged }: { finding: Finding; resultChanged: boolean }) {
  const measured = finding.confidence !== null && finding.confidenceRecord !== null && !resultChanged;
  return (
    <section className="inspector-section" aria-labelledby="inspector-confidence-heading">
      <h3 id="inspector-confidence-heading">Result confidence</h3>
      <div className="inspector-confidence">
        <p className="inspector-confidence-figure">
          <strong>
            {measured
              ? `${Math.round(finding.confidence! * 100)}%`
              : resultChanged ? 'Out of date' : finding.confidenceUnavailable ? 'Unavailable' : 'Not measured'}
          </strong>
          <span>
            {resultChanged
              ? 'this stored result is from before the rules changed'
              : !measured
                ? 'for this rule result'
                : finding.status === 'UNABLE_TO_ASSESS'
                  ? 'held low: the rule reached no decision on this claim'
                  : `sure this "${RESULT_LABEL[finding.result]}" result is correct`}
          </span>
        </p>
        {(resultChanged
          ? ['The running rule gives a different result on this claim, so its track record does not describe the result shown. Re-run the rules to see the current result and its confidence.']
          : confidenceReason(finding)
        ).map((sentence) => <p key={sentence} className="inspector-confidence-why">{sentence}</p>)}
        <p className="inspector-confidence-note">This is about the rule result only: not the AI explanation below, and not whether the claim should be paid.</p>
      </div>
    </section>
  );
}

const FindingInspector = forwardRef<HTMLElement, InspectorProps>(function FindingInspector(
  { claim, finding, onBack, documentsVersion = 0, reasonTargets = [], onUseEvidence },
  ref,
) {
  const [explanation, setExplanation] = useState<ExplanationResponse | null>(null);
  const [explanationError, setExplanationError] = useState(false);
  const [errorReason, setErrorReason] = useState<string | null>(null);
  const assessment = explanation?.assessment;
  const completeness = assessment?.evidence_completeness ?? null;
  const grounding = assessment?.explanation_grounding ?? null;
  const completenessWarning = assessment?.escalation_reasons.includes('low_evidence_completeness') ?? false;
  const groundingWarning = assessment?.escalation_reasons.includes('weak_grounding') ?? false;
  const assessmentUnavailable = !assessment && explanationError;
  const unavailableBadge = assessmentUnavailable ? 'Unavailable' : 'Not assessed';
  // The explanation is about the result of the rules running now; the page may show an older stored one.
  const pathsOf = (evidence: Array<{ path: string }>) => evidence.map((item) => item.path).join('\n');
  const resultChanged = explanation?.finding !== undefined && (
    explanation.finding.status !== finding.status
    || pathsOf(explanation.finding.evidence) !== pathsOf(finding.evidence));
  const percentText = (value: number | null, unit: 'values' | 'paths') => {
    if (value === null) return assessmentUnavailable ? 'Assessment unavailable' : 'Not measured for this finding';
    return unit === 'values'
      ? `${Math.round(value * 100)}% of inspected values present`
      : `${Math.round(value * 100)}% of deciding paths cited`;
  };

  useEffect(() => {
    let current = true;
    // The rule's revision is part of the key: after a rule changes, the finding is explained again.
    const key = `${claim.claim_id}:${finding.ruleId}@${finding.ruleRevision ?? '?'}:${JSON.stringify(claim)}`;
    setExplanation(null);
    setExplanationError(false);
    setErrorReason(null);
    requestExplanation(key, claim, finding.ruleId)
      .then((response) => {
        if (current) setExplanation(response);
      })
      .catch((cause: unknown) => {
        if (!current) return;
        setExplanationError(true);
        // The server's own reason (for example a rule that is no longer active), not a generic outage.
        setErrorReason(cause instanceof ApiError ? cause.message : null);
      });
    return () => {
      current = false;
    };
  }, [claim, finding.ruleId, finding.ruleRevision]);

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

      <ResultConfidence finding={finding} resultChanged={resultChanged} />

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
            <p>
              {errorReason ? `No explanation: ${errorReason.replace(/\.?$/, '.')}` : 'The explanation service is unavailable.'}
              {' '}The engine reported: {finding.summary || 'no message'}.
            </p>
          ) : (
            <p className="inspector-muted" role="status">Drafting an explanation…</p>
          )}
        </div>
        {explanation && (
          <div className="inspector-grounding">
            {resultChanged && (
              <p>
                The rules changed since this claim was checked: this explanation is about today&apos;s result
                ({explanation.finding!.status}). Re-run the rules to update the claim.
              </p>
            )}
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

      {finding.result !== 'PASS' && finding.result !== 'NA' && (
        <SupportingPassages
          claim={claim}
          ruleId={finding.ruleId}
          documentsVersion={documentsVersion}
          reasonTargets={reasonTargets}
          onUseAsReason={onUseEvidence}
        />
      )}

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
            help="The share of the values that decided the rule result which the explanation cites (all evidence paths when the engine read none). A strong match does not prove the claim is valid."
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
