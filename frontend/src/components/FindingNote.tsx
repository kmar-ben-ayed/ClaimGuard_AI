import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ApiError } from '../api/client';
import type { BackendClaim, ExplanationResponse } from '../api/claims';
import { confidenceReason, explanationKey, forgetExplanation, formatValue, QualityIndicator, requestExplanation, RESULT_LABEL, type Finding } from './FindingInspector';
import ExplanationSource from './ExplanationSource';
import SupportingPassages, { type ReasonTarget } from './SupportingPassages';
import { describePath, getFixPatterns, REASON_CATEGORIES, type FixPattern, type ReasonCategory, type Verdict } from '../api/learning';
import { OUTCOMES, type Outcome } from '../api/rules';

// ── Margin note ────────────────────────────────────────────────────────────
// One rule finding, written in the margin of the invoice. Collapsed it is a
// question and its answer; open it says what to do and why (the AI
// explanation), what the rule saw and the supporting passages. Confidence,
// cited fields and quality checks sit under one Details toggle.

export type NoteKind = 'fail' | 'unable' | 'review' | 'pass' | 'na';

export function noteKind(finding: Finding): NoteKind {
  return finding.result === 'FAIL' ? 'fail'
    : finding.result === 'UNABLE' ? 'unable'
      : finding.result === 'PASS' ? 'pass'
        : finding.result === 'NA' ? 'na' : 'review';
}

const TYPE_STEP = 2;
const TYPE_EVERY_MS = 22;
// Only after this long without the AI's answer does the rule engine's own text stand in.
const SLOW_MS = 15000;

interface FindingNoteProps {
  claim: BackendClaim;
  finding: Finding;
  number: number;
  total: number;
  expanded: boolean;
  /** The reviewer's latest call on this finding, from the audit trail. */
  recorded?: string;
  /** Per open note: 'on' for this one, 'done' once reviewed. */
  onToggle: () => void;
  onStep: (direction: 1 | -1) => void;
  onHover: (on: boolean) => void;
  /** Highlight (or, on click, scroll to) a field on the invoice. */
  onCite: (path: string, mode: 'on' | 'off' | 'go') => void;
  fix: { label: string; onClick: () => void } | null;
  onAsk: (() => void) | null;
  onUseText: ((text: string) => void) | null;
  documentsVersion: number;
  reasonTargets: ReasonTarget[];
  onUseEvidence: (reference: string, target: ReasonTarget) => void;
  /** A finding with nothing to do (pass, not applicable): shown for reference, without actions. */
  reference?: boolean;
  /** Bumped when a live event says this finding's explanation was upgraded: fetch it again. */
  explanationVersion?: number;
  /** Open the edit for a field an "often fixed by" pattern names (a JSON pointer, lists as *). */
  onFixPath?: ((path: string) => void) | null;
  /** Record the reviewer's call on this finding (null when their role cannot). */
  onVerdict?: ((action: 'confirm_issue' | 'dismiss_with_reason', reason: string, verdict?: Verdict) => Promise<void>) | null;
}

const OUTCOME_LABEL: Record<Outcome, string> = {
  PASS: 'Pass', FAIL: 'Fail', UNABLE_TO_ASSESS: 'Unable to assess', NOT_APPLICABLE: 'Not applicable',
};

