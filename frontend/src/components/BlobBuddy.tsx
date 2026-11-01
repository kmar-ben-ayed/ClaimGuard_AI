import { useEffect, useState } from 'react';
import { motion, useReducedMotion, AnimatePresence } from 'framer-motion';
import { CATEGORY_LABEL, COPILOT_CONTEXT_EVENT, describePath, getCopilotHints, type CopilotHint } from '../api/learning';
import { startTour } from '../api/onboarding';
import { OPEN_BLOBBY_EVENT } from './HelpMenu';

// Blobby: a small glowing companion parked at the side of the workspace that
// offers page tips and shortcuts, and passes on what the system learned from
// reviewers (docs/LEARNING.md). It only knows the current page name and the
// copilot's hints (rule ids, counts and states), never claim data, so it cannot
// leak anything a page has not already shown. It suggests; people decide.

type Mood = 'idle' | 'happy' | 'alert' | 'sleepy';

const TIPS: Record<string, { title: string; tips: string[] }> = {
  dashboard: { title: 'Overview', tips: ['Cards show today at a glance. Click one to drill in.', 'The review count in the dock updates live.'] },
  claims: { title: 'Claims', tips: ['Open a claim to see each rule finding.', 'The number on the Claims icon counts claims that need a reviewer.', 'Use search (Ctrl K) to jump straight to a claim id.'] },
  'claim-review': { title: 'Claim review', tips: ['Rules decide, AI explains, you approve.', 'Explanations arrive after the rule result; the status never changes because of them.', 'Dismissing a finding? Say what the rule should have said and why: repeated reasons can propose a better rule.'] },
  runs: { title: 'Runs', tips: ['Each run lists how many claims passed, failed or need review.'] },
  audit: { title: 'Audit trail', tips: ['Every decision is written here before it is applied.'] },
  ingest: { title: 'Ingest data', tips: ['Upload a file and watch the job progress live.'] },
  rules: { title: 'Policy & rules', tips: ['Draft a rule and watch it stream in stage by stage.', 'A drafted rule still needs approval before it runs.'] },
  admin: { title: 'System admin', tips: ['Invite people and set their roles here.'] },
  analytics: { title: 'Analytics', tips: ['Hover a chart to see exact values.'] },
  profile: { title: 'Profile & preferences', tips: ['Switch light or dark theme here.'] },
};

const STORAGE_KEY = 'claimguard-blobby';
const SLEEP_AFTER_MS = 45000;

function readEnabled() {
  try { return localStorage.getItem(STORAGE_KEY) !== 'off'; } catch { return true; }
}
function writeEnabled(on: boolean) {
  try { localStorage.setItem(STORAGE_KEY, on ? 'on' : 'off'); } catch { /* storage blocked */ }
}

interface BlobBuddyProps {
  page: string;
  onSearch: () => void;
  onNavigate: (page: string, claimId?: string) => void;
}

