import { apiFetch } from './client';
import type { BackendClaim, RuleResult } from './claims';

export type WorkflowState = 'PENDING_REVIEW' | 'WAITING_FOR_INFORMATION' | 'INFORMATION_RECEIVED' | 'READY_TO_SUBMIT' | 'REJECTED';
export interface PhysicianResponseRecord {
  response: string;
  sender: string | null;
  created_at: string;
  intake_actor: string;
  intake_channel: 'reviewer_recorded' | string;
  request_id: string;
}
export interface WorkflowRecord {
  claim_id: string;
  workflow_state: WorkflowState;
  history: Array<Record<string, unknown>>;
  requests?: Array<Record<string, unknown>>;
  responses?: PhysicianResponseRecord[];
  latest_request?: Record<string, unknown>;
  modified_claim?: BackendClaim;
  latest_evaluation?: RuleResult[];
  rejection?: { reason: string; notes?: string; reviewer: string; created_at: string };
  /** What an approval covers, and whether the claim and the rules are still the ones approved. */
  approval?: { claim_sha256: string | null; rules_version: string | null; claim_unchanged?: boolean; rules_unchanged?: boolean };
}
export interface WorkflowOverview { claims: Array<{ claim_id: string; workflow_state: WorkflowState; rule_result: 'PASSED' | 'FAILED' | 'UNABLE_TO_ASSESS' }>; counts: Record<WorkflowState, number>; total: number; }

export function getWorkflow(claimId: string, signal?: AbortSignal): Promise<WorkflowRecord> {
  return apiFetch<WorkflowRecord>(`/api/v1/claims/${encodeURIComponent(claimId)}/workflow`, { signal });
}
export function getWorkflowOverview(signal?: AbortSignal): Promise<WorkflowOverview> {
  return apiFetch<WorkflowOverview>('/api/v1/review-workflows', { signal });
}
export function decideWorkflow(claimId: string, decision: 'approve' | 'reject', reason: string, notes = ''): Promise<WorkflowRecord> {
  return apiFetch<WorkflowRecord>(`/api/v1/claims/${encodeURIComponent(claimId)}/workflow/decision`, {
    method: 'POST', body: JSON.stringify({ decision, reason, notes }),
  });
}
export function undoWorkflowAction(claimId: string): Promise<WorkflowRecord> {
  return apiFetch<WorkflowRecord>(`/api/v1/claims/${encodeURIComponent(claimId)}/workflow/undo`, {
    method: 'POST', body: JSON.stringify({}),
  });
}
export function recordPhysicianResponse(claimId: string, response: string, senderReference?: string): Promise<WorkflowRecord> {
  return apiFetch<WorkflowRecord>(`/api/v1/claims/${encodeURIComponent(claimId)}/physician-responses`, {
    method: 'POST', body: JSON.stringify({ response, sender_reference: senderReference?.trim() || null }),
  });
}
export function requestInformation(claimId: string, payload: {
  physician_name: string; recipient_reference: string; message: string; reason: string; findings: string[]; due_date?: string;
}): Promise<WorkflowRecord> {
  return apiFetch<WorkflowRecord>(`/api/v1/claims/${encodeURIComponent(claimId)}/information-requests`, {
    method: 'POST', body: JSON.stringify(payload),
  });
}
export function applyClaimOverride(claimId: string, claim: BackendClaim, justification: string): Promise<WorkflowRecord & { modified_claim: BackendClaim; evaluation: RuleResult[] }> {
  return apiFetch<WorkflowRecord & { modified_claim: BackendClaim; evaluation: RuleResult[] }>(`/api/v1/claims/${encodeURIComponent(claimId)}/overrides`, {
    method: 'POST', body: JSON.stringify({ claim, justification }),
  });
}
export function revalidateClaim(claimId: string, claim: BackendClaim): Promise<WorkflowRecord & { modified_claim: BackendClaim; evaluation: RuleResult[] }> {
  return apiFetch<WorkflowRecord & { modified_claim: BackendClaim; evaluation: RuleResult[] }>(`/api/v1/claims/${encodeURIComponent(claimId)}/revalidate`, {
    method: 'POST', body: JSON.stringify({ claim }),
  });
}
