import { ApiError, NETWORK_MESSAGE } from './client';

/* Turns whatever a request threw into one plain sentence a reviewer can act on. The browser's
   own network error ("Failed to fetch", "NetworkError when attempting to fetch resource",
   "Load failed") never reaches the screen as is. */

const SERVER_MESSAGE = 'The server ran into a problem. Try again in a moment.';

export function isAbort(cause: unknown): boolean {
  return cause instanceof DOMException && cause.name === 'AbortError';
}

export function isNetworkError(cause: unknown): boolean {
  return (cause instanceof ApiError && cause.status === 0)
    || cause instanceof TypeError
    || (cause instanceof Error && /failed to fetch|networkerror|load failed|network request failed/i.test(cause.message));
}

export function friendlyError(cause: unknown, fallback: string): string {
  if (isNetworkError(cause)) return NETWORK_MESSAGE;
  if (cause instanceof ApiError) {
    if (cause.status >= 500) return SERVER_MESSAGE;
    if (cause.status === 404) return fallback;
    return cause.message || fallback;
  }
  return fallback;
}