export default function BlobBuddy({ page, onSearch, onNavigate }: BlobBuddyProps) {
  const reduceMotion = useReducedMotion();
  const [enabled, setEnabled] = useState(readEnabled);
  const [open, setOpen] = useState(false);
  const [tipIndex, setTipIndex] = useState(0);
  const [mood, setMood] = useState<Mood>('idle');
  const [blink, setBlink] = useState(false);
  const [hints, setHints] = useState<CopilotHint[]>([]);
  // The Help menu's "Tips for this page" opens Blobby (and brings it back if it was hidden).
  useEffect(() => {
    const show = () => { setEnabled(true); writeEnabled(true); setOpen(true); };
    window.addEventListener(OPEN_BLOBBY_EVENT, show);
    return () => window.removeEventListener(OPEN_BLOBBY_EVENT, show);
  }, []);
  // The rules of the findings on the page (Claim review tells Blobby; ids only).
  const [ruleIds, setRuleIds] = useState<string[]>([]);
  useEffect(() => {
    const onContext = (event: Event) => {
      const ids = (event as CustomEvent<{ ruleIds?: string[] }>).detail?.ruleIds ?? [];
      setRuleIds((current) => (current.join(',') === ids.join(',') ? current : ids));
    };
    window.addEventListener(COPILOT_CONTEXT_EVENT, onContext);
    return () => window.removeEventListener(COPILOT_CONTEXT_EVENT, onContext);
  }, []);

  // What the system learned that matters on this page (an administrator also sees proposals).
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    getCopilotHints(page, page === 'claim-review' ? ruleIds : [], controller.signal).then(setHints).catch(() => setHints([]));
    return () => controller.abort();
  }, [page, enabled, ruleIds]);

  useEffect(() => {
    if (reduceMotion) return;
    const id = window.setInterval(() => {
      setBlink(true);
      window.setTimeout(() => setBlink(false), 140);
    }, 4200);
    return () => window.clearInterval(id);
  }, [reduceMotion]);

  // New page: a short burst of recognition, then back to idle.
  useEffect(() => {
    setTipIndex(0);
    setMood('alert');
    const id = window.setTimeout(() => setMood('idle'), 1400);
    return () => window.clearTimeout(id);
  }, [page]);

  // Doze off when nobody has touched the page for a while; wake on any input.
  useEffect(() => {
    let timer = window.setTimeout(() => setMood('sleepy'), SLEEP_AFTER_MS);
    const wake = () => {
      window.clearTimeout(timer);
      setMood((m) => (m === 'sleepy' ? 'idle' : m));
      timer = window.setTimeout(() => setMood('sleepy'), SLEEP_AFTER_MS);
    };
    window.addEventListener('pointerdown', wake);
    window.addEventListener('keydown', wake);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener('pointerdown', wake);
      window.removeEventListener('keydown', wake);
    };
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, []);

  const info = TIPS[page] ?? { title: 'ClaimGuard', tips: ['Press Ctrl K to search anywhere.'] };
  const go = (target: HintTarget) => {
    if (typeof target === 'object') onNavigate('claim-review', target.claimId);
    else if (target === 'rules') onNavigate('admin');  // rule editing and suggestions live in System admin
    else document.getElementById('rule-learning')?.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' });
  };

  if (!enabled) {
    return (
      <button
        type="button"
        className="blobby-wake"
        aria-label="Bring Blobby back"
        onClick={() => { setEnabled(true); writeEnabled(true); }}
      >
        <BlobFace mood="sleepy" blink={false} size={30} />
      </button>
    );
  }

  return (
    <div className="blobby">
      <AnimatePresence>
        {open && (
          <motion.div
            className="blobby-bubble"
            role="dialog"
            aria-label="Blobby tips"
            initial={{ opacity: 0, scale: 0.85, y: 6 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.9, y: 4 }}
            transition={{ type: 'spring', stiffness: 420, damping: 28 }}
          >
            {hints.length > 0 && (
              <div className="blobby-hints">
                <p className="blobby-title">Blobby noticed</p>
                <ul>
                  {hints.map((hint) => <HintItem key={hintKey(hint)} hint={hint} onGo={(target) => { setOpen(false); go(target); }} />)}
                </ul>
              </div>
            )}
            <p className="blobby-title">{info.title}</p>
            <p className="blobby-tip">{info.tips[tipIndex % info.tips.length]}</p>
            <div className="blobby-actions">
              {info.tips.length > 1 && (
                <button type="button" onClick={() => setTipIndex((i) => i + 1)}>Next tip</button>
              )}
              <button type="button" onClick={() => { setOpen(false); onSearch(); }}>Search</button>
              <button type="button" onClick={() => { setOpen(false); startTour(); }}>Show me around</button>
              {page !== 'claims' && (
                <button type="button" onClick={() => { setOpen(false); onNavigate('claims'); }}>Claims</button>
              )}
              <button
                type="button"
                className="blobby-hide"
                onClick={() => { setOpen(false); setEnabled(false); writeEnabled(false); }}
              >
                Hide me
              </button>
            </div>
          </motion.div>
        )}
      </AnimatePresence>

      <motion.button
        type="button"
        className="blobby-body"
        aria-label={open ? 'Close Blobby' : hints.length ? `Open Blobby: ${hints.length} suggestion${hints.length === 1 ? '' : 's'}` : 'Open Blobby, your workspace helper'}
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        animate={reduceMotion ? undefined : { y: [0, -5, 0] }}
        transition={{ duration: 3.2, repeat: Infinity, ease: 'easeInOut' }}
        whileHover={reduceMotion ? undefined : { scale: 1.07 }}
        whileTap={reduceMotion ? undefined : { scale: 0.93 }}
      >
        <BlobFace mood={open ? 'happy' : mood} blink={blink} size={72} />
        {hints.length > 0 && !open && <span className="blobby-dot" aria-hidden="true" />}
      </motion.button>
    </div>
  );
}

const CLOUD =
  'M30 14c6-9 22-9 27 2 10-3 19 6 15 16 8 4 8 17-1 21-1 10-13 15-21 9-6 7-19 7-24-1-10 3-19-5-16-14-8-4-8-17 2-20-2-9 9-16 18-13z';

