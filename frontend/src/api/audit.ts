import { apiFetch } from './client';

export interface BackendAuditEvent {
  index: number;
  timestamp: string;
  event_type: string;
  claim_id?: string | null;
  actor: string;
  payload: Record<string, unknown>;
  entry_hash: string;
}

export interface AuditEventsResponse {
  total_count: number;
  events: BackendAuditEvent[];
}

export interface AuditVerificationResponse {
  status: 'verified' | 'invalid' | 'unavailable';
  valid: boolean | null;
  chain_valid: boolean | null;
  first_broken_index: number | null;
}

function auditHeaders(): HeadersInit {
  const reviewerToken = sessionStorage.getItem('claimguard-reviewer-token');
  return reviewerToken ? { 'X-Reviewer-Token': reviewerToken } : {};
}

export function getAuditEvents(limit = 500, signal?: AbortSignal): Promise<AuditEventsResponse> {
  return apiFetch<AuditEventsResponse>(`/api/v1/audit/events?limit=${limit}`, { signal, headers: auditHeaders() });
}

export function verifyAudit(signal?: AbortSignal): Promise<AuditVerificationResponse> {
  return apiFetch<unknown>('/api/v1/audit/verify', { signal, headers: auditHeaders() }).then(result => {
    if (!result || typeof result !== 'object') throw new Error('Unusable audit verification response');
    const value = result as Partial<AuditVerificationResponse>;
    const validStatus = value.status === 'verified' || value.status === 'invalid' || value.status === 'unavailable';
    const validIndex = value.first_broken_index === null || (Number.isInteger(value.first_broken_index) && Number(value.first_broken_index) >= 0);
    const validFlags = (value.valid === true || value.valid === false || value.valid === null)
      && (value.chain_valid === true || value.chain_valid === false || value.chain_valid === null);
    if (!validStatus || !validIndex || !validFlags) throw new Error('Unusable audit verification response');
    if (value.status === 'verified' && (value.valid !== true || value.chain_valid !== true)) throw new Error('Inconsistent audit verification response');
    if (value.status === 'invalid' && value.valid !== false) throw new Error('Inconsistent audit verification response');
    if (value.status === 'unavailable' && value.valid !== null) throw new Error('Inconsistent audit verification response');
    return value as AuditVerificationResponse;
  });
}

/** One line describing an audit event for people, e.g. "Review action: confirm issue on R004". */
export function describeAuditEvent(event: BackendAuditEvent): string {
  const action = typeof event.payload.action === 'string' ? event.payload.action.replaceAll('_', ' ') : '';
  const rule = typeof event.payload.rule_id === 'string' ? event.payload.rule_id : '';
  if (event.event_type === 'human_decision') return `Review action: ${action || 'decision recorded'}${rule ? ` on ${rule}` : ''}`;
  if (event.event_type === 'ai_decision') return `AI explanation drafted${rule ? ` for ${rule}` : ''}`;
  if (event.event_type === 'evidence_retrieval') return `Evidence searched${rule ? ` for ${rule}` : ''}`;
  if (event.event_type === 'evidence_document_added') return 'Supporting document added';
  if (event.event_type === 'evidence_document_removed') return 'Supporting document removed';
  const kind = event.event_type.replaceAll('_', ' ');
  return kind.charAt(0).toUpperCase() + kind.slice(1);
}
