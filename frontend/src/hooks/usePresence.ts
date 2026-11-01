// Presence on one claim: announce this reviewer while they are active on the page, and list who
// else has it open. Advisory only (soft locks): nothing is disabled, the server's checks decide.
//
// The page re-announces every refresh_seconds while the reviewer has used it in the last IDLE_MS
// and the tab is visible; otherwise it stops, and the server lets the row expire (inactivity).
// presence.changed events (a count, no names) make it fetch the names over REST.

import { useCallback, useEffect, useRef, useState } from 'react';
import { announcePresence, getPresence, leavePresence, type Viewer } from '../api/presence';
import { useRealtime } from './useRealtime';

const IDLE_MS = 5 * 60_000;
const DEFAULT_REFRESH_S = 20;

export function usePresence(claimId: string | undefined, announce: boolean): Viewer[] {
  const [viewers, setViewers] = useState<Viewer[]>([]);
  const lastActivity = useRef(Date.now());
  const refreshSeconds = useRef(DEFAULT_REFRESH_S);

  const load = useCallback(() => {
    if (!claimId) return;
    getPresence(claimId).then(presence => setViewers(presence.viewers)).catch(() => undefined);
  }, [claimId]);

  const status = useRealtime(claimId ? [`claim:${claimId}`] : [], event => {
    if (event.type === 'presence.changed') load();
  }, load);

  useEffect(() => {
    if (!claimId) return;
    setViewers([]);
    const active = () => { lastActivity.current = Date.now(); };
    const events = ['pointerdown', 'keydown', 'scroll', 'pointermove'] as const;
    events.forEach(name => window.addEventListener(name, active, { passive: true }));
    let stopped = false;
    let timer = 0;
    const beat = () => {
      if (stopped) return;
      const idle = document.hidden || Date.now() - lastActivity.current > IDLE_MS;
      if (announce && !idle) {
        announcePresence(claimId)
          .then(presence => { refreshSeconds.current = presence.refresh_seconds || DEFAULT_REFRESH_S; setViewers(presence.viewers); })
          .catch(() => undefined);
      } else {
        load();
      }
      timer = window.setTimeout(beat, refreshSeconds.current * 1000);
    };
    const backAgain = () => { if (!document.hidden) { active(); window.clearTimeout(timer); beat(); } };
    document.addEventListener('visibilitychange', backAgain);
    beat();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      events.forEach(name => window.removeEventListener(name, active));
      document.removeEventListener('visibilitychange', backAgain);
      if (announce) void leavePresence(claimId).catch(() => undefined);
    };
  }, [claimId, announce, load]);

  // A reconnect clears this session's presence on the server: say we are here again.
  useEffect(() => {
    if (status === 'live' && claimId && announce) announcePresence(claimId).then(p => setViewers(p.viewers)).catch(() => undefined);
  }, [status, claimId, announce]);

  return viewers;
}