/** Fix patterns: the edits that usually made this rule's finding pass (paths only, counted). */
function OftenFixedBy({ ruleId, onCite, onFix }: {
  ruleId: string;
  onCite: (path: string, mode: 'on' | 'off' | 'go') => void;
  onFix?: ((path: string) => void) | null;
}) {
  const [patterns, setPatterns] = useState<FixPattern[] | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    getFixPatterns(ruleId, controller.signal).then((response) => setPatterns(response.patterns)).catch(() => setPatterns(null));
    return () => controller.abort();
  }, [ruleId]);
  const top = patterns?.[0];
  if (!top) return null;
  return (
    <div className="iv-often" role="note">
      <span className="iv-label">Often fixed by</span>
      <p>
        In {top.approved || top.fixed} of {top.fixed} edits that resolved this finding, reviewers changed{' '}
        {top.paths.map((path, index) => (
          <span key={path}>
            {index > 0 && (index === top.paths.length - 1 ? ' and ' : ', ')}
            <button
              type="button"
              className="iv-cite"
              title={onFix ? 'Edit this field' : 'Show this field on the claim'}
              onClick={() => (onFix ? onFix(path) : onCite(path.replace('/*/', '/0/'), 'go'))}
            >
              {describePath(path)}
            </button>
          </span>
        ))}.
      </p>
      <small>Counted from past edits: field names only, no values. The rule's own advice above comes first.</small>
    </div>
  );
}

/** Confirm the finding in one click, or dismiss it saying what the rule should have given and why. */
function VerdictForm({ status, recorded, onVerdict }: {
  status: string;
  recorded?: string;
  onVerdict: NonNullable<FindingNoteProps['onVerdict']>;
}) {
  const [dismissing, setDismissing] = useState(false);
  const [expected, setExpected] = useState<Outcome | ''>('');
  const [category, setCategory] = useState<ReasonCategory | ''>('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const choices = OUTCOMES.filter((outcome) => outcome !== status);

  // No comment to write: the recorded reason is said from the choices themselves.
  const record = async (work: () => Promise<void>) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await work();
      setDismissing(false);
      setExpected('');
      setCategory('');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Your call could not be recorded.');
    } finally {
      setBusy(false);
    }
  };
  const confirm = () => record(() => onVerdict('confirm_issue', 'Finding confirmed in Claim review.'));
  const dismiss = () => {
    if (!expected || !category) return;
    const why = REASON_CATEGORIES.find((item) => item.key === category)?.label ?? category;
    void record(() => onVerdict('dismiss_with_reason', `Dismissed in Claim review: should be ${OUTCOME_LABEL[expected]}. ${why}.`,
      { expected_status: expected, reason_category: category }));
  };

  return (
    <div className="iv-verdict">
      <div className="iv-verdict-h">
        <span className="iv-label">Your call</span>
        {recorded && <span className="iv-small">Last recorded: {recorded}</span>}
      </div>
      {!dismissing ? (
        <div className="iv-fix-btns">
          <button type="button" className="iv-btn" disabled={busy} onClick={() => void confirm()}>
            {busy ? 'Saving…' : 'Confirm finding'}
          </button>
          <button type="button" className="iv-btn" disabled={busy} onClick={() => setDismissing(true)}>Dismiss…</button>
        </div>
      ) : (
        <form className="iv-verdict-form" onSubmit={(event) => { event.preventDefault(); dismiss(); }}>
          <label>
            <span>The rule should have said</span>
            <select value={expected} required onChange={(event) => setExpected(event.target.value as Outcome)}>
              <option value="" disabled>Choose…</option>
              {choices.map((outcome) => <option key={outcome} value={outcome}>{OUTCOME_LABEL[outcome]}</option>)}
            </select>
          </label>
          <label>
            <span>Why</span>
            <select value={category} required onChange={(event) => setCategory(event.target.value as ReasonCategory)}>
              <option value="" disabled>Choose…</option>
              {REASON_CATEGORIES.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
            </select>
            {category && <small>{REASON_CATEGORIES.find((item) => item.key === category)?.hint}</small>}
          </label>
          <div className="iv-fix-btns">
            <button type="submit" className="iv-btn is-primary" disabled={!expected || !category || busy}>
              {busy ? 'Saving…' : 'Dismiss finding'}
            </button>
            <button type="button" className="iv-btn" disabled={busy} onClick={() => { setDismissing(false); setError(null); }}>Cancel</button>
          </div>
        </form>
      )}
      {error && <p className="iv-err" role="alert">{error}</p>}
    </div>
  );
}

