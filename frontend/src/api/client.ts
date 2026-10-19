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

export async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  headers.set('Accept', 'application/json');
  if (options.body && typeof options.body === 'string' && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const accessToken = sessionStorage.getItem('claimguard-access-token');
  if (accessToken) headers.set('Authorization', `Bearer ${accessToken}`);

  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...options,
    headers,
  });

  const contentType = response.headers.get('content-type') || '';
  const payload = contentType.includes('application/json') ? await response.json() : await response.text();

  if (!response.ok) {
    if (response.status === 401 && accessToken) {
      sessionStorage.removeItem('claimguard-access-token');
      window.dispatchEvent(new Event('claimguard:unauthorized'));
    }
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

export interface LoginResponse {
  access_token: string;
  token_type: 'bearer';
  expires_in: number;
}

export interface CurrentUser {
  id: string;
  display_name: string;
  email: string;
  role: 'admin' | 'reviewer' | 'auditor';
  created_at: string;
}

export function getCurrentUser(): Promise<CurrentUser> {
  return apiFetch<CurrentUser>('/api/v1/auth/me');
}

export async function login(email: string, password: string): Promise<void> {
  const body = new URLSearchParams({ username: email, password });
  const response = await apiFetch<LoginResponse>('/api/v1/auth/login', {
    method: 'POST',
    body,
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
  });
  sessionStorage.setItem('claimguard-access-token', response.access_token);
}

export async function acceptInvitation(
  token: string,
  displayName: string,
  password: string,
): Promise<void> {
  await apiFetch<{ status: 'accepted' }>('/api/v1/auth/invitations/accept', {
    method: 'POST',
    body: JSON.stringify({ token, display_name: displayName, password }),
  });
  sessionStorage.removeItem('claimguard-access-token');
}
