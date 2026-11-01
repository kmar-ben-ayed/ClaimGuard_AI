import { apiFetch } from './client';
import type { Outcome } from './rules';

// Learning from reviewer overrides (docs/LEARNING.md). Everything here is ids, statuses,
// categories, field paths and counts: never a claim's values or anyone's free text.

export type ReasonCategory =
  | 'implementation_mismatch'
  | 'rule_too_strict'
  | 'missing_exception'
  | 'data_entry_error'
  | 'wrong_reference_data'
  | 'other';

export const REASON_CATEGORIES: Array<{ key: ReasonCategory; label: string; hint: string }> = [
  { key: 'implementation_mismatch', label: "The rule doesn't do what its text says", hint: 'The rule is redrafted from the same text.' },
  { key: 'rule_too_strict', label: 'The rule is stricter than the policy', hint: 'An administrator may change the rule text.' },
  { key: 'missing_exception', label: 'The policy allows an exception here', hint: 'An administrator may add it to the rule text.' },
  { key: 'data_entry_error', label: "The claim's data is wrong", hint: 'Fix the claim; the rule is fine.' },
  { key: 'wrong_reference_data', label: 'A provider, code or policy list is wrong', hint: 'Fix the reference data; the rule is fine.' },
  { key: 'other', label: 'Something else', hint: 'Counted, but never used to change a rule.' },
];

export const CATEGORY_LABEL = Object.fromEntries(REASON_CATEGORIES.map((item) => [item.key, item.label])) as Record<ReasonCategory, string>;

export interface Verdict {
  expected_status: Outcome;
  reason_category: ReasonCategory;
}

export type ProposalState = 'open' | 'drafting' | 'ready' | 'accepted' | 'rejected' | 'superseded';

export interface Proposal {
  proposal_id: string;
  rule_id: string;
  rule_version: string;
  kind: 'implementation' | 'policy';
  reason_category: ReasonCategory;
  status_given: string;
  expected_status: Outcome;
  support: number;
  reviewers: number;
  lower_bound: number;
  state: ProposalState;
  draft_id: string | null;
  decided_by: string | null;
  created_at: string;
  official: boolean;
  draft_summary: {
    draft_state: string;
    examples: number;
    examples_right: number | null;
    current_rule: { claims: number; different: number } | null;
    expected_results: { claims: number; agree: number; issue_f1: number | null } | null;
  } | null;
}

export interface FixPattern {
  status_before: string;
  paths: string[];
  fixed: number;
  approved: number;
  share_lower_bound: number | null;
}

export interface AgreementCounts {
  reviewed: number;
  confirmed: number;
  dismissed: number;
  agreement_lower_bound: number | null;
}

export interface RuleLearning {
  rule_id: string;
  title: string;
  official: boolean;
  reviewed: number;
  confirmed: number;
  dismissed: number;
  agreement_lower_bound: number | null;
  dismiss_categories: Partial<Record<ReasonCategory | 'unspecified', number>>;
  rule_problem: number;
  data_problem: number;
  /** Confirm and dismiss calls in the last recent_days days (every revision). */
  recent: { confirmed: number; dismissed: number };
  /** Reviewer agreement on each reviewed revision, oldest first. */
  versions: Array<AgreementCounts & { rule_version: string; first_reviewed: string; current: boolean }>;
}

export interface LearningStats {
  recent_days: number;
  /** Each reason category and the rule change it can propose (null: never changes a rule). */
  categories: Record<ReasonCategory, 'implementation' | 'policy' | null>;
  /** What each confirmed revision changed: agreement before (the disputed revision) and after. */
  improvements: Array<{ proposal_id: string; rule_id: string; before: AgreementCounts; after: AgreementCounts }>;
  settings: { min_support: number; min_reviewers: number; min_lower_bound: number; fix_min_sample: number };
  rules: RuleLearning[];
  proposal_states: Partial<Record<ProposalState, number>>;
  proposals: Array<Pick<Proposal, 'proposal_id' | 'rule_id' | 'kind' | 'reason_category' | 'state' | 'support' | 'reviewers' | 'lower_bound' | 'created_at'>>;
  top_fixes: Array<{ rule_id: string; paths: string[]; fixed: number; approved: number }>;
}

export type CopilotHint =
  | { kind: 'fix_pattern'; rule_id: string; paths: string[]; fixed: number; approved: number }
  | { kind: 'proposal'; proposal_id: string; rule_id: string; state: ProposalState; support: number; reviewers: number; reason_category: ReasonCategory }
  | { kind: 'lowest_agreement'; rule_id: string; reviewed: number; dismissed: number }
  | { kind: 'dismissal_pattern'; rule_id: string; reason_category: ReasonCategory; dismissed: number; reviewers: number }
  | { kind: 'review_first'; claim_ids: string[] };

export function getFixPatterns(ruleId: string, signal?: AbortSignal) {
  return apiFetch<{ rule_id: string; min_sample: number; patterns: FixPattern[] }>(
    `/api/v1/learning/fixes?rule_id=${encodeURIComponent(ruleId)}`, { signal });
}

export function getLearningStats(signal?: AbortSignal) {
  return apiFetch<LearningStats>('/api/v1/learning/stats', { signal });
}

export async function getProposals(signal?: AbortSignal): Promise<Proposal[]> {
  return (await apiFetch<{ proposals: Proposal[] }>('/api/v1/learning/proposals', { signal })).proposals;
}

export function rejectProposal(proposalId: string) {
  return apiFetch<Proposal>(`/api/v1/learning/proposals/${proposalId}/reject`, { method: 'POST' });
}

export function draftProposal(proposalId: string, logic?: string) {
  return apiFetch<Proposal>(`/api/v1/learning/proposals/${proposalId}/draft`, {
    method: 'POST',
    body: JSON.stringify(logic ? { logic } : {}),
  });
}

export async function getCopilotHints(page: string, ruleIds: string[] = [], signal?: AbortSignal): Promise<CopilotHint[]> {
  const rules = ruleIds.length ? `&rule_ids=${encodeURIComponent(ruleIds.slice(0, 30).join(','))}` : '';
  return (await apiFetch<{ hints: CopilotHint[] }>(`/api/v1/copilot/hints?page=${encodeURIComponent(page)}${rules}`, { signal })).hints;
}

// Analytics asks the rule list in System admin to open one rule (read once, then removed).
export const OPEN_RULE_KEY = 'claimguard-open-rule';

// The page tells Blobby which rules its findings are about (Claim review): ids only.
export const COPILOT_CONTEXT_EVENT = 'claimguard:copilot-context';

export function announceCopilotContext(ruleIds: string[]): void {
  window.dispatchEvent(new CustomEvent(COPILOT_CONTEXT_EVENT, { detail: { ruleIds } }));
}

/** "/lines/*\/authorization_id" as a reviewer reads it: "line authorization ID". */
export function describePath(path: string): string {
  const parts = path.split('/').filter((part) => part && part !== '*');
  return parts.map((part) => part.replaceAll('_', ' ').replace(/\bid\b/, 'ID')).join(' › ') || 'the claim';
}
