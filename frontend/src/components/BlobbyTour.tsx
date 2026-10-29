import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useReducedMotion } from 'framer-motion';
import { getIngestedClaims } from '../api/claims';
import { getOnboarding, recordOnboarding, START_TOUR_EVENT } from '../api/onboarding';
import { currentRole } from '../api/permissions';
import { BlobFace } from './BlobBuddy';

// Blobby's welcome tour (docs/ONBOARDING.md). It shows once per account, on the first sign-in
// (the server remembers which version was finished or skipped), and again from Blobby's bubble
// or the Profile page. It only points at things: it never records a decision or changes a claim.

// Bump when the steps change enough that everyone should see the tour again.
export const TOUR_VERSION = 1;

type Role = 'auditor' | 'reviewer' | 'administrator';

interface Step {
  id: string;
  title: string;
  text: string;
  /** The page to show first; 'claim-review' opens a claim that needs review, found in the data. */
  page?: string;
  /** What to point at: the first of these that exists. None: Blobby talks from the middle. */
  targets?: string[];
  /** Who sees the step (everyone when left out). */
  roles?: Role[];
}

const REVIEWERS: Role[] = ['reviewer', 'administrator'];

const STEPS: Step[] = [
  {
    id: 'welcome',
    title: "Hi, I'm Blobby",
    text: "I'll show you around in a minute. Rules decide, the AI explains, and you approve. Nothing is recorded or changed during this tour.",
  },
  {
    id: 'dashboard',
    page: 'dashboard',
    targets: ['.ov-strip', '.ov-page'],
    title: 'Your day at a glance',
    text: 'The overview shows how many claims passed, how many need a decision, and where to start.',
  },
  {
    id: 'claims-icon',
    targets: ['[data-dock-key="claims"]'],
    title: 'Claims waiting for you',
    text: 'The number on the Claims icon counts the claims with a failed or uncertain finding: the ones that need a reviewer.',
  },
  {
    id: 'claim',
    page: 'claim-review',
    targets: ['.iv-paper'],
    title: 'A claim, read like a document',
    text: 'Parties, service lines and totals, as submitted. Small numbered markers sit next to the fields a finding is about.',
  },
  {
    id: 'finding',
    page: 'claim-review',
    targets: ['.iv-note[data-expanded="true"]', '.iv-margin'],
    title: 'Each finding explains itself',
    text: 'First what to do, then the AI\'s "Why", with citations you can click. The AI never changes the rule\'s result.',
  },
  {
    id: 'your-call',
    page: 'claim-review',
    roles: REVIEWERS,
    targets: ['.iv-verdict', '.iv-margin'],
    title: 'Your call teaches the rules',
    text: 'Confirm a finding in one click, or dismiss it by saying what the rule should have said and why. When reviewers agree, a better rule is proposed; when an edit keeps fixing a finding, it shows up as "Often fixed by".',
  },
  {
    id: 'decide',
    page: 'claim-review',
    roles: REVIEWERS,
    targets: ['.iv-decide-in'],
    title: 'Decide on the claim',
    text: 'Edit it, ask the clinic for information, reject it, or hold to sign. Every step is in the audit trail, and most can be undone.',
  },
  {
    id: 'learning',
    page: 'analytics',
    targets: ['section[aria-label="Rule learning"]'],
    title: 'What reviewers teach the rules',
    text: 'Rule learning shows how often reviewers agree with each rule, why findings were dismissed, and the fixes that usually work.',
  },
  {
    id: 'suggestions',
    page: 'admin',
    roles: ['administrator'],
    targets: ['.ad-suggestions'],
    title: 'Suggestions from reviewers',
    text: 'When reviewers keep dismissing a rule for the same reason, a revision is drafted here with their cases. It goes live only when you confirm it.',
  },
  {
    id: 'blobby',
    targets: ['.blobby-body'],
    title: "I'm always here",
    text: 'Click me on any page for tips and for what the team has learned. You can also start this tour again from my bubble or from your Profile.',
  },
];

const FIND_TIMEOUT_MS = 6000;
const PAD = 8;
const BUBBLE_W = 340;

