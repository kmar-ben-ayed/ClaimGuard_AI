import { apiFetch } from './client';
import type { SentinelState } from '../components/Sentinel';

export type EvaluationStatus = 'PASS' | 'FAIL' | 'UNABLE_TO_ASSESS' | 'NOT_APPLICABLE' | 'NOT_IMPLEMENTED';

export interface BackendClaim {
  claim_id: string;
  invoice_number?: string | null;
  patient_id?: string;
  member_id?: string;
  provider_id?: string;
  payer_id?: string;
  policy_id?: string;
  diagnosis_code?: string | null;
  submission_date?: string;
  currency?: string;
  total_amount?: number;

  coverage?: {
    coverage_id?: string;
    status?: string | null;
    start_date?: string | null;
    end_date?: string | null;
  };
  lines?: Array<{
    line_id?: string;
    service_date?: string;
    service_code?: string | null;
    quantity?: number | null;
    unit_price?: number | null;
    net_amount?: number | null;
    authorization_id?: string | null;
  }>;
  [key: string]: unknown;
}

export type FhirPayload = Record<string, unknown>;

export interface RuleResult {
  rule_id: string;
  status: EvaluationStatus;
  severity?: string;
  requires_human_review?: boolean;
  [key: string]: unknown;
}

export interface DatasetResponse {
  dataset: string;
  name: string;
  claims: BackendClaim[];
  evaluations: Record<string, RuleResult[]>;
}

export interface IngestedClaimsResponse extends DatasetResponse {
  batch_id: string;
  authorization_warning?: string | null;
  /** Where the next page starts (null on the last page); total_count counts every stored claim. */
  next_cursor?: string | null;
  total_count?: number;
}

export interface IngestedClaimResponse {
  batch_id: string;
  claim: BackendClaim;
  evaluation: RuleResult[];
}

export interface ExplanationAssessment {
  confidence: number | null;
  confidence_kind: 'not_probabilistic' | 'uncalibrated' | 'calibrated';
  evidence_completeness: number | null;
  missing_paths?: string[];
  explanation_grounding: number | null;
  explanation_contradicts_status: boolean;
  explanation_source: 'llm' | 'skipped' | 'mock' | 'fallback';
  review_priority: number;
  escalate: boolean;
  escalation_reasons: string[];
}

export interface ExplanationResponse {
  explanation: string;
  cited_evidence_paths: string[];
  cited_rule_ids: string[];
  needs_human_review: boolean;
  recommendation: string;
  provider: string;
  fallback_used: boolean;
  assessment: ExplanationAssessment;
  /** The result explained, from the rules running now (it may differ from an older stored result). */
  finding?: { status: string; evidence: Array<{ path: string; value: unknown }> };
}

export type ReviewAction = 'confirm_issue' | 'dismiss_with_reason' | 'request_information' | 'mark_corrected_for_recheck';

export interface ReviewResponse {
  audit_index: number;
  entry_hash: string;
}

export interface ClaimRow {
  id: string;
  provider: string;
  member: string;
  dos: string;
  findings: number;
  status: 'review' | 'pass' | 'fail' | 'uncertain';
  sentinel: SentinelState;
  amount: string;
  rule: string;
  updated: string;
  /** Extended detail used by the cards view. */
  invoice?: string;
  diagnosis?: string;
  serviceCode?: string;
  policy?: string;
  payer?: string;
  currency?: string;
  lineCount?: number;
  passedRules?: number;
  totalRules?: number;
  humanReview?: boolean;
  severity?: string;
  ruleIds?: string[];
  /** Rules that failed or could not be assessed, with the engine's message. */
  findingDetails?: Array<{ id: string; status: EvaluationStatus; message: string }>;
  /** Rules with status FAIL only (UNABLE_TO_ASSESS not included). */
  failCount?: number;
}

export interface ReviewRule {
  id: string;
  name: string;
  status: EvaluationStatus;
  finding: string;
  evidence: ReviewEvidence[];
  evidencePaths: string[];
  observed?: string;
  expected?: string;
  aiExplanation: string;
  category: string;
}