function Chevron() {
  return (
    <svg className="iv-chev" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d="m9 6 6 6-6 6" />
    </svg>
  );
}

const FIELD_LABEL: Record<string, string> = {
  service_code: 'service', service_date: 'date', quantity: 'quantity', unit_price: 'unit price',
  net_amount: 'amount', authorization_id: 'authorization', start_date: 'start date', end_date: 'end date',
};

/** Cited paths, grouped by where they sit on the invoice: "Line 1: quantity, unit price". */
function groupPaths(paths: string[]): Array<{ name: string; fields: Array<{ path: string; label: string }> }> {
  const groups = new Map<string, Array<{ path: string; label: string }>>();
  for (const path of paths) {
    const parts = path.split('/').filter(Boolean);
    const name = parts[0] === 'lines' && parts.length > 2 ? `Line ${Number(parts[1]) + 1}`
      : parts.length > 1 ? parts[0].replaceAll('_', ' ').replace(/^./, (c) => c.toUpperCase())
        : 'Claim';
    const leaf = parts[parts.length - 1] ?? path;
    const label = FIELD_LABEL[leaf] ?? leaf.replaceAll('_', ' ').replace(/\bid\b/, 'ID');
    groups.set(name, [...(groups.get(name) ?? []), { path, label }]);
  }
  return [...groups].map(([name, fields]) => ({ name, fields }));
}

