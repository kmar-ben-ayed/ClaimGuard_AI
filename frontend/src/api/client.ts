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
  else sessionStorage.removeItem(AUTH_TOKEN_KEY);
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