export interface ReviewEvidence {
  path: string;
  value: unknown;
}

export async function getDataset(split = 'development', limit = 500, signal?: AbortSignal): Promise<DatasetResponse> {
  return apiFetch<DatasetResponse>(`/api/v1/datasets/${split}?limit=${limit}`, { signal });
}

/** Stored claims: the first `limit`, or every page when no limit is given (the API answers at most 500 per page). */
export async function getIngestedClaims(limit?: number, signal?: AbortSignal): Promise<IngestedClaimsResponse> {
  const pageSize = limit === undefined ? 500 : Math.min(limit, 500);
  let page = await apiFetch<IngestedClaimsResponse>(`/api/v1/claims?limit=${pageSize}`, { signal });
  const all: IngestedClaimsResponse = { ...page, claims: [...page.claims], evaluations: { ...page.evaluations } };
  while (limit === undefined && page.next_cursor) {
    page = await apiFetch<IngestedClaimsResponse>(
      `/api/v1/claims?limit=${pageSize}&cursor=${encodeURIComponent(page.next_cursor)}`, { signal });
    all.claims.push(...page.claims);
    Object.assign(all.evaluations, page.evaluations);
  }
  all.next_cursor = null;
  return all;
}

/** One page of stored claims (security plan P1.2): the list shows the first page at once and fetches the rest behind it. */
export async function getIngestedClaimsPage(limit: number, cursor: string | null, signal?: AbortSignal): Promise<IngestedClaimsResponse> {
  const after = cursor ? `&cursor=${encodeURIComponent(cursor)}` : '';
  return apiFetch<IngestedClaimsResponse>(`/api/v1/claims?limit=${Math.min(limit, 500)}${after}`, { signal });
}

export async function getIngestedClaim(claimId: string, signal?: AbortSignal): Promise<IngestedClaimResponse> {
  return apiFetch<IngestedClaimResponse>(`/api/v1/claims/${encodeURIComponent(claimId)}`, { signal });
}
/** Runs the active rules on a claim again. The run is recorded in the audit log. */
export async function reevaluateClaim(claim: BackendClaim, signal?: AbortSignal): Promise<RuleResult[]> {
  const evaluation = await apiFetch<{ results: RuleResult[] }>('/api/v1/claims/evaluate', {
    method: 'POST',
    body: JSON.stringify({ claim }),
    signal,
  });
  return evaluation.results;
}

export async function exportFhirPayload(claim: BackendClaim, signal?: AbortSignal): Promise<FhirPayload> {
  return apiFetch<FhirPayload>('/api/v1/fhir/export', {
    method: 'POST',
    body: JSON.stringify({ claim }),
    signal,
  });
}

export async function getExplanation(
  claim: BackendClaim,
  ruleId: string,
  provider: 'openai' | 'mock' = 'openai',
  signal?: AbortSignal,
): Promise<ExplanationResponse> {
  return apiFetch<ExplanationResponse>('/api/v1/explanations', {
    method: 'POST',
    body: JSON.stringify({ claim, rule_id: ruleId, provider }),
    signal,
  });
}

export async function postReview(
  claimId: string,
  ruleId: string,
  action: ReviewAction,
  reason: string,
  originalStatus: Exclude<EvaluationStatus, 'NOT_IMPLEMENTED'>,
  signal?: AbortSignal,
  // A dismissal's verdict: what the rule should have said and why (docs/LEARNING.md).
  verdict?: { expected_status: string; reason_category: string },
): Promise<ReviewResponse> {
  return apiFetch<ReviewResponse>('/api/v1/reviews', {
    method: 'POST',
    body: JSON.stringify({
      claim_id: claimId,
      rule_id: ruleId,
      action,
      reason,
      created_at: new Date().toISOString(),
      original_status: originalStatus,
      ...(verdict ?? {}),
    }),
    signal,
  });
}


