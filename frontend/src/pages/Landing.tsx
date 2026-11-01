import { useEffect, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import type { MouseEvent as ReactMouseEvent, PointerEvent as ReactPointerEvent, ReactNode } from 'react';
import Sentinel from '../components/Sentinel';
import type { SentinelState } from '../components/Sentinel';
import '../styles/landing.css';

interface LandingProps {
  onEnterApp: () => void;
  theme: 'light' | 'dark';
  onToggleTheme: () => void;
}

type ViewTransitionDoc = Document & { startViewTransition?: (update: () => void) => { ready: Promise<void> } };

/* This page is a showcase, shown before sign-in: it describes how ClaimGuard works and holds no
   data (no rule list, counts, versions or claims). The live rules are on Policy & Rules.
   Every example on it is an illustration built from synthetic values. */

type Tone = 'pass' | 'fail' | 'uta' | 'review' | 'na';

/* Explicit tokens per tone. Pills once derived their tint by appending an
   alpha pair to a hex string, which broke as soon as colours became tokens. */
const TONE: Record<Tone, { ink: string; bg: string; border: string; hue: string }> = {
  pass: { ink: 'var(--status-pass-ink)', bg: 'var(--status-pass-bg)', border: 'var(--status-pass-border)', hue: 'var(--status-pass)' },
  uta: { ink: 'var(--status-uta-ink)', bg: 'var(--status-uta-bg)', border: 'var(--status-uta-border)', hue: 'var(--status-uta)' },
  fail: { ink: 'var(--status-fail-ink)', bg: 'var(--status-fail-bg)', border: 'var(--status-fail-border)', hue: 'var(--status-fail)' },
  review: { ink: 'var(--accent-subtle-ink)', bg: 'var(--accent-subtle)', border: 'var(--status-review-border)', hue: 'var(--status-review)' },
  na: { ink: 'var(--text-secondary)', bg: 'var(--status-na-bg)', border: 'var(--status-na-border)', hue: 'var(--text-tertiary)' },
};

const NAV_LINKS = [
  { id: 'top', label: 'Overview' },
  { id: 'principles', label: 'Principles' },
  { id: 'workflow', label: 'Workflow' },
  { id: 'trust', label: 'Uncertainty' },
  { id: 'oversight', label: 'Oversight' },
];

const Icon = {
  rules: (color: string) => (
    <svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true">
      <rect x="2" y="3" width="16" height="14" rx="2" stroke={color} strokeWidth="1.5" />
      <path d="M6 8h8M6 12h5" stroke={color} strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  ),
  ai: (color: string) => (
    <svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true">
      <path d="M4 5.5A2.5 2.5 0 016.5 3h7A2.5 2.5 0 0116 5.5v5a2.5 2.5 0 01-2.5 2.5H9l-3.5 3v-3A2.5 2.5 0 014 10.5v-5z" stroke={color} strokeWidth="1.5" strokeLinejoin="round" />
      <path d="M7.5 7.5h5M7.5 10h3" stroke={color} strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  ),
  human: (color: string) => (
    <svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true">
      <circle cx="10" cy="7" r="3" stroke={color} strokeWidth="1.5" />
      <path d="M4 17c0-3.3 2.7-6 6-6s6 2.7 6 6" stroke={color} strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  ),
  audit: (color: string) => (
    <svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true">
      <rect x="3" y="8.5" width="14" height="9" rx="2" stroke={color} strokeWidth="1.5" />
      <path d="M6.5 8.5V6a3.5 3.5 0 017 0v2.5" stroke={color} strokeWidth="1.5" strokeLinecap="round" />
      <path d="M10 12v2" stroke={color} strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  ),
};

const TRIAD: { label: string; desc: string; tone: Tone; icon: (c: string) => ReactNode }[] = [
  { label: 'Rules decide', desc: 'Deterministic engine', tone: 'review', icon: Icon.rules },
  { label: 'AI explains', desc: 'Grounded in evidence', tone: 'pass', icon: Icon.ai },
  { label: 'Humans approve', desc: 'Every decision audited', tone: 'uta', icon: Icon.human },
];

const FEATURES: { title: string; desc: string; tag: string; tone: Tone; icon: (c: string) => ReactNode }[] = [
  {
    title: 'Deterministic rules',
    desc: 'Payer rules run as versioned data in one engine that always returns the same result for the same input. The engine is authoritative.',
    tag: 'Authoritative',
    tone: 'review',
    icon: Icon.rules,
  },
  {
    title: 'Grounded AI',
    desc: 'Explanations are anchored to the rule result and the extracted evidence, then checked before they are shown. The AI never decides; it explains.',
    tag: 'Explainable',
    tone: 'pass',
    icon: Icon.ai,
  },
  {
    title: 'Human oversight',
    desc: 'Uncertain or high-severity findings go to structured human review. Reviewers confirm, dismiss with a reason, or request information.',
    tag: 'Human-in-the-loop',
    tone: 'uta',
    icon: Icon.human,
  },
  {
    title: 'Auditability',
    desc: 'Every system action and human decision lands in a hash-chained, tamper-evident audit log. Nothing is silently changed or lost.',
    tag: 'Traceable',
    tone: 'review',
    icon: Icon.audit,
  },
];

const WORKFLOW_STEPS = [
  { who: 'Ingestion', label: 'Claim received', detail: 'FHIR, CSV or JSONL is normalised into one structured claim.' },
  { who: 'Rule engine', label: 'Rules evaluated', detail: 'Each payer rule returns a deterministic outcome and severity.' },
  { who: 'Evidence + AI', label: 'Evidence inspected', detail: 'Source paths are preserved and the AI explains what it found.' },
  { who: 'Reviewer', label: 'Reviewer decides', detail: 'A person takes the decision, which is recorded to the audit log.' },
];

const UNCERTAINTY_STATES: { status: string; sentinel: SentinelState; tone: Tone; desc: string }[] = [
  { status: 'Pass', sentinel: 'pass', tone: 'pass', desc: 'All evidence present. Rule requirements met.' },
  { status: 'Fail', sentinel: 'fail', tone: 'fail', desc: 'Evidence confirms rule requirements are not met.' },
  { status: 'Unable to assess', sentinel: 'uncertain', tone: 'uta', desc: 'Required evidence is absent. Assessment withheld.' },
  { status: 'Not applicable', sentinel: 'idle', tone: 'na', desc: 'The rule does not apply to this claim type.' },
];

/* An illustrative review, not a real claim: one check for each of the four outcomes. */
const EXAMPLE_CHECKS: { name: string; status: string; tone: Tone }[] = [
  { name: 'Required claim information', status: 'Pass', tone: 'pass' },
  { name: 'Authorization reference', status: 'Fail', tone: 'fail' },
  { name: 'Authorization record', status: 'Unable to assess', tone: 'uta' },
  { name: 'Supporting document', status: 'Not applicable', tone: 'na' },
];

const REVIEW_ACTIONS = ['Confirm', 'Dismiss with reason', 'Request information', 'Correct and re-check'];

const prefersReducedMotion = () =>
  typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function ArrowIcon({ size = 14 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <path d="M3 8h10M9 4l4 4-4 4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function Chip({ tone, children }: { tone: Tone | 'review'; children: ReactNode }) {
  return <span className={`landing-chip is-${tone}`}>{children}</span>;
}

const AI_TEXT =
  'The procedure on line 1 requires prior authorization, but no authorization reference was submitted with the claim.';

/* Phases of the live example: 0 scanning → 1 rule fails → 2 AI explains → 3 reviewer confirms → 4 sealed. */
const PHASE_MS = [1700, 1300, 0, 1500, 3400];
const TYPE_MS = 22;

function stepState(step: number, phase: number) {
  if (phase > step) return 'is-done';
  if (phase === step) return 'is-active';
  return 'is-pending';
}

/* The hero illustration plays itself: it shows the product's whole idea in about ten seconds,
   then loops. It pauses while hovered (so it can be read), while off screen, and it stays on
   its final frame for people who ask for reduced motion. */
function HeroDemo() {
  const reduced = prefersReducedMotion();
  const [phase, setPhase] = useState(reduced ? 4 : 0);
  const [typed, setTyped] = useState(reduced ? AI_TEXT.length : 0);
  const [hovered, setHovered] = useState(false);
  const [onScreen, setOnScreen] = useState(true);
  const ref = useRef<HTMLElement>(null);
  const paused = reduced || hovered || !onScreen;

  useEffect(() => {
    const el = ref.current;
    if (!el || !('IntersectionObserver' in window)) return;
    const io = new IntersectionObserver(([e]) => setOnScreen(e.isIntersecting), { threshold: 0.2 });
    io.observe(el);
    return () => io.disconnect();
  }, []);

  useEffect(() => {
    if (paused) return;
    if (phase === 2) {
      if (typed < AI_TEXT.length) {
        const t = window.setTimeout(() => setTyped(n => Math.min(AI_TEXT.length, n + 2)), TYPE_MS);
        return () => window.clearTimeout(t);
      }
      const t = window.setTimeout(() => setPhase(3), 700);
      return () => window.clearTimeout(t);
    }
    const t = window.setTimeout(() => {
      if (phase === 4) {
        setTyped(0);
        setPhase(0);
      } else {
        setPhase(phase + 1);
      }
    }, PHASE_MS[phase]);
    return () => window.clearTimeout(t);
  }, [phase, typed, paused]);

  const sealed = phase === 4;

  return (
    <figure
      ref={ref}
      className="landing-hero-visual"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <div className={`sc-glass-card landing-demo phase-${phase}`}>
        <div className="landing-demo-beam" aria-hidden="true" />
        <div className="landing-demo-head">
          <div className="landing-demo-id">
            <Sentinel state={sealed ? 'pass' : phase === 0 ? 'scanning' : 'review'} size={40} />
            <div>
              <div className="landing-kicker">Example finding</div>
              <div className="landing-demo-title">Claim CLM-0042 · line 1</div>
            </div>
          </div>
          <span className="landing-demo-status" key={sealed ? 'sealed' : phase === 0 ? 'scan' : 'review'}>
            {sealed ? <Chip tone="pass">Confirmed</Chip> : phase === 0 ? <Chip tone="na">Checking…</Chip> : <Chip tone="review">Needs review</Chip>}
          </span>
        </div>

        <ol className="landing-demo-steps">
          <li className={`landing-demo-step ${stepState(0, phase === 0 ? 0 : 1)}`}>
            <span className="landing-demo-num" aria-hidden="true">1</span>
            <div>
              <div className="landing-demo-label">
                <span>Rule: Authorization reference</span>
                {phase === 0 ? <span className="landing-demo-wait" aria-hidden="true"><i /><i /><i /></span> : <span className="landing-pop"><Chip tone="fail">Fail</Chip></span>}
              </div>
              <div className="landing-code">
                /lines/0/authorization_id <span className="is-op">=</span> <span className="is-null">null</span>
              </div>
            </div>
          </li>
          <li className={`landing-demo-step ${stepState(2, phase < 2 ? 1 : phase)}`}>
            <span className="landing-demo-num" aria-hidden="true">2</span>
            <div>
              <div className="landing-demo-label">AI explanation · checked against evidence</div>
              <blockquote className="landing-quote">
                <span className="landing-quote-ghost" aria-hidden="true">{AI_TEXT}</span>
                <span className="landing-quote-typed">
                  {AI_TEXT.slice(0, typed)}
                  {phase === 2 && <span className="landing-caret" aria-hidden="true" />}
                </span>
              </blockquote>
            </div>
          </li>
          <li className={`landing-demo-step ${stepState(3, phase < 3 ? 2 : phase)}`}>
            <span className="landing-demo-num" aria-hidden="true">3</span>
            <div>
              <div className="landing-demo-label">Reviewer decides</div>
              <div className="landing-actions" aria-label="Reviewer actions (illustration)">
                <span className={`landing-action${phase >= 3 ? ' is-primary' : ''}${phase === 3 ? ' is-pressing' : ''}`}>Confirm</span>
                <span className="landing-action">Dismiss</span>
                <span className="landing-action">Request info</span>
              </div>
            </div>
          </li>
        </ol>

        <div className={`landing-demo-foot${sealed ? ' is-sealed' : ''}`}>
          <svg width="14" height="14" viewBox="0 0 20 20" fill="none" aria-hidden="true">
            <rect x="3" y="8.5" width="14" height="9" rx="2" stroke="currentColor" strokeWidth="1.5" />
            <path className="landing-lock-shackle" d="M6.5 8.5V6a3.5 3.5 0 017 0v2.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
          {sealed ? (
            <span className="landing-pop">
              Recorded to the audit chain · <code>#a41f…9c</code>
            </span>
          ) : (
            <span>Awaiting reviewer decision…</span>
          )}
        </div>
      </div>
      <figcaption className="landing-caption">
        Illustration with synthetic data{reduced ? '' : hovered ? ' · paused' : ' · hover to pause'}
      </figcaption>
    </figure>
  );
}

export default function Landing({ onEnterApp, theme, onToggleTheme }: LandingProps) {
  const [activeNav, setActiveNav] = useState('top');

  /* Scroll-spy: keep the pill nav in sync with what is on screen, not only with the last click. */
  useEffect(() => {
    const sections = NAV_LINKS.map(l => document.getElementById(l.id)).filter((el): el is HTMLElement => !!el);
    if (!('IntersectionObserver' in window) || sections.length === 0) return;
    const observer = new IntersectionObserver(
      entries => {
        const visible = entries.filter(e => e.isIntersecting).sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
        if (visible[0]) setActiveNav(visible[0].target.id);
      },
      { rootMargin: '-45% 0px -50% 0px' },
    );
    sections.forEach(s => observer.observe(s));
    return () => observer.disconnect();
  }, []);

  /* Scroll reveal: sections rise in once as they enter the viewport. Skipped entirely
     (content simply shown) when the user prefers reduced motion. */
  const [revealReady, setRevealReady] = useState(false);
  useEffect(() => {
    if (prefersReducedMotion() || !('IntersectionObserver' in window)) return;
    setRevealReady(true);
    const els = document.querySelectorAll<HTMLElement>('.landing-shell [data-reveal]');
    const io = new IntersectionObserver(
      entries => entries.forEach(e => {
        if (e.isIntersecting) {
          e.target.classList.add('is-in');
          io.unobserve(e.target);
        }
      }),
      { rootMargin: '0px 0px -12% 0px', threshold: 0.12 },
    );
    els.forEach(el => io.observe(el));
    return () => io.disconnect();
  }, []);

  /* Spotlight: cards marked .landing-spot glow softly under the pointer. */
  const onPointerMove = (e: ReactPointerEvent) => {
    if (e.pointerType !== 'mouse') return;
    const card = (e.target as HTMLElement).closest<HTMLElement>('.landing-spot');
    if (!card) return;
    const r = card.getBoundingClientRect();
    card.style.setProperty('--mx', `${e.clientX - r.left}px`);
    card.style.setProperty('--my', `${e.clientY - r.top}px`);
  };

  /* Theme switch: where the browser supports view transitions, the new theme spreads out
     in a circle from the button; otherwise it simply switches. */
  const toggleTheme = (e: ReactMouseEvent<HTMLButtonElement>) => {
    const doc = document as ViewTransitionDoc;
    if (!doc.startViewTransition || prefersReducedMotion()) {
      onToggleTheme();
      return;
    }
    const rect = e.currentTarget.getBoundingClientRect();
    const x = e.clientX || rect.left + rect.width / 2;
    const y = e.clientY || rect.top + rect.height / 2;
    const radius = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y));
    const transition = doc.startViewTransition(() => flushSync(onToggleTheme));
    transition.ready
      .then(() => {
        document.documentElement.animate(
          { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`] },
          { duration: 650, easing: 'cubic-bezier(0.4, 0, 0.2, 1)', pseudoElement: '::view-transition-new(root)' },
        );
      })
      .catch(() => {});
  };

  const scrollTo = (id: string) => {
    setActiveNav(id);
    const target = document.getElementById(id);
    if (!target) return;
    target.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' });
    // Move focus with the scroll so keyboard and screen-reader users land in the section too.
    target.setAttribute('tabindex', '-1');
    target.focus({ preventScroll: true });
  };

  return (
    <div className={`landing-shell sc-canvas${revealReady ? ' has-reveal' : ''}`} onPointerMove={onPointerMove}>
      <a className="landing-skip" href="#top" onClick={e => { e.preventDefault(); scrollTo('top'); }}>
        Skip to content
      </a>

      {/* Ambient background: fluid ribbon only. The old "FUTURE MEDICINE" watermark sat
          behind the hero copy and lowered its contrast without saying anything about the product. */}
      <div className="sc-bg" aria-hidden="true">
        <svg className="sc-ribbon" viewBox="0 0 100 100" preserveAspectRatio="none">
          <path d="M0,80 Q30,40 50,70 T100,30 L100,100 L0,100 Z" fill="url(#cg-landing-ribbon)" />
          <defs>
            <linearGradient id="cg-landing-ribbon" x1="0%" y1="0%" x2="100%" y2="100%">
              <stop offset="0%" stopColor="#00F2FE" />
              <stop offset="50%" stopColor="#4FACFE" />
              <stop offset="100%" stopColor="var(--status-pass)" />
            </linearGradient>
          </defs>
        </svg>
      </div>
      <div className="sc-frame" aria-hidden="true" />

      {/* ── Nav ──────────────────────────────────────────────────────────── */}
      <header className="landing-nav">
        <button type="button" className="landing-brand" onClick={() => scrollTo('top')} aria-label="ClaimGuard, back to top">
          <span className="landing-brand-mark" aria-hidden="true">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
              <defs>
                <linearGradient id="cg-brand-shield" x1="4" y1="2" x2="20" y2="22" gradientUnits="userSpaceOnUse">
                  <stop offset="0" stopColor="#00f2fe" />
                  <stop offset="1" stopColor="#4facfe" />
                </linearGradient>
              </defs>
              <path
                d="M12 2.5l7.5 2.8v6.1c0 4.6-3.1 8.4-7.5 9.6-4.4-1.2-7.5-5-7.5-9.6V5.3L12 2.5z"
                fill="url(#cg-brand-shield)"
                fillOpacity="0.16"
                stroke="url(#cg-brand-shield)"
                strokeWidth="1.8"
                strokeLinejoin="round"
              />
              <path className="landing-brand-check" pathLength={1} d="M8.4 12.1l2.5 2.5 4.8-5" stroke="#ffffff" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </span>
          <span className="landing-brand-name">
            Claim<span className="landing-brand-accent">Guard</span>
          </span>
        </button>

        <nav className="sc-pill-nav landing-pill-nav" aria-label="Page sections">
          {NAV_LINKS.map(link => (
            <button
              key={link.id}
              type="button"
              className="sc-pill-link"
              aria-current={activeNav === link.id ? 'true' : undefined}
              onClick={() => scrollTo(link.id)}
            >
              {link.label}
            </button>
          ))}
        </nav>

        <div className="landing-nav-actions">
          <button
            type="button"
            className={`landing-theme-toggle is-${theme}`}
            onClick={toggleTheme}
            aria-label={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
            title={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
          >
            {/* Sun */}
            <svg className="landing-theme-sun" width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <circle cx="12" cy="12" r="4.2" stroke="currentColor" strokeWidth="1.8" />
              <g stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
                <path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M5.3 18.7l1.6-1.6M17.1 6.9l1.6-1.6" />
              </g>
            </svg>
            {/* Moon */}
            <svg className="landing-theme-moon" width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path d="M20 14.5A8 8 0 019.5 4a8 8 0 1010.5 10.5z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />
              <path d="M16.5 3.5l.5 1.3 1.3.5-1.3.5-.5 1.3-.5-1.3-1.3-.5 1.3-.5.5-1.3z" fill="currentColor" />
            </svg>
          </button>

          {/* One clear action. "Sign in" and "Open Workspace" used to sit side by side and did the same thing. */}
          <button type="button" className="sc-cta landing-nav-cta" onClick={onEnterApp}>
            <span className="sc-cta-orb">
              <ArrowIcon />
            </span>
            <span>Sign in</span>
          </button>
        </div>
      </header>

      <main>
        {/* ── Hero ─────────────────────────────────────────────────────────── */}
        <section id="top" className="landing-hero" aria-labelledby="landing-title">
          <div className="landing-hero-grid">
            <div className="landing-hero-copy">
              <span className="sc-eyebrow">Healthcare claim pre-validation</span>

              <h1 id="landing-title" className="sc-title-caps landing-title">
                Make every claim finding <span className="landing-title-accent" data-text="inspectable.">inspectable.</span>
              </h1>

              <p className="landing-lede">
                ClaimGuard pre-validates healthcare claims before they are submitted. It reads FHIR, CSV
                and JSONL claim packages, runs them against your payer rules, and shows exactly which
                field, document or rule caused each finding, so a reviewer can see why and decide.
              </p>

              <ul className="landing-triad" aria-label="How decisions are made">
                {TRIAD.map(t => (
                  <li key={t.label} className="landing-spot">
                    <span className="landing-triad-head">
                      <span className="landing-triad-icon" style={{ background: TONE[t.tone].bg }}>
                        {t.icon(TONE[t.tone].hue)}
                      </span>
                      {t.label}
                    </span>
                    <span className="landing-triad-desc">{t.desc}</span>
                  </li>
                ))}
              </ul>

              <div className="landing-cta-row">
                <button type="button" className="sc-cta" onClick={onEnterApp}>
                  <span className="sc-cta-orb">
                    <ArrowIcon />
                  </span>
                  <span>Open review workspace</span>
                  <span className="sc-cta-chevrons" aria-hidden="true">&gt;&gt;&gt;</span>
                </button>
                <button type="button" className="landing-ghost-btn" onClick={() => scrollTo('workflow')}>
                  See how it works
                </button>
              </div>

              <p className="landing-disclaimer">
                <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                  <circle cx="8" cy="8" r="6.2" stroke="currentColor" strokeWidth="1.5" />
                  <path d="M8 7.2v3.4M8 5.2v.6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
                </svg>
                Synthetic data only. No clinical or payment decisions are made.
              </p>
            </div>

            {/* One finding, end to end: rule result → evidence → AI explanation → reviewer → audit. */}
            <HeroDemo />
          </div>
        </section>

        {/* ── Principles ───────────────────────────────────────────────────── */}
        <section id="principles" className="landing-section" aria-labelledby="principles-title">
          <div className="landing-section-inner">
            <div className="landing-section-head" data-reveal>
              <span className="sc-eyebrow">Core principles</span>
              <h2 id="principles-title" className="landing-h2">Built around trust, not black-box decisions.</h2>
              <p className="landing-section-lede">
                Every finding is deterministic. Every explanation is grounded. Every decision is recorded.
              </p>
            </div>

            <div className="landing-feature-grid" data-reveal data-stagger>
              {FEATURES.map(f => (
                <article key={f.title} className="sc-glass-card landing-feature landing-spot">
                  <div className="landing-feature-icon" style={{ background: TONE[f.tone].bg }}>
                    {f.icon(TONE[f.tone].hue)}
                  </div>
                  <div>
                    <h3>
                      {f.title}
                      <span
                        className="landing-tag"
                        style={{ color: TONE[f.tone].ink, background: TONE[f.tone].bg, borderColor: TONE[f.tone].border }}
                      >
                        {f.tag}
                      </span>
                    </h3>
                    <p>{f.desc}</p>
                  </div>
                </article>
              ))}
            </div>
          </div>
        </section>

        {/* ── Workflow ─────────────────────────────────────────────────────── */}
        <section id="workflow" className="landing-section" aria-labelledby="workflow-title">
          <div className="landing-section-inner">
            <div className="landing-section-head" data-reveal>
              <span className="sc-eyebrow">Workflow</span>
              <h2 id="workflow-title" className="landing-h2">From claim to decision in four steps</h2>
            </div>

            <ol className="landing-steps" data-reveal data-stagger>
              {WORKFLOW_STEPS.map((step, i) => (
                <li key={step.label} className="landing-step">
                  <span className="landing-step-num" aria-hidden="true">{String(i + 1).padStart(2, '0')}</span>
                  <span className="landing-step-who">{step.who}</span>
                  <h3>{step.label}</h3>
                  <p>{step.detail}</p>
                </li>
              ))}
            </ol>
          </div>
        </section>

        {/* ── Uncertainty ──────────────────────────────────────────────────── */}
        <section id="trust" className="landing-section" aria-labelledby="trust-title">
          <div className="landing-section-inner landing-split">
            <div data-reveal>
              <span className="sc-eyebrow">Epistemic integrity</span>
              <h2 id="trust-title" className="landing-h2">Designed for uncertainty</h2>
              <p>
                Missing evidence must not become fabricated certainty. ClaimGuard distinguishes between
                what it knows, what it can't determine, and what doesn't apply.
              </p>
              <p>
                When evidence is absent, the system returns <strong>Unable to assess</strong> rather than
                forcing a binary outcome. The AI cannot fill the gap: its text is checked against the
                evidence before it is shown.
              </p>
            </div>

            <div className="landing-state-grid" data-reveal data-stagger>
              {UNCERTAINTY_STATES.map(s => (
                <div
                  key={s.status}
                  className="sc-glass-card landing-state landing-spot"
                  style={{ ['--state-hue' as string]: TONE[s.tone].hue }}
                >
                  <Sentinel state={s.sentinel} size={40} />
                  <Chip tone={s.tone}>{s.status}</Chip>
                  <p>{s.desc}</p>
                </div>
              ))}
            </div>
          </div>
        </section>

        {/* ── Human oversight ──────────────────────────────────────────────── */}
        <section id="oversight" className="landing-section" aria-labelledby="oversight-title">
          <div className="landing-section-inner">
            <div className="landing-section-head" data-reveal>
              <span className="sc-eyebrow">Human oversight</span>
              <h2 id="oversight-title" className="landing-h2">Human-in-the-loop by design</h2>
              <p className="landing-section-lede">
                Every claim that needs a decision goes through structured review. Reviewers see what the
                system found, the evidence behind it, and what the AI explained.
              </p>
            </div>

            <figure className="sc-glass-card landing-review" style={{ margin: '0 auto' }} data-reveal>
              <div className="landing-review-head">
                <div>
                  <div className="landing-review-title">Example claim review</div>
                  <div className="landing-review-sub">Illustration · one check for each outcome</div>
                </div>
                <Chip tone="review">Needs review</Chip>
              </div>

              <ul className="landing-checks">
                {EXAMPLE_CHECKS.map(c => (
                  <li key={c.name} className="landing-check" style={{ ['--state-hue' as string]: TONE[c.tone].hue }}>
                    <span>{c.name}</span>
                    <Chip tone={c.tone}>{c.status}</Chip>
                  </li>
                ))}
              </ul>

              {/* Presentational: these used to be real buttons that silently jumped to sign-in. */}
              <div className="landing-review-actions">
                <span className="landing-kicker">Reviewer actions</span>
                {REVIEW_ACTIONS.map((action, i) => (
                  <span key={action} className={`landing-action${i === 0 ? ' is-primary' : ''}`}>
                    {action}
                  </span>
                ))}
              </div>
            </figure>
          </div>
        </section>

        {/* ── Closing CTA ──────────────────────────────────────────────────── */}
        <section className="landing-section" aria-labelledby="final-title">
          <div className="sc-glass-card landing-final landing-spot" data-reveal>
            <div>
              <h2 id="final-title" className="landing-h2">Ready to review claims?</h2>
              <p>Sign in with the account your administrator created to open the review workspace.</p>
            </div>
            <button type="button" className="sc-cta" onClick={onEnterApp}>
              <span className="sc-cta-orb">
                <ArrowIcon />
              </span>
              <span>Sign in to the workspace</span>
            </button>
          </div>
        </section>
      </main>

      {/* ── Footer ───────────────────────────────────────────────────────── */}
      <footer className="landing-footer">
        <span className="landing-footer-brand">
          <Sentinel state="idle" size={22} />
          ClaimGuard AI
        </span>
        <span>Synthetic data only · no clinical or payment decisions</span>
        <button type="button" className="landing-top-link" onClick={() => scrollTo('top')}>
          Back to top
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M4 10l4-4 4 4" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
        </button>
      </footer>
    </div>
  );
}
