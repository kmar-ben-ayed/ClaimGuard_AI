// Background jobs (docs/REALTIME.md, "Jobs"): uploads processed claim by claim, and explanations
// of every FAIL / UNABLE_TO_ASSESS finding. Progress arrives live on the `jobs` topic; these calls
// are what a page reloads from.

import { apiFetch } from './client';
import type { ExplanationResponse } from './claims';
import type { IngestionResponse } from './ingestion';

export type JobState = 'queued' | 'running' | 'succeeded' | 'failed';

export interface Job {
  job_id: string;
  kind: 'ingest' | 'explain';
  state: JobState;
  total: number;
  processed: number;
  accepted: number;
  rejected: number;
  explained_llm: number;
  explained_fallback: number;
  rejected_reasons: Record<string, number>;
  failure: string | null;
  failure_message: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  location: string;
  reused?: boolean;
  owner?: string;
  result?: IngestionResponse | null;
}

export const JOB_DONE = (state: JobState) => state === 'succeeded' || state === 'failed';

export type IngestJobBody =
  | { format: 'jsonl'; text: string }
  | { format: 'fhir'; text: string; sidecar_split?: string }
  | { format: 'csv'; files: Record<string, string> };

export function createIngestJob(body: IngestJobBody): Promise<Job> {
  return apiFetch<Job>('/api/v1/ingest/jobs', { method: 'POST', body: JSON.stringify(body) });
}

export function createExplainJob(claimIds: string[]): Promise<Job> {
  return apiFetch<Job>('/api/v1/explanations/jobs', { method: 'POST', body: JSON.stringify({ claim_ids: claimIds }) });
}

export function getJob(jobId: string, withResult = false, signal?: AbortSignal): Promise<Job> {
  return apiFetch<Job>(`/api/v1/jobs/${encodeURIComponent(jobId)}${withResult ? '?result=true' : ''}`, { signal });
}

export function listJobs(filter: { active?: boolean; kind?: Job['kind']; mine?: boolean } = {}, signal?: AbortSignal): Promise<Job[]> {
  const query = new URLSearchParams();
  if (filter.active) query.set('active', 'true');
  if (filter.kind) query.set('kind', filter.kind);
  if (filter.mine) query.set('mine', 'true');
  return apiFetch<{ jobs: Job[] }>(`/api/v1/jobs?${query}`, { signal }).then(response => response.jobs);
}

export interface StoredExplanation {
  rule_id: string;
  source: 'fallback' | 'llm';
  current: boolean;
  job_id: string | null;
  created_at: string;
  explanation: ExplanationResponse;
}

export function getClaimExplanations(claimId: string, signal?: AbortSignal): Promise<StoredExplanation[]> {
  return apiFetch<{ explanations: StoredExplanation[] }>(`/api/v1/claims/${encodeURIComponent(claimId)}/explanations`, { signal })
    .then(response => response.explanations);
}

export type ExplanationCounts = Record<string, { llm: number; fallback: number }>;

export function getExplanationSummary(claimIds: string[], signal?: AbortSignal): Promise<ExplanationCounts> {
  if (claimIds.length === 0) return Promise.resolve({});
  const query = new URLSearchParams({ claim_ids: claimIds.join(',') });
  return apiFetch<{ claims: ExplanationCounts }>(`/api/v1/explanations/summary?${query}`, { signal }).then(response => response.claims);
}