/** The explanation with every cited path it mentions turned into a chip that points at the invoice. */
function withCitations(text: string, paths: string[], onCite: FindingNoteProps['onCite']): ReactNode[] {
  const cited = [...paths].filter(Boolean).sort((a, b) => b.length - a.length);
  if (cited.length === 0) return [text];
  const pattern = new RegExp(`(${cited.map((path) => path.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'g');
  return text.split(pattern).map((part, index) => (cited.includes(part)
    ? (
      <button
        key={index}
        type="button"
        className="iv-cite"
        aria-label={`Show ${part} on the invoice`}
        onMouseEnter={() => onCite(part, 'on')}
        onMouseLeave={() => onCite(part, 'off')}
        onFocus={() => onCite(part, 'on')}
        onBlur={() => onCite(part, 'off')}
        onClick={() => onCite(part, 'go')}
      >
        {part}
      </button>
    )
    : part));
}

/** The rule result's measured confidence, with the reasons behind the figure (as the inspector showed it). */
function ConfidenceCard({ finding, confidence, resultChanged }: { finding: Finding; confidence: number | null; resultChanged: boolean }) {
  const caption = resultChanged
    ? 'this stored result is from before the rules changed'
    : confidence === null
      ? 'for this rule result'
      : finding.status === 'UNABLE_TO_ASSESS'
        ? 'held low: the rule reached no decision on this claim'
        : `sure this "${RESULT_LABEL[finding.result]}" result is correct`;
  const reasons = resultChanged
    ? ['The running rule gives a different result on this claim, so its track record does not describe the result shown. Re-run the rules to see the current result and its confidence.']
    : confidenceReason(finding);
  return (
    <section className="iv-conf" aria-label="Result confidence">
      <div className="iv-conf-top">
        <span className="iv-label">Result confidence</span>
        {confidence !== null && <span className="iv-meter is-wide" aria-hidden="true"><i style={{ width: `${confidence}%` }} /></span>}
      </div>
      <p className="iv-conf-figure">
        <strong>{confidence !== null ? `${confidence}%` : resultChanged ? 'Out of date' : finding.confidenceUnavailable ? 'Unavailable' : 'Not measured'}</strong>
        <span>{caption}</span>
      </p>
      {reasons.map((sentence) => <p key={sentence} className="iv-small">{sentence}</p>)}
    </section>
  );
}

export default function FindingNote(props: FindingNoteProps) {
  const { claim, finding, number, total, expanded, recorded, onToggle, onStep, onHover, onCite } = props;
  const kind = noteKind(finding);
  const [explanation, setExplanation] = useState<ExplanationResponse | null>(null);
  const [explanationError, setExplanationError] = useState<string | null>(null);
  const [shown, setShown] = useState(0);
  const [slow, setSlow] = useState(false);
  const [draft, setDraft] = useState(0);
  // Which claim, rule revision and draft the explanation shown was written for.
  const draftedFor = useRef<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const reduce = useMemo(() => window.matchMedia('(prefers-reduced-motion: reduce)').matches, []);
  const key = explanationKey(claim, finding);
  const noteRef = useRef<HTMLElement>(null);

  // A quality indicator's help is a popup: it closes on a click anywhere else, or on Escape.
  useEffect(() => {
    if (!expanded) return;
    const closeHelp = (except?: EventTarget | null) => {
      noteRef.current?.querySelectorAll<HTMLDetailsElement>('.inspector-quality-help[open]').forEach((help) => {
        if (!(except instanceof Node && help.contains(except))) help.open = false;
      });
    };
    const onPointer = (event: PointerEvent) => closeHelp(event.target);
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') closeHelp(); };
    // Opened near the bottom of the column, the popup would be cut off: bring it into view.
    const onToggle = (event: Event) => {
      const help = event.target as HTMLElement;
      if (help instanceof HTMLDetailsElement && help.open && help.matches('.inspector-quality-help')) {
        help.querySelector('p')?.scrollIntoView({ block: 'nearest' });
      }
    };
    const note = noteRef.current;
    document.addEventListener('pointerdown', onPointer);
    document.addEventListener('keydown', onKey);
    note?.addEventListener('toggle', onToggle, true);
    return () => {
      document.removeEventListener('pointerdown', onPointer);
      document.removeEventListener('keydown', onKey);
      note?.removeEventListener('toggle', onToggle, true);
    };
  }, [expanded]);

  // The explanation is drafted the first time the note opens, once per claim, rule revision
  // and Re-draft. Reopening a note keeps the explanation it already has.
  useEffect(() => {
    const wanted = `${key}#${draft}`;
    if (!expanded || draftedFor.current === wanted) return;
    let current = true;
    setExplanation(null);
    setExplanationError(null);
    setSlow(false);
    const slowTimer = window.setTimeout(() => { if (current) setSlow(true); }, SLOW_MS);
    requestExplanation(key, claim, finding.ruleId)
      .then((response) => {
        if (!current) return;
        draftedFor.current = wanted;
        setExplanation(response);
      })
      .catch((cause: unknown) => {
        if (!current) return;
        setExplanationError(cause instanceof ApiError ? cause.message : 'The explanation service is unavailable.');
      })
      .finally(() => window.clearTimeout(slowTimer));
    return () => {
      current = false;
      window.clearTimeout(slowTimer);
    };
  }, [expanded, key, claim, finding.ruleId, draft]);

  // A job just stored a model explanation that passed the guards: show it instead.
  const upgraded = props.explanationVersion ?? 0;
  useEffect(() => {
    if (upgraded === 0) return;
    forgetExplanation(key);
    draftedFor.current = null;
    setDraft(current => current + 1);
  }, [upgraded, key]);

  const text = explanation?.explanation ?? '';
  // Each new explanation is typed out a couple of characters at a time; at once when motion is reduced.
  useEffect(() => {
    if (!text) return;
    if (reduce) { setShown(text.length); return; }
    setShown(0);
    const timer = window.setInterval(() => {
      setShown((count) => {
        const next = Math.min(text.length, count + TYPE_STEP);
        if (next >= text.length) window.clearInterval(timer);
        return next;
      });
    }, TYPE_EVERY_MS);
    return () => window.clearInterval(timer);
  }, [explanation, text, reduce]);

  const writing = expanded && !explanationError && (!explanation || shown < text.length);
  const engineText = Boolean(explanationError || explanation?.fallback_used);
  const assessment = explanation?.assessment;
  const pathsOf = (evidence: Array<{ path: string }>) => evidence.map((item) => item.path).join('\n');
  const resultChanged = explanation?.finding !== undefined && (
    explanation.finding.status !== finding.status || pathsOf(explanation.finding.evidence) !== pathsOf(finding.evidence));
  const confidence = finding.confidence !== null && finding.confidenceRecord !== null && !resultChanged
    ? Math.round(finding.confidence * 100)
    : null;
  const recommendation = explanation?.recommendation || finding.correctiveAction
    || (kind === 'unable' ? 'Find the missing value, then re-run the rules.' : 'Correct the claim, or ask the clinic.');
  const reference = props.reference ?? false;
  // The quality indicators, as the inspector showed them.
  const completenessWarning = assessment?.escalation_reasons.includes('low_evidence_completeness') ?? false;
  const groundingWarning = assessment?.escalation_reasons.includes('weak_grounding') ?? false;
  const qualityWarning = Boolean(assessment && (completenessWarning || groundingWarning || assessment.explanation_contradicts_status));
  const unavailableBadge = !assessment && explanationError ? 'Unavailable' : 'Not assessed';
  const percentText = (value: number | null, unit: 'values' | 'paths') => {
    if (value === null) return !assessment && explanationError ? 'Assessment unavailable' : 'Not measured for this finding';
    return unit === 'values'
      ? `${Math.round(value * 100)}% of inspected values present`
      : `${Math.round(value * 100)}% of deciding paths cited`;
  };

  const redraft = () => {
    forgetExplanation(key);
    setDraft((count) => count + 1);
  };
  const copy = () => {
    if (!text || !navigator.clipboard) return;
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    }, () => undefined);
  };

  const verdictWord = RESULT_LABEL[finding.result];
  return (
    <section
      ref={noteRef}
      className={`iv-note is-${kind}${recorded ? ' is-done' : ''}`}
      data-note={finding.ruleId}
      data-expanded={expanded}
      onMouseEnter={() => onHover(true)}
      onMouseLeave={() => onHover(false)}
    >
      <button
        type="button"
        className="iv-note-head"
        aria-expanded={expanded}
        aria-label={`${reference ? 'Finding' : `Note ${number}`}, ${finding.ruleId}: ${finding.title}. ${verdictWord}.${recorded ? ` ${recorded}.` : ''}`}
        onClick={onToggle}
      >
        <span className={`iv-nb is-${kind}`} aria-hidden="true">{reference ? (kind === 'pass' ? '✓' : '–') : recorded ? '✓' : number}</span>
        <span className="iv-note-main">
          <span className="iv-note-meta">{finding.ruleId}{finding.source ? ` · ${finding.source}` : ''}</span>
          <span className="iv-note-q">{finding.title}</span>
          <span className="iv-note-a"><b className={`is-${kind}`}>{verdictWord}.</b> {finding.summary}</span>
          {recorded && <span className="iv-note-done">{recorded}</span>}
        </span>
        <Chevron />
      </button>

      {expanded && (
        <div className="iv-note-body">
          {!reference && <div className="iv-step">
            <span>Note <b>{number}</b> of {total}</span>
            <span className="iv-spacer" />
            <button type="button" className="iv-ib" aria-label="Previous note" disabled={number <= 1} onClick={() => onStep(-1)}>‹</button>
            <button type="button" className="iv-ib" aria-label="Next note" disabled={number >= total} onClick={() => onStep(1)}>›</button>
          </div>}

          {!reference && <div className="iv-fix">
            <span className="iv-label">What to do</span>
            <p>{recommendation}</p>
            {(props.fix || props.onAsk) && (
              <div className="iv-fix-btns">
                {props.fix && <button type="button" className="iv-btn is-primary" onClick={props.fix.onClick}>{props.fix.label}</button>}
                {props.onAsk && <button type="button" className="iv-btn" onClick={props.onAsk}>Ask the clinic</button>}
              </div>
            )}
          </div>}
          {!reference && <OftenFixedBy ruleId={finding.ruleId} onCite={onCite} onFix={props.onFixPath} />}

          <div className={`iv-ai${writing ? ' is-on' : ''}`}>
            <div className="iv-ai-h">
              <b>Why</b>
              <span className={`iv-ai-pill${writing ? ' is-live' : ''}${engineText ? ' is-engine' : ''}`} role="status">
                <i aria-hidden="true" />
                {engineText ? 'Engine text' : !explanation ? (slow ? 'AI still drafting…' : 'AI drafting…') : writing ? 'Writing…' : 'AI draft'}
              </span>
            </div>
            <p className="iv-ai-text">
              {explanationError
                ? <>No explanation: {explanationError.replace(/\.?$/, '.')} The engine reported: {finding.summary || 'no message'}.</>
                : explanation
                  ? <>{withCitations(text.slice(0, shown), explanation.cited_evidence_paths, onCite)}{writing && <span className="iv-caret" aria-hidden="true" />}</>
                  : slow ? (
                    // Only once the AI is really slow does the engine's own sentence stand in.
                    <span className="iv-ai-waiting">
                      {finding.summary || 'The rule engine gave no message.'}
                      <small>The AI is taking longer than usual. Meanwhile, this is the rule engine&apos;s own text; the AI&apos;s replaces it when it arrives.</small>
                    </span>
                  ) : (
                    <span className="iv-ai-skeleton" aria-label="The AI is drafting the explanation"><i /><i /></span>
                  )}
            </p>
            {explanation && !writing && (
              <>
                <div className="iv-ai-foot">
                  <ExplanationSource origin={explanation.fallback_used ? 'fallback' : 'llm'} />
                  <p>
                    {explanation.fallback_used
                      ? 'The language model was unavailable, so this is the rule engine\'s own text.'
                      : 'Drafted by AI to explain the finding. The rule result itself is deterministic.'}
                  </p>
                  <div className="iv-ai-actions">
                    {props.onUseText && (
                      <button type="button" className="iv-ai-btn" onClick={() => props.onUseText?.(text)}>
                        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M7 7h4v4H7zM7 11c0 3-1 5-3 6M15 7h4v4h-4zM15 11c0 3-1 5-3 6" /></svg>
                        Use as reason
                      </button>
                    )}
                    <button type="button" className="iv-ai-btn" onClick={redraft}>
                      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 5.7M20 5v6h-6" /></svg>
                      Re-draft
                    </button>
                    <button type="button" className="iv-ai-btn" onClick={copy}>
                      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2" /><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2" /></svg>
                      {copied ? 'Copied' : 'Copy'}
                    </button>
                  </div>
                </div>
              </>
            )}
          </div>
          {resultChanged && (
            <p className="iv-small">
              The rules changed since this claim was checked: this explanation is about today&apos;s result
              ({explanation!.finding!.status}). Re-run the rules to update the claim.
            </p>
          )}

          {!reference && props.onVerdict && (
            <VerdictForm status={finding.status} recorded={recorded} onVerdict={props.onVerdict} />
          )}

          <section className="iv-saw" aria-label="What the rule saw">
            <span className="iv-label">What the rule saw</span>
            <pre className="iv-evidence">
              {finding.evidence.length === 0
                ? 'No fields were read for this result.'
                : finding.evidence.map((item) => `${item.path}: ${formatValue(item.value)}`).join('\n')}
              {`\nresult: ${finding.status}`}
            </pre>
          </section>

          {!reference && <SupportingPassages
            claim={claim}
            ruleId={finding.ruleId}
            documentsVersion={props.documentsVersion}
            reasonTargets={props.reasonTargets}
            onUseAsReason={props.onUseEvidence}
          />}

          {qualityWarning && (
            <p className="iv-small iv-note-warn" role="status">A quality check flagged this explanation. See Confidence and quality checks.</p>
          )}

          <details className="iv-details" open={detailsOpen} onToggle={(event) => setDetailsOpen(event.currentTarget.open)}>
            <summary>
              <span>Confidence and quality checks</span>
              <span className="iv-conf-mini">
                {confidence !== null ? `${confidence}% confidence` : resultChanged ? 'out of date' : 'not measured'}
              </span>
            </summary>
            <div className="iv-details-body">
              <ConfidenceCard finding={finding} confidence={confidence} resultChanged={resultChanged} />
              {explanation && !writing && explanation.cited_evidence_paths.length > 0 && (
                // The fields the explanation is based on, grouped the way they sit on the invoice.
                <div className="iv-ai-read">
                  <span className="iv-ai-read-h">Based on</span>
                  <dl>
                    {groupPaths(explanation.cited_evidence_paths).map((group) => (
                      <div key={group.name}>
                        <dt>{group.name}</dt>
                        <dd>
                          {group.fields.map((field) => (
                            <button
                              key={field.path}
                              type="button"
                              className="iv-ai-field"
                              title={field.path}
                              aria-label={`Show ${field.path} on the invoice`}
                              onMouseEnter={() => onCite(field.path, 'on')}
                              onMouseLeave={() => onCite(field.path, 'off')}
                              onFocus={() => onCite(field.path, 'on')}
                              onBlur={() => onCite(field.path, 'off')}
                              onClick={() => onCite(field.path, 'go')}
                            >
                              {field.label}
                            </button>
                          ))}
                        </dd>
                      </div>
                    ))}
                  </dl>
                </div>
              )}
              <section aria-label="Evidence and explanation quality">
                <span className="iv-label">Evidence and explanation quality</span>
                <dl className="inspector-quality-grid">
                  <QualityIndicator
                    label="Evidence completeness"
                    help="For findings with insufficient evidence, this is the share of inspected evidence values that are present. It does not measure claim validity."
                    value={percentText(assessment?.evidence_completeness ?? null, 'values')}
                    badge={!assessment ? unavailableBadge : assessment.evidence_completeness === null ? 'Not assessed' : completenessWarning ? 'Review missing values' : 'No threshold warning'}
                    tone={!assessment ? 'muted' : completenessWarning ? 'warning' : 'info'}
                    score={assessment?.evidence_completeness ?? null}
                  />
                  <QualityIndicator
                    label="Explanation grounding"
                    help="The share of the values that decided the rule result which the explanation cites (all evidence paths when the engine read none). A strong match does not prove the claim is valid."
                    value={percentText(assessment?.explanation_grounding ?? null, 'paths')}
                    badge={!assessment ? unavailableBadge : assessment.explanation_grounding === null ? 'Not assessed' : assessment.explanation_source === 'fallback' ? 'Fallback text' : groundingWarning ? 'Check citations' : 'No threshold warning'}
                    tone={!assessment ? 'muted' : groundingWarning ? 'warning' : 'info'}
                    score={assessment?.explanation_grounding ?? null}
                  />
                  <QualityIndicator
                    label="Explanation consistency"
                    help="A text check looks for wording that appears to conflict with the deterministic rule result. It can miss subtle contradictions and does not change the result."
                    value={!assessment ? (explanationError ? 'Assessment unavailable' : 'Waiting for assessment') : assessment.explanation_contradicts_status ? 'Potential mismatch with rule result' : 'No mismatch detected'}
                    badge={!assessment ? unavailableBadge : assessment.explanation_contradicts_status ? 'Review wording' : 'No mismatch detected'}
                    tone={!assessment ? 'muted' : assessment.explanation_contradicts_status ? 'warning' : 'info'}
                  />
                </dl>
              </section>
              <p className="iv-small iv-faint">
                Confidence and these checks describe the rule result and its evidence only. They do not decide whether the claim is valid or payable.
              </p>
            </div>
          </details>
        </div>
      )}
    </section>
  );
}
