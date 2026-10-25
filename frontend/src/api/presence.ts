import { apiFetch } from './client';

// Who has a claim open (docs/REALTIME.md, "Presence"). Advisory: it never blocks a decision; the
// server's workflow checks still decide (409 invalid_transition).

export interface Viewer {
  display_name: string;
  role: 'reviewer' | 'administrator';
  since: string;
  you: boolean;
}

export interface Presence {
  claim_id: string;
  viewers: Viewer[];
  refresh_seconds: number;
  ttl_seconds: number;
}

const path = (claimId: string) => `/api/v1/claims/${encodeURIComponent(claimId)}/presence`;

export function getPresence(claimId: string, signal?: AbortSignal): Promise<Presence> {
  return apiFetch<Presence>(path(claimId), { signal });
}

/** I have this claim open (sent again while the reviewer is active). */
export function announcePresence(claimId: string): Promise<Presence> {
  return apiFetch<Presence>(path(claimId), { method: 'PUT' });
}

/** I closed it. keepalive: still sent when the tab is closing. */
export function leavePresence(claimId: string): Promise<unknown> {
  return apiFetch<unknown>(path(claimId), { method: 'DELETE', keepalive: true });
}