function findTarget(step: Step): Element | null {
  for (const selector of step.targets ?? []) {
    const element = document.querySelector(selector);
    if (element && element.getClientRects().length) return element;
  }
  return null;
}

/** A claim that needs review, from the data (no fixed claim id): the first with a FAIL or an
 * UNABLE_TO_ASSESS result, else the first claim. */
async function claimToShow(): Promise<string | null> {
  try {
    const response = await getIngestedClaims(100);
    const needing = Object.entries(response.evaluations).find(([, results]) =>
      results.some((result) => result.status === 'FAIL' || result.status === 'UNABLE_TO_ASSESS'));
    return needing?.[0] ?? response.claims[0]?.claim_id ?? null;
  } catch {
    return null;
  }
}

export default function BlobbyTour({ currentPage, onNavigate }: {
  currentPage: string;
  onNavigate: (page: string, claimId?: string) => void;
}) {
  const reduceMotion = useReducedMotion();
  const [running, setRunning] = useState(false);
  const [index, setIndex] = useState(0);
  const [rect, setRect] = useState<DOMRect | null>(null);
  const [claimId, setClaimId] = useState<string | null>(null);
  const [role, setRole] = useState<Role>(() => (currentRole() as Role | null) ?? 'auditor');
  const nextRef = useRef<HTMLButtonElement>(null);
  const targetRef = useRef<Element | null>(null);
  const navigateRef = useRef(onNavigate);
  navigateRef.current = onNavigate;

  // Steps for this role; claim steps only when there is a claim to open.
  const steps = useMemo(() => STEPS.filter((step) => (!step.roles || step.roles.includes(role))
    && (step.page !== 'claim-review' || claimId)), [role, claimId]);
  const step = steps[Math.min(index, steps.length - 1)];

  const start = useCallback(async () => {
    setRole((currentRole() as Role | null) ?? 'auditor');
    setClaimId(await claimToShow());
    setIndex(0);
    setRect(null);
    setRunning(true);
  }, []);

  // First sign-in: start when this account has not finished or skipped this tour version.
  useEffect(() => {
    const controller = new AbortController();
    getOnboarding(controller.signal).then((status) => {
      setRole(status.role);
      if (!status.last || status.last.tour_version < TOUR_VERSION) void start();
    }).catch(() => undefined);  // a server access token has no account: no tour
    return () => controller.abort();
  }, [start]);

  useEffect(() => {
    const replay = () => void start();
    window.addEventListener(START_TOUR_EVENT, replay);
    return () => window.removeEventListener(START_TOUR_EVENT, replay);
  }, [start]);

  const finish = useCallback((outcome: 'completed' | 'skipped') => {
    setRunning(false);
    setRect(null);
    document.body.classList.remove('tour-on');
    recordOnboarding(TOUR_VERSION, outcome).catch(() => undefined);  // shown again next time if it fails
  }, []);

  // Each step: open its page, wait for what it points at, bring it into view and measure it.
  useEffect(() => {
    if (!running || !step) return;
    document.body.classList.add('tour-on');
    setRect(null);
    targetRef.current = null;
    if (step.page && step.page !== currentPage) {
      navigateRef.current(step.page, step.page === 'claim-review' ? claimId ?? undefined : undefined);
      return;  // runs again once the page changed
    }
    if (!step.targets?.length) return;
    let cancelled = false;
    let settle = 0;
    const startedAt = performance.now();
    const bringIntoView = (element: Element) => {
      const box = element.getBoundingClientRect();
      const visible = box.top >= 0 && box.bottom <= window.innerHeight;
      // A target taller than the window is shown from its top; otherwise centred.
      if (!visible) {
        element.scrollIntoView({ block: box.height > window.innerHeight ? 'start' : 'center', inline: 'nearest',
          behavior: reduceMotion ? 'auto' : 'smooth' });
      }
    };
    const look = () => {
      if (cancelled) return;
      const element = findTarget(step);
      if (element) {
        targetRef.current = element;
        bringIntoView(element);
        // A page still loading moves its content for a moment: keep the target in view and
        // re-measured until it settles.
        let checks = 0;
        settle = window.setInterval(() => {
          if (cancelled) return;
          bringIntoView(element);
          setRect(element.getBoundingClientRect());
          if (++checks >= 12) window.clearInterval(settle);
        }, 250);
      } else if (performance.now() - startedAt < FIND_TIMEOUT_MS) {
        window.setTimeout(look, 150);
      }  // not found: Blobby explains from the middle
    };
    look();
    return () => { cancelled = true; window.clearInterval(settle); };
  }, [running, step, currentPage, claimId, reduceMotion]);

  // Follow the target when the page scrolls or the window resizes.
  useEffect(() => {
    if (!running) return;
    const update = () => { if (targetRef.current) setRect(targetRef.current.getBoundingClientRect()); };
    window.addEventListener('resize', update);
    window.addEventListener('scroll', update, true);
    return () => {
      window.removeEventListener('resize', update);
      window.removeEventListener('scroll', update, true);
    };
  }, [running]);

  useEffect(() => {
    if (!running) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') finish('skipped');
      else if (event.key === 'ArrowRight') setIndex((i) => Math.min(i + 1, steps.length - 1));
      else if (event.key === 'ArrowLeft') setIndex((i) => Math.max(i - 1, 0));
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [running, finish, steps.length]);

  useLayoutEffect(() => { if (running) nextRef.current?.focus({ preventScroll: true }); }, [running, index]);

  if (!running || !step) return null;

  const last = index >= steps.length - 1;
  const bubble = placeBubble(rect);
  return (
    <div className={`tour${reduceMotion ? ' is-still' : ''}`}>
      {rect ? (
        <div className="tour-spot" style={{ top: rect.top - PAD, left: rect.left - PAD, width: rect.width + PAD * 2, height: rect.height + PAD * 2 }} />
      ) : (
        <div className="tour-dim" />
      )}
      <div className="tour-bubble" role="dialog" aria-labelledby="tour-title" aria-describedby="tour-text"
        style={{ top: bubble.top, left: bubble.left, width: BUBBLE_W }}>
        <div className="tour-head">
          <BlobFace mood={last ? 'happy' : 'idle'} blink={false} size={44} />
          <div>
            <p className="tour-count">{index + 1} of {steps.length}</p>
            <h2 id="tour-title">{step.title}</h2>
          </div>
        </div>
        <p id="tour-text">{step.text}</p>
        <div className="tour-actions">
          <button type="button" className="tour-skip" onClick={() => finish('skipped')}>Skip tour</button>
          <span className="tour-spacer" />
          {index > 0 && <button type="button" onClick={() => setIndex((i) => i - 1)}>Back</button>}
          <button ref={nextRef} type="button" className="is-primary"
            onClick={() => (last ? finish('completed') : setIndex((i) => i + 1))}>
            {last ? 'Finish' : index === 0 ? "Let's go" : 'Next'}
          </button>
        </div>
      </div>
    </div>
  );
}

/** Beside the target where there is room (right, left, below, above), else in the middle. */
function placeBubble(rect: DOMRect | null): { top: number; left: number } {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const height = 230;
  const clampTop = (top: number) => Math.max(12, Math.min(top, vh - height - 12));
  const clampLeft = (left: number) => Math.max(12, Math.min(left, vw - BUBBLE_W - 12));
  if (!rect) return { top: clampTop(vh / 2 - height / 2), left: clampLeft(vw / 2 - BUBBLE_W / 2) };
  const gap = PAD + 14;
  if (rect.right + gap + BUBBLE_W < vw) return { top: clampTop(rect.top), left: rect.right + gap };
  if (rect.left - gap - BUBBLE_W > 0) return { top: clampTop(rect.top), left: rect.left - gap - BUBBLE_W };
  if (rect.bottom + gap + height < vh) return { top: rect.bottom + gap, left: clampLeft(rect.left) };
  if (rect.top - gap - height > 0) return { top: rect.top - gap - height, left: clampLeft(rect.left) };
  return { top: clampTop(vh - height - 24), left: clampLeft(vw / 2 - BUBBLE_W / 2) };
}
