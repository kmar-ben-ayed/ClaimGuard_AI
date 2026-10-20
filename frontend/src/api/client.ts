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

export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');
export const AUTH_TOKEN_KEY = 'claimguard-auth-token';

export function setAuthToken(token: string): void {
  if (token.trim()) sessionStorage.setItem(AUTH_TOKEN_KEY, token.trim());
  else {
    sessionStorage.removeItem(AUTH_TOKEN_KEY);
    // Every way of signing out clears the token, so it also forgets a remembered sign-in.
    forgetSession();
  }
}

// "Remember me": the sign-in is also kept in localStorage, so it survives closing the
// browser. The server still ends the session after 8 hours, and signing out forgets it.
const REMEMBERED_SESSION_KEY = 'claimguard-remembered-session';

interface RememberedSession {
  token: string;
  actor: string;
  role: string;
}

export function rememberSession(session: RememberedSession): void {
  try {
    localStorage.setItem(REMEMBERED_SESSION_KEY, JSON.stringify(session));
  } catch {
    // Storage unavailable (private mode): the sign-in lasts for this tab only.
  }
}

export function forgetSession(): void {
  try {
    localStorage.removeItem(REMEMBERED_SESSION_KEY);
  } catch {
    // Nothing was stored.
  }
}

/** Copy a remembered sign-in into this tab when the tab has none. Returns whether it did. */
export function restoreRememberedSession(): boolean {
  try {
    if (sessionStorage.getItem('claimguard-demo-authenticated') === 'true') return false;
    const raw = localStorage.getItem(REMEMBERED_SESSION_KEY);
    if (!raw) return false;
    const session = JSON.parse(raw) as Partial<RememberedSession>;
    if (typeof session.token !== 'string' || typeof session.actor !== 'string' || typeof session.role !== 'string') {
      forgetSession();
      return false;
    }
    sessionStorage.setItem(AUTH_TOKEN_KEY, session.token);
    sessionStorage.setItem('claimguard-demo-authenticated', 'true');
    sessionStorage.setItem('claimguard-demo-actor', session.actor);
    sessionStorage.setItem('claimguard-role', session.role);
    return true;
  } catch {
    forgetSession();
    return false;
  }
}

export function getAuthToken(): string {
  return sessionStorage.getItem(AUTH_TOKEN_KEY) || '';
}

export async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const token = getAuthToken();
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...options,
    headers: {
      Accept: 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(options.body ? { 'Content-Type': 'application/json' } : {}),
      ...options.headers,
    },
  });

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
    throw new ApiError(message, response.status, code);
  }

  return payload as T;
}

export async function authenticate(token: string): Promise<{ actor: string; role: string }> {
  const response = await fetch(`${API_BASE_URL}/api/v1/auth/me`, {
    headers: { Accept: 'application/json', Authorization: `Bearer ${token.trim()}` },
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new ApiError(
      typeof payload?.error === 'string' ? payload.error : 'Authentication failed',
      response.status,
      typeof payload?.code === 'string' ? payload.code : undefined,
    );
  }
  return payload as { actor: string; role: string };
}

export interface Session {
  token: string;
  expires_at: string;
  actor: string;
  display_name: string;
  role: string;
}

/** Sign in with an account an administrator created. Returns a session token for this tab. */
export function login(email: string, password: string): Promise<Session> {
  return apiFetch<Session>('/api/v1/auth/login', {
    method: 'POST',
    body: JSON.stringify({ email: email.trim(), password }),
  });
}

/** Ends the server session; the caller clears the tab's token either way. */
export async function logout(): Promise<void> {
  if (!getAuthToken()) return;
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
  } | null;
}

export function getProfile(signal?: AbortSignal): Promise<Profile> {
  return apiFetch<Profile>('/api/v1/auth/me', { signal });
}
