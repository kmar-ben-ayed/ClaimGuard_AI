// The header's live-updates indicator: Live, Reconnecting, or Paused while the database is out
// (docs/REALTIME.md). Pages keep polling whenever it is not Live, so this is information, not a
// warning that anything is lost.

import { useRealtime, type RealtimeStatus } from '../hooks/useRealtime';
import '../styles/live-status.css';

const NO_TOPICS: string[] = [];
const LABEL: Record<RealtimeStatus, string> = {
  live: 'Live',
  connecting: 'Reconnecting',
  paused: 'Paused',
  offline: 'Offline',
};
const TITLE: Record<RealtimeStatus, string> = {
  live: 'Live updates are on: pages change as others work.',
  connecting: 'Reconnecting to live updates. Pages refresh on their own meanwhile.',
  paused: 'Live updates are paused while the database is unavailable. Pages refresh on their own meanwhile.',
  offline: 'Live updates are off. Pages refresh on their own.',
};

export default function LiveStatus() {
  const status = useRealtime(NO_TOPICS, () => undefined);
  return (
    <span className={`live-status is-${status}`} role="status" aria-live="polite" title={TITLE[status]}>
      <span className="live-status-dot" aria-hidden="true" />
      {LABEL[status]}
      {status === 'paused' && <span className="live-status-why">database outage</span>}
    </span>
  );
}
