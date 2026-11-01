import { useEffect, useState, type ReactNode } from 'react';
import type { BackendClaim } from '../api/claims';
import {
  evidenceCache,
  getEvidence,
  type AdvisoryFlag,
  type EvidencePassage,
  type EvidenceResponse,
} from '../api/evidence';

// ── Supporting passages ────────────────────────────────────────────────────
// Passages from the claim's own documents that bear on the open finding, with
// deterministic consistency signals. Everything here is rendered as text
// nodes: document content is untrusted and never interpreted.

/** The claim decisions that take a written reason a passage can be cited in. */
export type ReasonTarget = 'reject' | 'information' | 'override';
const REASON_TARGET: Record<ReasonTarget, { label: string; icon: ReactNode }> = {
  information: { label: 'Request info', icon: <path d="M4 5h16v11H8l-4 4z" /> },
  reject: { label: 'Rejection', icon: <><circle cx="12" cy="12" r="9" /><path d="m9 9 6 6M15 9l-6 6" /></> },
  override: { label: 'Claim edit', icon: <path d="M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4" /> },
};
const TARGET_ORDER: ReasonTarget[] = ['information', 'reject', 'override'];

const ADVISORY_TEXT: Partial<Record<AdvisoryFlag, { text: string; tone: 'pass' | 'fail' | 'unable' }>> = {
  possible_resolution: { text: 'Possible resolution found: check it before requesting information.', tone: 'pass' },
  contradicting_evidence: { text: 'Contradicting evidence: a passage names another patient or a denial.', tone: 'fail' },
  injection_suspected: { text: 'A passage contains instruction-like text. It is shown as plain text and has no effect.', tone: 'unable' },
  ocr_low_confidence: { text: 'Some scanned pages could not be read reliably, so evidence may be missing.', tone: 'unable' },
};

function Icon({ children, size = 14 }: { children: ReactNode; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {children}
    </svg>
  );
}

function highlighted(passage: EvidencePassage): ReactNode[] {
  const nodes: ReactNode[] = [];
  let cursor = 0;
  for (const { start, end } of passage.highlights) {
    if (start < cursor || end > passage.text.length) continue;
    if (start > cursor) nodes.push(passage.text.slice(cursor, start));
    nodes.push(<mark key={`${start}-${end}`}>{passage.text.slice(start, end)}</mark>);
    cursor = end;
  }
  if (cursor < passage.text.length) nodes.push(passage.text.slice(cursor));
  return nodes;
}

function Signals({ passage }: { passage: EvidencePassage }) {
  const s = passage.signals;
  const chips: Array<{ tone: 'pass' | 'fail' | 'unable' | 'na'; text: ReactNode }> = [];
  if (s.patient_match === 'match') chips.push({ tone: 'pass', text: 'Patient matches' });
  if (s.patient_match === 'mismatch') chips.push({ tone: 'fail', text: 'Different patient' });
  if (s.patient_match === 'unknown') chips.push({ tone: 'na', text: 'Patient not named' });
  if (s.date_relation === 'equal') chips.push({ tone: 'pass', text: 'Service date matches' });
  if (s.date_relation === 'different') chips.push({ tone: 'unable', text: 'Another date' });
  for (const id of s.identifier_found) chips.push({ tone: 'na', text: <><span className="mono">{id}</span> found</> });
  if (s.status_hint) {
    chips.push({
      tone: s.status_hint === 'denied' ? 'fail' : s.status_hint === 'approved' || s.status_hint === 'final' ? 'pass' : 'unable',
      text: `Says: ${s.status_hint}`,
    });
  }
  if (chips.length === 0) return null;
  return (
    <ul className="iv-ev-signals" aria-label="Consistency signals">
      {chips.map((chip, index) => (
        <li key={index} className={`is-${chip.tone}`}>
          <span className="iv-ev-dot" aria-hidden="true">{chip.tone === 'pass' ? '✓' : chip.tone === 'fail' ? '!' : chip.tone === 'unable' ? '~' : '·'}</span>
          {chip.text}
        </li>
      ))}
    </ul>
  );
}

