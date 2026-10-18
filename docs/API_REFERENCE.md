# API Reference (`/api/v1`)

Errors always have the shape `{"error": "...", "code": "..."}`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness + version |
| GET | `/datasets/{split}?limit=` | Evaluate a built-in split (`development`, `validation`, `stress`), no audit write |
| GET | `/claims?limit=` | Accumulated ingested claims + evaluations |
| GET | `/claims/{claim_id}` | One ingested claim + its findings |
| POST | `/claims/evaluate` | Evaluate one claim `{claim}` (audited) |
| POST | `/claims/evaluate/batch` | Evaluate 1-100 claims `{claims}` |
| POST | `/ingest/jsonl` | `{text}` |
| POST | `/ingest/csv` | `{files: {"claims.csv": "..."}}` |
| POST | `/ingest/fhir` | `{text, sidecar_split?}` |
| POST | `/fhir/validate` | `{bundle}` or `{text}` |
| POST | `/fhir/export` | `{claim}` -> FHIR Bundle |
| POST | `/explanations` | `{claim, rule_id, provider: "mock"|"openai"}` |
| POST | `/claims/{claim_id}/documents` | Attach a PDF `{attachment_id, filename, content_base64}` (raw PDF up to 3 MB, 30 pages; 201, idempotent) |
| GET | `/claims/{claim_id}/documents` | Attached documents, metadata only |
| DELETE | `/claims/{claim_id}/documents/{document_id}` | Remove a document (audited) |
| POST | `/claims/evidence` | Supporting passages for a finding `{claim, rule_id}`, see [EVIDENCE_RAG.md](EVIDENCE_RAG.md) |
| POST | `/reviews` | Record human decision (201) |
| GET | `/review-workflows` | Unique claim counts and independent workflow/rule-result categories |
| GET | `/claims/{claim_id}/workflow` | Claim workflow state, request/response records, and review history |
| POST | `/claims/{claim_id}/workflow/decision` | Explicit `approve` or `reject` decision; rejection requires a reason |
| POST | `/claims/{claim_id}/information-requests` | Persist a request and move the claim to `WAITING_FOR_INFORMATION`; no delivery integration is configured |
| POST | `/claims/{claim_id}/overrides` | Persist a justified claim edit, rerun deterministic rules, and return the workflow to `PENDING_REVIEW` |
| POST | `/claims/{claim_id}/revalidate` | Rerun rules on the current claim and return it to pending review |
| POST | `/claims/{claim_id}/physician-responses` | Record an actually received response against the latest request and move the claim to `INFORMATION_RECEIVED`; sender is not externally authenticated |
| GET | `/audit/events?limit=` | Recent audit events (allow-listed fields) |
| GET | `/audit/verify` | `{valid, first_broken_index}` |
| GET | `/config/{file}` | Read a reference file (`rules.json`, `policies.json`, ...) |
| POST | `/config/{file}` | Save a reference file. **Admin token required**; `rules.json` is read-only here (409) |
| GET / POST | `/rules`, `/rules/drafts`, ... | Rule catalogue and rule authoring, see [RULE_ENGINE.md](RULE_ENGINE.md#4-api) |

Endpoints that change rules or reference data require the `X-Admin-Token` header (matching `CLAIMGUARD_ADMIN_TOKEN` on the server; if it is not set, they return 503). `X-Actor` names the admin in the audit log.

All reviewer writes (`/reviews`, claim decisions, information requests, overrides, revalidation, and response intake) require `X-Reviewer-Token`, which the server maps to an audit identity from `CLAIMGUARD_REVIEWER_TOKENS` (JSON object of token to reviewer name). The server supplies timestamps and previous state. With no mapping configured, reviewer writes are disabled. The five persisted workflow categories are `PENDING_REVIEW`, `READY_TO_SUBMIT`, `REJECTED`, `WAITING_FOR_INFORMATION`, and `INFORMATION_RECEIVED`, independently of rule evaluation. Information requests use `delivery_status=recorded_not_sent`: they are not sent to a physician. Response intake records text and optional sender reference only after a reviewer reports that a response actually arrived; it does not authenticate the physician. The reviewer must explicitly re-evaluate the claim after receipt. Attachment upload, physician authentication, outbound delivery, and reviewer notifications require external integration.

Review body: `claim_id, rule_id (R + digits), action (confirm_issue | dismiss_with_reason | request_information | mark_corrected_for_recheck), actor, reason, created_at, original_status`.

Common error codes: `invalid_claim` 422, `request_validation_error` 422, `body_too_large` 413, `claims_not_found` 404, `rule_not_found` 404, `rule_not_active` 404, `dataset_not_found` 404, `draft_in_progress` 409, `too_many_drafts` 429, `audit_unavailable` 503, `audit_integrity_error` 503, `invalid_document` 422, `document_too_large` 422, `document_not_found` 404, `evidence_unavailable` 503.

Legacy routes under `/api/*` (health, datasets, fhir validate/ingest/export) are kept for the first static UI.
