// Account management (administrators only). Passwords go to the server once and are never read back.
import { apiFetch } from './client';

export type Role = 'auditor' | 'reviewer' | 'administrator';

export interface User {
  user_id: string;
  email: string;
  display_name: string;
  role: Role;
  active: boolean;
  /** Whether this person signs in with a second step (an authenticator code). */
  two_step_enabled?: boolean;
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

/** For a lost phone: removes the person's two-step sign-in and ends their sessions; they set it up again. */
export function resetTwoStep(userId: string): Promise<{ status: string }> {
  return apiFetch(`/api/v1/users/${userId}/two-step/reset`, { method: 'POST' });
}

// Email invitations: the invitee sets their own password from a one-time link, so no
// password passes through the administrator. Invitations grant reviewer or auditor only.
export type InvitableRole = 'reviewer' | 'auditor';

export interface Invitation {
  invitation_id: string;
  email: string;
  display_name: string;
  role: InvitableRole;
  status: 'pending' | 'accepted' | 'revoked' | 'expired';
  email_status: 'pending' | 'sent' | 'failed' | 'cancelled' | null;
  invited_by: string;
  created_at: string;
  expires_at: string;
}

export function listInvitations(): Promise<Invitation[]> {
  return apiFetch<{ invitations: Invitation[] }>('/api/v1/users/invitations').then(r => r.invitations);
}

export function createInvitation(invitation: { email: string; display_name: string; role: InvitableRole }): Promise<Invitation> {
  return apiFetch<Invitation>('/api/v1/users/invitations', { method: 'POST', body: JSON.stringify(invitation) });
}

export function resendInvitation(invitationId: string): Promise<Invitation> {
  return apiFetch<Invitation>(`/api/v1/users/invitations/${invitationId}/resend`, { method: 'POST' });
}

export function revokeInvitation(invitationId: string): Promise<Invitation> {
  return apiFetch<Invitation>(`/api/v1/users/invitations/${invitationId}/revoke`, { method: 'POST' });
}

export function acceptInvitation(token: string, display_name: string, password: string): Promise<{ status: string; email: string; role: Role }> {
  return apiFetch('/api/v1/auth/invitations/accept', { method: 'POST', body: JSON.stringify({ token, display_name, password }) });
}