function PassageCard({ passage, reasonTargets, onUseAsReason }: {
  passage: EvidencePassage;
  reasonTargets: ReasonTarget[];
  onUseAsReason?: (reference: string, target: ReasonTarget) => void;
}) {
  const where = passage.source === 'inline' ? 'Text on the claim' : passage.page ? `Page ${passage.page}` : 'PDF';
  const reference = `Evidence: ${passage.attachment_id}${passage.page ? ` p.${passage.page}` : ''} (${passage.passage_id})`;
  const targets = TARGET_ORDER.filter((target) => reasonTargets.includes(target));
  const head = (
    <div className="iv-ev-head">
      <span className={`iv-ev-file${passage.source === 'inline' ? ' is-inline' : ''}`} aria-hidden="true">
        {passage.source === 'inline' ? 'TXT' : 'PDF'}
      </span>
      <span className="iv-ev-name">
        <b>{passage.filename}</b>
        <small>{where} · <span className="mono">{passage.attachment_id}</span></small>
      </span>
    </div>
  );

  if (passage.signals.injection_suspected) {
    return (
      <li className="iv-ev-card is-suspect">
        {head}
        <p className="iv-ev-warn">Contains instruction-like text. Shown as plain text and ignored by the system.</p>
        <details className="iv-ev-raw">
          <summary>Show the text</summary>
          <p>{passage.text}</p>
        </details>
        <Signals passage={passage} />
      </li>
    );
  }

  return (
    <li className="iv-ev-card">
      {head}
      <blockquote className="iv-ev-quote">{highlighted(passage)}</blockquote>
      <Signals passage={passage} />
      {onUseAsReason && targets.length > 0 && (
        // The reviewer picks which decision the passage supports; that form then opens to finish it.
        <div className="iv-ev-cite" role="group" aria-label={`Cite this passage from ${passage.filename}`}>
          <span>Cite in</span>
          {targets.map((target) => (
            <button key={target} type="button" className="iv-ev-cite-btn" onClick={() => onUseAsReason(reference, target)}>
              <Icon size={13}>{REASON_TARGET[target].icon}</Icon>
              {REASON_TARGET[target].label}
            </button>
          ))}
        </div>
      )}
    </li>
  );
}

interface Props {
  claim: BackendClaim;
  ruleId: string;
  /** Bumped by the documents panel so a fresh search runs after uploads. */
  documentsVersion?: number;
  /** The decisions open on the claim right now; the passage can be cited in any of them. */
  reasonTargets?: ReasonTarget[];
  onUseAsReason?: (reference: string, target: ReasonTarget) => void;
}

export default function SupportingPassages({ claim, ruleId, documentsVersion = 0, reasonTargets = [], onUseAsReason }: Props) {
  const key = `${claim.claim_id}:${ruleId}`;
  const [result, setResult] = useState<EvidenceResponse | null>(() => evidenceCache.get(key) ?? null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setFailed(false);
    const cached = evidenceCache.get(key);
    setResult(cached ?? null);
    if (cached) return;
    getEvidence(claim, ruleId, controller.signal)
      .then((response) => {
        evidenceCache.set(key, response);
        setResult(response);
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        setFailed(true);
      });
    return () => controller.abort();
  }, [claim, ruleId, key, documentsVersion]);

  const banners = (result?.advisory ?? []).flatMap((flag) => {
    const entry = ADVISORY_TEXT[flag];
    return entry ? [{ flag, ...entry }] : [];
  });
  const searched = result?.documents_searched ?? 0;

  return (
    <section className="iv-ev" aria-live="polite" aria-labelledby={`iv-ev-${ruleId}`}>
      <div className="iv-ev-top">
        <h3 id={`iv-ev-${ruleId}`}>From the documents</h3>
        {result && (
          <span>
            {result.passages.length} passage{result.passages.length === 1 ? '' : 's'} · {searched} document{searched === 1 ? '' : 's'} searched
          </span>
        )}
      </div>

      {failed ? (
        <p className="iv-ev-empty">Document search is unavailable right now. The finding and the review actions are unaffected.</p>
      ) : !result ? (
        <div className="iv-ev-loading" role="status" aria-label="Searching the attached documents">
          <i /><i /><i />
        </div>
      ) : (
        <>
          {banners.length > 0 && (
            <ul className="iv-ev-advisories">
              {banners.map((banner) => <li key={banner.flag} className={`is-${banner.tone}`}>{banner.text}</li>)}
            </ul>
          )}
          {result.passages.length === 0 ? (
            <p className="iv-ev-empty">
              {searched > 0
                ? 'Nothing in the attached documents mentions this finding.'
                : 'No documents are attached yet. Attach a PDF on the invoice and it is searched here.'}
            </p>
          ) : (
            <ol className="iv-ev-list">
              {result.passages.map((passage) => (
                <PassageCard key={passage.passage_id} passage={passage} reasonTargets={reasonTargets} onUseAsReason={onUseAsReason} />
              ))}
            </ol>
          )}
          <p className="iv-ev-notice">
            <Icon size={12}><circle cx="12" cy="12" r="9" /><path d="M12 8v5M12 16.5v.5" /></Icon>
            Unverified document text. It never changes a rule result.
          </p>
        </>
      )}
    </section>
  );
}
