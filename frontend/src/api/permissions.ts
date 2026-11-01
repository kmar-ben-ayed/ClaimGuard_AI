// What each role may do, mirroring the server's checks (security plan Phase 5). The server
// decides; this only keeps the app from offering actions it would refuse. A backend test
// (tests/security/test_p5_permissions.py) reads the JSON between the markers below and checks
// it against the API itself, so the two cannot drift apart.

export type Role = 'auditor' | 'reviewer' | 'administrator';

/* permissions:begin */
export const PERMISSIONS = {
  "read": ["auditor", "reviewer", "administrator"],
  "review": ["reviewer", "administrator"],
  "administer": ["administrator"]
} as const;
/* permissions:end */

export type Permission = keyof typeof PERMISSIONS;

/** The permission each workspace page needs (pages not listed need only "read"). */
export const PAGE_PERMISSION: Partial<Record<string, Permission>> = {
  ingest: 'review',
  admin: 'administer',
};

/** In plain words, for the Users screen and for refusals. */
export const ROLE_SUMMARY: Record<Role, string[]> = {
  auditor: [
    'Reads every claim, finding, document and the audit trail.',
    'Cannot change anything: no decisions, uploads or settings.',
  ],
  reviewer: [
    'Everything an auditor can do.',
    'Uploads claims and documents, records findings and decisions, requests information, edits claims with a justification.',
    'Cannot change rules, reference data or accounts.',
  ],
  administrator: [
    'Everything a reviewer can do.',
    'Changes rules, reference data and accounts, invites people, and deletes claims.',
  ],
};

export function currentRole(): Role | null {
  try {
    const role = sessionStorage.getItem('claimguard-role');
    return role === 'auditor' || role === 'reviewer' || role === 'administrator' ? role : null;
  } catch {
    return null;
  }
}

export function can(permission: Permission, role: Role | null = currentRole()): boolean {
  return role !== null && (PERMISSIONS[permission] as readonly string[]).includes(role);
}

export function canOpenPage(page: string, role: Role | null = currentRole()): boolean {
  return can(PAGE_PERMISSION[page] ?? 'read', role);
}
