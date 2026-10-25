import { useEffect, useState } from 'react';
import { motion, useReducedMotion, AnimatePresence } from 'framer-motion';

// Blobby: a small glowing companion parked at the side of the workspace that
// offers page tips and shortcuts. It only knows the current page name, never
// claim data, so it cannot leak anything a page has not already shown.

type Mood = 'idle' | 'happy' | 'alert' | 'sleepy';

const TIPS: Record<string, { title: string; tips: string[] }> = {
  dashboard: { title: 'Dashboard', tips: ['Cards show today at a glance. Click one to drill in.', 'The review count in the dock updates live.'] },
  claims: { title: 'Claims', tips: ['Open a claim to see each rule finding.', 'The number on the Claims icon counts claims that need a reviewer.', 'Use search (Ctrl K) to jump straight to a claim id.'] },
  'claim-review': { title: 'Claim review', tips: ['Rules decide, AI explains, you approve.', 'Explanations arrive after the rule result; the status never changes because of them.'] },
  runs: { title: 'Runs', tips: ['Each run lists how many claims passed, failed or need review.'] },
  audit: { title: 'Audit trail', tips: ['Every decision is written here before it is applied.'] },
  ingest: { title: 'Ingest', tips: ['Upload a file and watch the job progress live.'] },
  rules: { title: 'Rules', tips: ['Draft a rule and watch it stream in stage by stage.', 'A drafted rule still needs approval before it runs.'] },
  admin: { title: 'Admin', tips: ['Invite people and set their roles here.'] },
  analytics: { title: 'Analytics', tips: ['Hover a chart to see exact values.'] },
  profile: { title: 'Profile', tips: ['Switch light or dark theme here.'] },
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
  onNavigate: (page: string) => void;
}

export default function BlobBuddy({ page, onSearch, onNavigate }: BlobBuddyProps) {
  const reduceMotion = useReducedMotion();
  const [enabled, setEnabled] = useState(readEnabled);
  const [open, setOpen] = useState(false);
  const [tipIndex, setTipIndex] = useState(0);
  const [mood, setMood] = useState<Mood>('idle');
  const [blink, setBlink] = useState(false);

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
            <p className="blobby-title">{info.title}</p>
            <p className="blobby-tip">{info.tips[tipIndex % info.tips.length]}</p>
            <div className="blobby-actions">
              {info.tips.length > 1 && (
                <button type="button" onClick={() => setTipIndex((i) => i + 1)}>Next tip</button>
              )}
              <button type="button" onClick={() => { setOpen(false); onSearch(); }}>Search</button>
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
        aria-label={open ? 'Close Blobby' : 'Open Blobby, your workspace helper'}
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        animate={reduceMotion ? undefined : { y: [0, -5, 0] }}
        transition={{ duration: 3.2, repeat: Infinity, ease: 'easeInOut' }}
        whileHover={reduceMotion ? undefined : { scale: 1.07 }}
        whileTap={reduceMotion ? undefined : { scale: 0.93 }}
      >
        <BlobFace mood={open ? 'happy' : mood} blink={blink} size={72} />
      </motion.button>
    </div>
  );
}

const CLOUD =
  'M30 14c6-9 22-9 27 2 10-3 19 6 15 16 8 4 8 17-1 21-1 10-13 15-21 9-6 7-19 7-24-1-10 3-19-5-16-14-8-4-8-17 2-20-2-9 9-16 18-13z';

function BlobFace({ mood, blink, size }: { mood: Mood; blink: boolean; size: number }) {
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
