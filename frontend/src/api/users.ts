// Account management (administrators only). Passwords go to the server once and are never read back.
import { apiFetch } from './client';

export type Role = 'auditor' | 'reviewer' | 'administrator';

export interface User {
  user_id: string;
  email: string;
  display_name: string;
  role: Role;
  active: boolean;
  created_at: string;
  updated_at: string;
}

export const ROLE_LABELS: Record<Role, string> = {
  auditor: 'Auditor (read only)',
  reviewer: 'Reviewer',
  administrator: 'Administrator',
};

export const MIN_PASSWORD_LENGTH = 12;

export function listUsers(): Promise<User[]> {
  return apiFetch<{ users: User[] }>('/api/v1/users').then(r => r.users);
}

export function createUser(user: { email: string; display_name: string; role: Role; password: string }): Promise<User> {
  return apiFetch<User>('/api/v1/users', { method: 'POST', body: JSON.stringify(user) });
}

export function updateUser(userId: string, changes: { display_name?: string; role?: Role; active?: boolean }): Promise<User> {
  return apiFetch<User>(`/api/v1/users/${userId}`, { method: 'PATCH', body: JSON.stringify(changes) });
}

export function resetPassword(userId: string, password: string): Promise<{ status: string; user: User }> {
  return apiFetch(`/api/v1/users/${userId}/password`, { method: 'POST', body: JSON.stringify({ password }) });
}