export function BlobFace({ mood, blink, size }: { mood: Mood; blink: boolean; size: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 80 80" aria-hidden="true" className={`blobby-svg mood-${mood}`}>
      <defs>
        <radialGradient id="blobby-shell" cx="45%" cy="35%" r="70%">
          <stop offset="0%" stopColor="#8a7dff" />
          <stop offset="70%" stopColor="#4b3bd6" />
          <stop offset="100%" stopColor="#2f2299" />
        </radialGradient>
        <filter id="blobby-soft" x="-30%" y="-30%" width="160%" height="160%">
          <feGaussianBlur stdDeviation="5" />
        </filter>
        <filter id="blobby-glow" x="-40%" y="-40%" width="180%" height="180%">
          <feGaussianBlur stdDeviation="3" result="b" />
          <feMerge><feMergeNode in="b" /><feMergeNode in="SourceGraphic" /></feMerge>
        </filter>
        <clipPath id="blobby-clip"><path d={CLOUD} /></clipPath>
      </defs>
      <path d={CLOUD} fill="url(#blobby-shell)" filter="url(#blobby-glow)" />
      <g clipPath="url(#blobby-clip)" filter="url(#blobby-soft)" className="blobby-core">
        <circle cx="34" cy="38" r="13" fill="#ff5fa2" />
        <circle cx="48" cy="34" r="11" fill="#ffd36b" />
        <circle cx="44" cy="48" r="12" fill="#3fd0ff" />
      </g>
      <ellipse cx="28" cy="22" rx="8" ry="4" fill="#fff" opacity="0.25" />
      <Eyes mood={mood} blink={blink} />
    </svg>
  );
}

function Eyes({ mood, blink }: { mood: Mood; blink: boolean }) {
  const stroke = { stroke: '#fff', strokeWidth: 3.2, strokeLinecap: 'round' as const, fill: 'none' };
  if (mood === 'sleepy' || blink) {
    return <g {...stroke}><path d="M28 37h6" /><path d="M44 37h6" /></g>;
  }
  if (mood === 'alert') {
    // a wink, like the "| <" face
    return <g {...stroke}><path d="M32 32v9" /><path d="M50 32l-5 4 5 4" /></g>;
  }
  return <g {...stroke}><path d="M29 33l2 7" /><path d="M35 33l1 7" /><path d="M44 33l1 7" /><path d="M49 33l1 7" /></g>;
}

type HintTarget = 'rules' | 'rule-learning' | { claimId: string };

function hintKey(hint: CopilotHint): string {
  if (hint.kind === 'proposal') return hint.proposal_id;
  if (hint.kind === 'review_first') return 'review-first';
  return `${hint.kind}-${hint.rule_id}`;
}

/** One suggestion, in words, with the one button that does something about it. */
function HintItem({ hint, onGo }: { hint: CopilotHint; onGo: (target: HintTarget) => void }) {
  switch (hint.kind) {
    case 'proposal':
      return (
        <li>
          <span>
            <b>{hint.rule_id}</b>: {hint.support} claims dismissed by {hint.reviewers} reviewers ({CATEGORY_LABEL[hint.reason_category].toLowerCase()}).{' '}
            {hint.state === 'ready' ? 'A revision is ready for you to check.' : hint.state === 'drafting' ? 'A revision is being drafted.' : 'It needs your decision.'}
          </span>
          <button type="button" onClick={() => onGo('rules')}>Open suggestions</button>
        </li>
      );
    case 'lowest_agreement':
      return (
        <li>
          <span><b>{hint.rule_id}</b> has the most dismissals: {hint.dismissed} of {hint.reviewed} reviewed findings.</span>
          <button type="button" onClick={() => onGo('rule-learning')}>Show me</button>
        </li>
      );
    case 'dismissal_pattern':
      return (
        <li>
          <span>
            {hint.reviewers > 1 ? `${hint.reviewers} reviewers` : 'A reviewer'} dismissed <b>{hint.rule_id}</b> on {hint.dismissed} claims
            for the same reason: {CATEGORY_LABEL[hint.reason_category].toLowerCase()}. If you agree, say so when you dismiss it.
          </span>
        </li>
      );
    case 'review_first':
      return (
        <li>
          <span>These {hint.claim_ids.length} claims have the least certain results. Reviewing them first teaches the rules the most.</span>
          <span className="blobby-claims">
            {hint.claim_ids.map((claimId) => (
              <button key={claimId} type="button" onClick={() => onGo({ claimId })}>{claimId}</button>
            ))}
          </span>
        </li>
      );
    case 'fix_pattern':
      return (
        <li>
          <span>
            <b>{hint.rule_id}</b> was resolved {hint.fixed} times by editing {hint.paths.map(describePath).join(', ')}. Open its
            finding to edit that field.
          </span>
        </li>
      );
  }
}
