export class ApiError extends Error {
  status: number;
  code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

/** Shown whenever the browser cannot reach the API at all (server stopped, offline, blocked). */
export const NETWORK_MESSAGE = 'ClaimGuard cannot reach its server right now. Check that the app is running, then try again.';

/** fetch, with a failure to connect turned into an ApiError (status 0, code "network_unavailable")
 * so no screen ever shows the browser's raw "Failed to fetch". An abort passes through untouched. */
async function send(input: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init);
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === 'AbortError') throw cause;
    throw new ApiError(NETWORK_MESSAGE, 0, 'network_unavailable');
  }
}

export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');

// The session lives in an HttpOnly cookie the server sets at sign-in (security plan P4.2):
// no script on this page can read it, and no token is ever kept in Web Storage. Requests that
// change something carry the session's CSRF token, which the server hands out at sign-in and
// on /auth/me (asked on every page load); it and a break-glass access token
// (CLAIMGUARD_AUTH_TOKENS) are kept in memory only.
let csrf = '';
let breakGlassToken = '';

function csrfToken(): string {
  return csrf;
}

export function setCsrfToken(token: string | null | undefined): void {
  csrf = token || '';
}

export function setBreakGlassToken(token: string): void {
  breakGlassToken = token.trim();
}

/** Forget everything this tab knows about the sign-in (the server clears its cookie at sign-out). */
export function clearSession(): void {
  breakGlassToken = '';
  setCsrfToken(null);
  try {
    // claimguard-csrf: where builds before the in-memory CSRF token kept it.
    for (const key of ['claimguard-demo-authenticated', 'claimguard-demo-actor', 'claimguard-role', 'claimguard-csrf']) {
      sessionStorage.removeItem(key);
    }
  } catch {
    // Nothing was stored.
  }
}

/** Fired when the server answers 401: the session ended (expired, revoked, signed out elsewhere). */
export const SIGNED_OUT_EVENT = 'claimguard:signed-out';

export async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const method = (options.method || 'GET').toUpperCase();
  const csrf = method !== 'GET' && method !== 'HEAD' ? csrfToken() : '';
  const response = await send(`${API_BASE_URL}${path}`, {
    ...options,
    credentials: 'include',
    headers: {
      Accept: 'application/json',
      ...(breakGlassToken ? { Authorization: `Bearer ${breakGlassToken}` } : {}),
      ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
      ...(options.body ? { 'Content-Type': 'application/json' } : {}),
      ...options.headers,
    },
  });
  if (response.status === 401 && path !== '/api/v1/auth/login') {
    window.dispatchEvent(new Event(SIGNED_OUT_EVENT));
  }

  const contentType = response.headers.get('content-type') || '';
  const payload = contentType.includes('application/json') ? await response.json() : await response.text();

  if (!response.ok) {
    const message = typeof payload === 'object' && payload && 'error' in payload && 'details' in payload && payload.details
      ? typeof payload.details === 'object' && payload.details && 'errors' in payload.details && Array.isArray(payload.details.errors)
        ? payload.details.errors.join(' ')
        : String(payload.details)
      : typeof payload === 'object' && payload && 'error' in payload
      ? String(payload.error)
      : typeof payload === 'object' && payload && 'detail' in payload && typeof payload.detail === 'object' && payload.detail && 'errors' in payload.detail
        ? (Array.isArray(payload.detail.errors) ? payload.detail.errors.join(' ') : String(payload.detail.errors))
        : typeof payload === 'object' && payload && 'detail' in payload
          ? String(payload.detail)
          : `Request failed with status ${response.status}`;
    const code = typeof payload === 'object' && payload && 'code' in payload
      ? String(payload.code)
      : undefined;
    if (response.status === 403 && code !== 'csrf_failed') {
      const role = (() => { try { return sessionStorage.getItem('claimguard-role'); } catch { return null; } })();
      throw new ApiError(
        `Your role${role ? ` (${role})` : ''} cannot do this. Ask an administrator if you need it.`, 403, code);
    }
    if (response.status === 429) {
      throw new ApiError('Too many requests of this kind for now. Wait a little and try again.', 429, code);
    }
    throw new ApiError(message, response.status, code);
  }

  return payload as T;
}

/** Who this browser is signed in as: by its session cookie, or by a break-glass token. */
export async function authenticate(token?: string): Promise<{ actor: string; role: string; csrf_token?: string | null }> {
  const response = await send(`${API_BASE_URL}/api/v1/auth/me`, {
    credentials: 'include',
    headers: { Accept: 'application/json', ...(token?.trim() ? { Authorization: `Bearer ${token.trim()}` } : {}) },
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new ApiError(
      typeof payload?.error === 'string' ? payload.error : 'Authentication failed',
      response.status,
      typeof payload?.code === 'string' ? payload.code : undefined,
    );
  }
  return payload as { actor: string; role: string; csrf_token?: string | null };
}

export interface Session {
  expires_at: string;
  actor: string;
  display_name: string;
  role: string;
  csrf_token: string;
}

/** Sign in with an account an administrator created. The server sets the session cookie;
 * with `remember` it outlives closing the browser (until the session's 8 hours end). */
export async function login(email: string, password: string, remember = false, code?: string): Promise<Session> {
  const session = await apiFetch<Session>('/api/v1/auth/login', {
    method: 'POST',
    body: JSON.stringify({ email: email.trim(), password, remember, ...(code ? { code } : {}) }),
  });
  setCsrfToken(session.csrf_token);
  return session;
}

/** Ends the server session and clears its cookie; the caller clears the tab either way. */
export async function logout(): Promise<void> {
  try {
    await apiFetch('/api/v1/auth/logout', { method: 'POST' });
  } catch {
    // An expired or already-revoked session is signed out anyway.
  }
}

export interface Profile {
  actor: string;
  role: string;
  /** The signed-in account; null when the session uses a server-configured access token. */
  account: {
    user_id: string;
    email: string;
    display_name: string;
    role: string;
    active: boolean;
    created_at: string;
    updated_at: string;
    session_expires_at: string | null;
    two_step_enabled?: boolean;
  } | null;
}

export function getProfile(signal?: AbortSignal): Promise<Profile> {
  return apiFetch<Profile>('/api/v1/auth/me', { signal });
}

// Sign-in security on the Profile page (review E3): one's own sessions and two-step sign-in.
export interface SessionInfo {
  session_id: string;
  created_at: string;
  last_seen_at: string;
  expires_at: string;
  current: boolean;
}

export function listSessions(signal?: AbortSignal): Promise<{ sessions: SessionInfo[] }> {
  return apiFetch('/api/v1/auth/sessions', { signal });
}

/** Ends every session of this account, this browser's included. */
export function revokeAllSessions(): Promise<{ sessions: number }> {
  return apiFetch('/api/v1/auth/sessions/revoke-all', { method: 'POST' });
}

export function startTwoStep(): Promise<{ secret: string; otpauth_uri: string }> {
  return apiFetch('/api/v1/auth/two-step/start', { method: 'POST' });
}

export function confirmTwoStep(code: string): Promise<{ recovery_codes: string[] }> {
  return apiFetch('/api/v1/auth/two-step/confirm', { method: 'POST', body: JSON.stringify({ code }) });
}

export function disableTwoStep(code: string): Promise<{ status: string }> {
  return apiFetch('/api/v1/auth/two-step/disable', { method: 'POST', body: JSON.stringify({ code }) });
}