function formatDate(value?: string): string {
  if (!value) return '—';
  const date = new Date(`${value}T00:00:00`);
  return Number.isNaN(date.getTime())
    ? value
    : new Intl.DateTimeFormat('en', { month: 'short', day: 'numeric', year: 'numeric' }).format(date);
}

function formatAmount(amount: number | undefined, currency = 'SAR'): string {
  if (amount === undefined) return '—';
  return new Intl.NumberFormat('en', { style: 'currency', currency, maximumFractionDigits: 2 }).format(amount);
}

function mapStatus(results: RuleResult[]): ClaimRow['status'] {
  if (results.some((result) => result.status === 'FAIL')) return 'fail';
  if (results.some((result) => result.status === 'UNABLE_TO_ASSESS')) return 'uncertain';
  if (results.some((result) => result.requires_human_review)) return 'review';
  return 'pass';
}

export function toClaimRow(claim: BackendClaim, results: RuleResult[] = []): ClaimRow {
  const status = mapStatus(results);
  const failedRules = results.filter((result) => result.status !== 'PASS' && result.status !== 'NOT_APPLICABLE');
  const evaluated = results.filter((result) => result.status !== 'NOT_IMPLEMENTED');
  const passed = results.filter((result) => result.status === 'PASS').length;
  const lines = Array.isArray(claim.lines) ? claim.lines : [];
  const severities = failedRules.map((result) => (result.severity || '').toLowerCase());
  const severity = severities.includes('critical') ? 'Critical'
    : severities.includes('high') ? 'High'
      : severities.includes('medium') ? 'Medium'
        : severities.length ? 'Low' : 'None';

  return {
    id: claim.claim_id,
    provider: claim.provider_id || 'Unknown provider',
    member: claim.member_id || (typeof claim.patient_id === 'string' ? claim.patient_id : 'Unknown member'),
    dos: formatDate(claim.lines?.[0]?.service_date),
    findings: failedRules.length,
    status,
    sentinel: status,
    amount: formatAmount(claim.total_amount, claim.currency),
    rule: failedRules.length ? failedRules.map((result) => result.rule_id).join(', ') : '—',
    updated: formatDate(claim.submission_date),
    invoice: claim.invoice_number || '—',
    diagnosis: claim.diagnosis_code || '—',
    serviceCode: lines[0]?.service_code || '—',
    policy: claim.policy_id || '—',
    payer: claim.payer_id || '—',
    currency: claim.currency || 'SAR',
    lineCount: lines.length,
    passedRules: passed,
    totalRules: evaluated.length,
    humanReview: results.some((result) => result.requires_human_review),
    severity,
    ruleIds: failedRules.map((result) => result.rule_id),
    findingDetails: failedRules.map((result) => ({
      id: result.rule_id,
      status: result.status,
      message: typeof result.explanation === 'string' ? result.explanation : '',
    })),
    failCount: results.filter((result) => result.status === 'FAIL').length,
  };
}

export function datasetToClaimRows(dataset: DatasetResponse): ClaimRow[] {
  return dataset.claims.map((claim) => toClaimRow(claim, dataset.evaluations[claim.claim_id]));
}

export function evaluationToReviewRules(results: RuleResult[] = []): ReviewRule[] {
  return results.map((result) => {
    const evidence = Array.isArray(result.evidence)
      ? (result.evidence as Array<{ path?: string; value?: unknown }>)
        .filter((item): item is { path: string; value?: unknown } => typeof item?.path === 'string' && item.path.length > 0)
        .map((item) => ({ path: item.path, value: item.value }))
      : [];
    const explanation = typeof result.explanation === 'string' ? result.explanation : 'No explanation was returned for this result.';
    return {
      id: result.rule_id,
      name: `Rule ${result.rule_id}`,
      status: result.status,
      finding: explanation,
      evidence,
      evidencePaths: evidence.map((item) => item.path),
      observed: evidence.length ? JSON.stringify(evidence[0].value) : undefined,
      expected: typeof result.corrective_action === 'string' && result.corrective_action ? result.corrective_action : undefined,
      aiExplanation: explanation,
      category: result.severity || 'Validation',
    };
  });
}
