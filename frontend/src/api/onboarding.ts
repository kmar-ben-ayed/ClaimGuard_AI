import { apiFetch } from './client';

// Blobby's welcome tour (docs/ONBOARDING.md): the server remembers, per account, which tour
// version was last finished or skipped. The tour itself lives in components/BlobbyTour.tsx.

export interface OnboardingStatus {
  role: 'auditor' | 'reviewer' | 'administrator';
  last: { tour_version: number; outcome: 'completed' | 'skipped'; updated_at: string } | null;
}

export function getOnboarding(signal?: AbortSignal) {
  return apiFetch<OnboardingStatus>('/api/v1/me/onboarding', { signal });
}

export function recordOnboarding(tourVersion: number, outcome: 'completed' | 'skipped') {
  return apiFetch<OnboardingStatus>('/api/v1/me/onboarding', {
    method: 'POST',
    body: JSON.stringify({ tour_version: tourVersion, outcome }),
  });
}

// Anything (Blobby's bubble, the Profile page) can ask for the tour again.
export const START_TOUR_EVENT = 'claimguard:start-tour';

export function startTour(): void {
  window.dispatchEvent(new Event(START_TOUR_EVENT));
}
