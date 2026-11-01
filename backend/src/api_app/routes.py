import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path as PathParam, Query, Request

from api_app.schemas import (
    ClaimDecisionRequest,
    ClaimRequest,
    ClaimsBatchRequest,
    CsvIngestRequest,
    DocumentUploadRequest,
    EvidenceRequest,
    ExplanationRequest,
    FhirIngestRequest,
    FhirValidateRequest,
    ReviewDecisionRequest,
    WorkflowDecisionRequest,
    InformationRequestCreate,
    PhysicianResponseCreate,
    ClaimOverrideRequest,
    TextIngestRequest,
)
from api_app.security import SESSION_COOKIE, acting_admin, bearer_token, csrf_token, principal_from_request, require_admin, require_audit_reader, require_role
from api_app.services import ApiProblem, DATASET_SPLITS, load_claim_file
from audit.logger import AuditWriteError
from db.connection import DatabaseUnavailable
from rule_authoring.service import AuthoringSettings
from rule_engine.engine_core import with_current_confidence


v1_router = APIRouter(prefix="/api/v1")
legacy_router = APIRouter()

ALLOWED_CONFIG_FILES = {"rules.json", "policies.json", "diagnoses.json", "providers.json", "services.json"}

# rules.json can be read here, but rules are created, changed and switched off
# through /api/v1/rules, which drafts and checks an implementation first.
READ_ONLY_CONFIG_FILES = {"rules.json"}

# Identifiers in a URL path never contain control characters. PostgreSQL text cannot hold a
# NUL byte, so without this a NUL reached the store and came back as a misleading 503.
NO_CONTROL_CHARACTERS = r"^[^\x00-\x1f\x7f]+$"


def _service(request: Request, name: str) -> Any:
    return getattr(request.app.state, name)


def _current_confidence(request: Request, payload: Any) -> Any:
    """A response holding stored rule results, with each result's confidence as its rule has it
    today (rule_engine.engine_core.with_current_confidence). The stored data is not changed."""
    if not isinstance(payload, dict):
        return payload
    try:
        rules_config = request.app.state.claim_service.rules_config
    except DatabaseUnavailable:
        # Started during a PostgreSQL outage, so today's rules are unknown: show the
        # confidence recorded with each result, and say so.
        return {**payload, "confidence_source": "stored"}
    refreshed = dict(payload)
    if isinstance(payload.get("evaluations"), dict):
        refreshed["evaluations"] = {claim_id: with_current_confidence(results, rules_config)
                                    for claim_id, results in payload["evaluations"].items()}
    for key in ("evaluation", "latest_evaluation"):
        if isinstance(payload.get(key), list):
            refreshed[key] = with_current_confidence(payload[key], rules_config)
    return refreshed


def _rules_dir(request: Request) -> Path:
    """The config documents live in <backend root>/rules of this app instance."""
    return request.app.state.backend_root / "rules"


def _load_rules_data(rules_dir: Path, filename: str, overrides: dict[str, Any] | None = None):
    """Load a config file from disk, return parsed data (list or dict)."""
    if overrides and filename in overrides:
        return overrides[filename]
    path = rules_dir / filename
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_config(
    rules_dir: Path,
    filename: str,
    data: Any,
    overrides: dict[str, Any] | None = None,
) -> list[str]:
    """
    Cross-file integrity checks.
    Returns a list of human-readable error strings (empty = all good).
    """
    errors: list[str] = []

    # Every rule reads these files: saving one empty would make every claim fail its checks.
    if isinstance(data, (dict, list)) and not data:
        errors.append(f"{filename} must not be empty: the rules depend on its entries.")
        return errors

    def text(value: Any) -> str:
        """A field's text, or "" when it is missing or not a string (so a wrong type is a 422, not a 500)."""
        return value.strip() if isinstance(value, str) else ""

    # ── Helpers to load reference sets ───────────────────────────────────────
    def svc_codes() -> set[str]:
        raw = _load_rules_data(rules_dir, "services.json", overrides) or {}
        return set(raw.keys())

    def provider_ids() -> set[str]:
        raw = _load_rules_data(rules_dir, "providers.json", overrides) or []
        return {p["provider_id"] for p in raw if isinstance(p, dict) and isinstance(p.get("provider_id"), str)}

    def diagnosis_codes() -> set[str]:
        raw = _load_rules_data(rules_dir, "diagnoses.json", overrides) or []
        return {d["code"] for d in raw if isinstance(d, dict) and isinstance(d.get("code"), str)}

    def policy_ids() -> set[str]:
        raw = _load_rules_data(rules_dir, "policies.json", overrides) or {}
        return set(raw.keys())

    # ── policies.json ─────────────────────────────────────────────────────────
    if filename == "policies.json":
        if not isinstance(data, dict):
            errors.append("policies.json must be a JSON object keyed by policy_id.")
            return errors
        known_svcs = svc_codes()
        known_provs = provider_ids()
        for pid, policy in data.items():
            if not isinstance(policy, dict):
                errors.append(f"Policy '{pid}': must be an object.")
                continue
            if policy.get("policy_id") != pid:
                errors.append(f"Policy '{pid}': policy_id must match the object key.")
            for field in ("policy_id", "version", "payer_id", "currency"):
                if not isinstance(policy.get(field), str) or not policy[field].strip():
                    errors.append(f"Policy '{pid}': {field} is required.")
            for field in ("allowed_providers", "auth_required_services"):
                if not isinstance(policy.get(field), list) or not all(isinstance(value, str) and value.strip() for value in policy.get(field, [])):
                    errors.append(f"Policy '{pid}': {field} must be a list of non-empty strings.")
            for field in ("required_documents", "max_unit_price", "max_quantity_per_line"):
                if not isinstance(policy.get(field), dict):
                    errors.append(f"Policy '{pid}': {field} must be an object.")
            if isinstance(policy.get("required_documents"), dict):
                for svc, doc in policy["required_documents"].items():
                    if not isinstance(doc, str) or not doc.strip():
                        errors.append(f"Policy '{pid}': required_documents['{svc}'] must be a non-empty string.")
            for field in ("max_unit_price", "max_quantity_per_line"):
                if isinstance(policy.get(field), dict):
                    for svc, value in policy[field].items():
                        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                            errors.append(f"Policy '{pid}': {field}['{svc}'] must be a positive number.")
            # Allowed providers must exist
            for prov in policy.get("allowed_providers", []):
                if prov and prov not in known_provs:
                    errors.append(f"Policy '{pid}': provider '{prov}' not found in providers.json.")
            # Auth-required services must exist
            for svc in policy.get("auth_required_services", []):
                if svc and svc not in known_svcs:
                    errors.append(f"Policy '{pid}': auth_required_service '{svc}' not found in services.json.")
            # required_documents keys must be valid service codes
            for svc in policy.get("required_documents", {}).keys():
                if svc and svc not in known_svcs:
                    errors.append(f"Policy '{pid}': required_documents key '{svc}' not found in services.json.")
            # max_unit_price keys must be valid service codes
            for svc in policy.get("max_unit_price", {}).keys():
                if svc and svc not in known_svcs:
                    errors.append(f"Policy '{pid}': max_unit_price key '{svc}' not found in services.json.")
            # max_quantity_per_line keys must be valid service codes
            for svc in policy.get("max_quantity_per_line", {}).keys():
                if svc and svc not in known_svcs:
                    errors.append(f"Policy '{pid}': max_quantity_per_line key '{svc}' not found in services.json.")
            # Currency must be non-empty
            # Submission window must be positive
            window = policy.get("submission_window_days")
            if not isinstance(window, (int, float)) or isinstance(window, bool) or window <= 0:
                errors.append(f"Policy '{pid}': submission_window_days must be a positive number.")

    # ── diagnoses.json ────────────────────────────────────────────────────────
    elif filename == "diagnoses.json":
        if not isinstance(data, list):
            errors.append("diagnoses.json must be a JSON array.")
            return errors
        seen_codes: set[str] = set()
        for i, dx in enumerate(data):
            if not isinstance(dx, dict):
                errors.append(f"Diagnosis #{i}: must be an object.")
                continue
            code = text(dx.get("code"))
            if not code:
                errors.append(f"Diagnosis #{i}: missing code.")
            elif code in seen_codes:
                errors.append(f"Diagnosis #{i}: duplicate code '{code}'.")
            else:
                seen_codes.add(code)
            if not text(dx.get("display")):
                errors.append(f"Diagnosis '{code}': display description is required.")

    # ── providers.json ────────────────────────────────────────────────────────
    elif filename == "providers.json":
        if not isinstance(data, list):
            errors.append("providers.json must be a JSON array.")
            return errors
        seen_pids: set[str] = set()
        for i, prov in enumerate(data):
            if not isinstance(prov, dict):
                errors.append(f"Provider #{i}: must be an object.")
                continue
            pid = text(prov.get("provider_id"))
            if not pid:
                errors.append(f"Provider #{i}: missing provider_id.")
            elif pid in seen_pids:
                errors.append(f"Provider #{i}: duplicate provider_id '{pid}'.")
            else:
                seen_pids.add(pid)
            if not text(prov.get("display")):
                errors.append(f"Provider '{pid}': display name is required.")

    # ── services.json ─────────────────────────────────────────────────────────
    elif filename == "services.json":
        if not isinstance(data, dict):
            errors.append("services.json must be a JSON object keyed by service code.")
            return errors
        for code, svc in data.items():
            if not isinstance(svc, dict):
                errors.append(f"Service '{code}': must be an object.")
                continue
            if not text(svc.get("description")):
                errors.append(f"Service '{code}': description is required.")
            bp = svc.get("base_price")
            mp = svc.get("max_price")
            mq = svc.get("max_quantity")
            if not isinstance(bp, (int, float)) or isinstance(bp, bool) or bp < 0:
                errors.append(f"Service '{code}': base_price must be a non-negative number.")
            if not isinstance(mp, (int, float)) or isinstance(mp, bool) or mp < 0:
                errors.append(f"Service '{code}': max_price must be a non-negative number.")
            if isinstance(bp, (int, float)) and isinstance(mp, (int, float)) and mp < bp:
                errors.append(f"Service '{code}': max_price ({mp}) must be >= base_price ({bp}).")
            if not isinstance(mq, int) or isinstance(mq, bool) or mq < 1:
                errors.append(f"Service '{code}': max_quantity must be a positive integer.")

    return errors


@v1_router.get("/config/{filename}", tags=["config"])
def get_config(filename: str, request: Request):
    if filename not in ALLOWED_CONFIG_FILES:
        raise HTTPException(status_code=400, detail="Invalid config file")
    file_path = _rules_dir(request) / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return json.loads(file_path.read_text(encoding="utf-8"))

def _audit_admin_change(request: Request, event_type: str, subject: str, actor: str, payload: dict[str, Any]) -> None:
    """Record an admin change before it is applied: a change the audit log cannot record is refused."""
    try:
        request.app.state.audit_service.logger.log(event_type, subject, actor, payload)
    except AuditWriteError as error:
        raise ApiProblem(503, "audit_unavailable", "The audit log could not record this change, so it was not made.") from error


def _entry_ids(filename: str, data: Any) -> dict[str, str]:
    """Each reference entry's id mapped to a hash of its content, to name what a save changed."""
    if isinstance(data, dict):
        items = data.items()
    elif isinstance(data, list):
        key = "provider_id" if filename == "providers.json" else "code"
        items = ((str(entry.get(key)) if isinstance(entry, dict) else str(index), entry) for index, entry in enumerate(data))
    else:
        return {}
    return {str(entry_id): hashlib.sha256(json.dumps(entry, sort_keys=True).encode("utf-8")).hexdigest()
            for entry_id, entry in items}


def _config_change_summary(filename: str, before: Any, after: Any) -> dict[str, Any]:
    old, new = _entry_ids(filename, before), _entry_ids(filename, after)
    limit = 50  # ids are reference codes; a bulk import is summarised by its counts
    return {
        "file": filename,
        "entries_before": len(old),
        "entries_after": len(new),
        "added": sorted(set(new) - set(old))[:limit],
        "removed": sorted(set(old) - set(new))[:limit],
        "changed": sorted(entry for entry in set(old) & set(new) if old[entry] != new[entry])[:limit],
        "sha256_after": hashlib.sha256(json.dumps(after, sort_keys=True).encode("utf-8")).hexdigest(),
    }


@v1_router.post("/config/{filename}", tags=["config"], dependencies=[Depends(require_admin)])
async def save_config(filename: str, request: Request, actor: str = Depends(acting_admin)):
    if filename not in ALLOWED_CONFIG_FILES:
        raise HTTPException(status_code=400, detail="Invalid config file")
    if filename in READ_ONLY_CONFIG_FILES:
        raise HTTPException(
            status_code=409,
            detail={"errors": ["Rules are managed through /api/v1/rules, which checks an implementation before it runs."]},
        )
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise HTTPException(status_code=422, detail={"errors": ["The request body must be valid JSON."]}) from error
    rules_dir = _rules_dir(request)

    errors = _validate_config(rules_dir, filename, data, {filename: data})
    # Provider and service edits can invalidate references from existing policies.
    if filename in {"providers.json", "services.json"}:
        policies = _load_rules_data(rules_dir, "policies.json")
        errors.extend(_validate_config(rules_dir, "policies.json", policies, {filename: data}))
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})

    file_path = rules_dir / filename
    before = _load_rules_data(rules_dir, filename)
    _audit_admin_change(request, "reference_data_saved", f"config:{filename}", actor,
                        _config_change_summary(filename, before, data))
    temporary_path = file_path.with_suffix(f"{file_path.suffix}.tmp")
    temporary_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary_path.replace(file_path)
    request.app.state.reload_rules()
    return {"status": "ok", "message": f"{filename} saved successfully."}


@v1_router.get("/health", tags=["system"])
def health(request: Request) -> dict[str, str]:
    return {"status": "ok", "service": "claimguard-api", "version": request.app.version}


@v1_router.get("/support", tags=["system"])
def support_contact(request: Request):
    """Who to contact for help, for the Help menu: the technical contact the server is configured
    with (CLAIMGUARD_TECH_CONTACT_EMAIL, the same address rule drafts are escalated to), or null."""
    require_role(request, "auditor", "reviewer", "administrator")
    authoring = getattr(request.app.state, "rule_authoring", None)
    settings = authoring.settings if authoring is not None else AuthoringSettings.from_environment()
    return {"contact_email": settings.technical_contact or None}


@v1_router.get("/auth/me", tags=["authentication"])
def authenticated_principal(request: Request):
    """Who is signed in. For an account session, also the account's own details;
    a server-configured access token has no account, so "account" is null."""
    principal = require_role(request, "auditor", "reviewer", "administrator")
    token = bearer_token(request)
    user_store = getattr(request.app.state, "user_store", None)
    user = user_store.user_for_session(token) if token and user_store is not None else None
    account = {**user, "session_expires_at": user_store.session_expiry(token)} if user is not None else None
    # The web app reads the CSRF token from here after a reload (its session cookie is HttpOnly).
    cookie = request.cookies.get(SESSION_COOKIE)
    return {"actor": principal.actor, "role": principal.role, "account": account,
            **({"csrf_token": csrf_token(cookie)} if cookie and not request.headers.get("Authorization") else {})}


@v1_router.get("/datasets/{split}", tags=["datasets"])
def get_dataset(split: str, request: Request, limit: int | None = Query(default=None, ge=1, le=500)):
    return _service(request, "dataset_service").get_dataset(split, limit)


@v1_router.get("/quality/{split}", tags=["datasets"])
def get_quality(split: str, request: Request):
    return _service(request, "dataset_service").quality(split)


@v1_router.get("/claims", tags=["claims"])
def get_ingested_claims(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = Query(default=None, max_length=20, pattern=r"^[0-9]+$"),
):
    """One page of stored claims; next_cursor asks for the following page (null on the last)."""
    return _current_confidence(request, _service(request, "ingestion_service").store.latest(limit, cursor))


@v1_router.get("/claims/{claim_id}", tags=["claims"])
def get_ingested_claim(claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "ingestion_service").store.claim(claim_id))


@v1_router.get("/runs", tags=["ingestion"])
def get_ingestion_runs(request: Request):
    return {"runs": _service(request, "ingestion_service").store.runs()}


@v1_router.post("/claims/evaluate", tags=["claims"])
def evaluate_claim(payload: ClaimRequest, request: Request):
    return _service(request, "claim_service").evaluate(payload.claim)


@v1_router.post("/claims/evaluate/batch", tags=["claims"])
def evaluate_claims(payload: ClaimsBatchRequest, request: Request):
    return {"evaluations": _service(request, "claim_service").evaluate_many(payload.claims)}


@v1_router.post("/ingest/jsonl", tags=["ingestion"])
def ingest_jsonl(payload: TextIngestRequest, request: Request):
    return _service(request, "ingestion_service").ingest_jsonl(payload.text, _uploader(request))


@v1_router.post("/ingest/csv", tags=["ingestion"])
def ingest_csv(payload: CsvIngestRequest, request: Request):
    return _service(request, "ingestion_service").ingest_csv(payload.files, _uploader(request))


@v1_router.post("/ingest/fhir", tags=["ingestion"])
def ingest_fhir(payload: FhirIngestRequest, request: Request):
    return _service(request, "ingestion_service").ingest_fhir(payload.text, payload.sidecar_split, _uploader(request))


@v1_router.post("/fhir/validate", tags=["fhir"])
def validate_fhir(payload: FhirValidateRequest, request: Request):
    text = payload.text if payload.text is not None else json.dumps(payload.bundle)
    return _service(request, "ingestion_service").validate_fhir(text)


@v1_router.post("/fhir/export", tags=["fhir"])
def export_fhir(payload: ClaimRequest, request: Request):
    return _service(request, "ingestion_service").export_fhir(payload.claim)


@v1_router.delete("/claims/{claim_id}", tags=["claims"], dependencies=[Depends(require_admin)])
def delete_claim(claim_id: str, request: Request, actor: str = Depends(acting_admin)):
    ingestion = _service(request, "ingestion_service")
    try:
        ingestion.store.claim(claim_id)
    except ApiProblem as error:
        if error.status_code == 404:
            raise HTTPException(status_code=404, detail="Claim not found") from error
        raise
    # The claim's business data goes; its audit history stays, with this deletion on the end of it.
    _audit_admin_change(request, "claim_deleted", claim_id, actor, {"deleted_from": "ingested_claims"})
    if not ingestion.delete_claim(claim_id):
        raise HTTPException(status_code=404, detail="Claim not found")
    return {"status": "deleted", "claim_id": claim_id}


def _server_claim(request: Request, claim: dict[str, Any]) -> dict[str, Any]:
    """The claim as the server holds it (security plan P4.4). An explanation or evidence search
    about a stored claim is about that claim as stored, or as a reviewer has since edited it,
    never about a copy the client sends: it is recorded in the audit log under that claim's ID.
    A claim that is not stored anywhere (an unsaved one) is used as sent."""
    claim_id = claim.get("claim_id")
    if not isinstance(claim_id, str) or not claim_id:
        return claim
    record = _service(request, "review_workflow_service").store.get(claim_id)
    if "modified_claim" in record:
        return record["modified_claim"]
    try:
        return _service(request, "ingestion_service").store.claim(claim_id)["claim"]
    except ApiProblem as error:
        if error.status_code != 404:
            raise
    backend_root = _service(request, "ingestion_service").backend_root
    development = load_claim_file(backend_root / "data" / "development" / "claims.jsonl")
    return next((item for item in development if item.get("claim_id") == claim_id), claim)


@v1_router.post("/explanations", tags=["explanations"])
def explain(payload: ExplanationRequest, request: Request):
    return _service(request, "explanation_service").explain(
        _server_claim(request, payload.claim), payload.rule_id, payload.provider
    )


@v1_router.post("/reviews", status_code=201, tags=["reviews"])
def record_review(payload: ReviewDecisionRequest, request: Request):
    decision = payload.model_dump(mode="json")
    decision["actor"] = _review_actor(request)
    decision["created_at"] = datetime.now(timezone.utc)
    recorded = _service(request, "audit_service").record_review(decision)
    # Counted for learning only once the audit log holds it (docs/LEARNING.md); never fails the review.
    learning = getattr(request.app.state, "learning", None)
    if learning is not None:
        learning.record_review(decision, recorded["audit_index"])
    return recorded


@v1_router.post("/claims/{claim_id}/decision", status_code=201, tags=["reviews"])
def record_claim_decision(
    payload: ClaimDecisionRequest,
    request: Request,
    claim_id: str = PathParam(min_length=1, max_length=128, pattern=NO_CONTROL_CHARACTERS),
):
    decision = payload.model_dump(mode="json")
    decision["actor"] = _review_actor(request)
    decision["created_at"] = datetime.now(timezone.utc)
    return _service(request, "audit_service").record_claim_decision(claim_id, decision)


def _review_actor(request: Request) -> str:
    """The reviewer (or administrator) making a review decision, from their sign-in."""
    return require_role(request, "reviewer", "administrator").actor


def _uploader(request: Request) -> str:
    """Who uploaded claims, for the audit log: a signed-in reviewer or administrator. Only the
    tests' compatibility mode lets an anonymous upload through, recorded as "anonymous"."""
    if getattr(request.app.state, "compatibility_mode", False) and principal_from_request(request) is None:
        return "anonymous"
    return _review_actor(request)


@v1_router.get("/claims/{claim_id}/workflow", tags=["reviews"])
def claim_workflow(claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "review_workflow_service").state(claim_id))


@v1_router.get("/review-workflows", tags=["reviews"])
def review_workflows(request: Request):
    ingestion = _service(request, "ingestion_service")
    try:
        dataset = ingestion.store.latest()
    except ApiProblem as error:
        if error.status_code != 404:
            raise
        dataset = _service(request, "dataset_service").get_dataset("development")
    active_rule_ids = {rule.get("rule_id") for rule in request.app.state.claim_service.rules_config.get("rules", []) if rule.get("status") == "active"}
    seen: set[str] = set()
    claims = []
    for claim in dataset.get("claims", []):
        claim_id = claim.get("claim_id")
        if not claim_id or claim_id in seen:
            continue
        seen.add(claim_id)
        record = _service(request, "review_workflow_service").store.get(claim_id)
        latest_results = record.get("latest_evaluation", dataset.get("evaluations", {}).get(claim_id, []))
        results = [item for item in latest_results if not active_rule_ids or item.get("rule_id") in active_rule_ids]
        rule_result = "FAILED" if any(item.get("status") == "FAIL" for item in results) else "UNABLE_TO_ASSESS" if any(item.get("status") in {"UNABLE_TO_ASSESS", "NOT_IMPLEMENTED"} for item in results) else "PASSED"
        claims.append({"claim_id": claim_id, "workflow_state": record["workflow_state"], "rule_result": rule_result})
    counts = {state: sum(item["workflow_state"] == state for item in claims) for state in _service(request, "review_workflow_service").store.STATES}
    return {"claims": claims, "counts": counts, "total": len(claims)}


@v1_router.post("/claims/{claim_id}/workflow/decision", tags=["reviews"])
def claim_workflow_decision(payload: WorkflowDecisionRequest, claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "review_workflow_service").decide(claim_id, payload.decision, _review_actor(request), payload.reason, payload.notes))


@v1_router.post("/claims/{claim_id}/workflow/undo-approval", tags=["reviews"])
def undo_claim_workflow_approval(claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "review_workflow_service").undo_approval(claim_id, _review_actor(request)))


@v1_router.post("/claims/{claim_id}/workflow/submission-check", tags=["reviews"])
def claim_submission_check(claim_id: str, request: Request):
    """Run before a claim is submitted or exported: 409 approval_stale when its approval no longer holds."""
    return _service(request, "review_workflow_service").submission_check(claim_id, _review_actor(request))


@v1_router.post("/claims/{claim_id}/workflow/undo", tags=["reviews"])
def undo_claim_workflow_action(claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "review_workflow_service").undo_last_action(claim_id, _review_actor(request)))


@v1_router.post("/claims/{claim_id}/information-requests", status_code=201, tags=["reviews"])
def create_information_request(payload: InformationRequestCreate, claim_id: str, request: Request):
    data = payload.model_dump()
    data["request_id"] = __import__("uuid").uuid4().hex
    return _current_confidence(request, _service(request, "review_workflow_service").request_information(claim_id, _review_actor(request), data))


@v1_router.post("/claims/{claim_id}/physician-responses", status_code=201, tags=["reviews"])
def receive_physician_response(payload: PhysicianResponseCreate, claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "review_workflow_service").receive_response(claim_id, _review_actor(request), payload.model_dump()))


@v1_router.post("/claims/{claim_id}/overrides", tags=["reviews"])
def override_claim(payload: ClaimOverrideRequest, claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "review_workflow_service").override(claim_id, _review_actor(request), payload.claim, payload.justification))


@v1_router.post("/claims/{claim_id}/revalidate", tags=["reviews"])
def revalidate_claim(payload: ClaimRequest, claim_id: str, request: Request):
    return _current_confidence(request, _service(request, "review_workflow_service").revalidate(claim_id, _review_actor(request), payload.claim))


def _evidence_actor(request: Request) -> str:
    """The reviewer (or administrator) uploading, deleting or searching evidence, from their sign-in."""
    return require_role(request, "reviewer", "administrator").actor


@v1_router.post("/claims/evidence", tags=["evidence"])
def search_evidence(payload: EvidenceRequest, request: Request):
    actor = _evidence_actor(request)
    return _service(request, "evidence_service").search(_server_claim(request, payload.claim), payload.rule_id, actor)


@v1_router.post("/claims/{claim_id}/documents", status_code=201, tags=["evidence"])
def upload_document(
    payload: DocumentUploadRequest,
    request: Request,
    claim_id: str = PathParam(min_length=1, max_length=128, pattern=NO_CONTROL_CHARACTERS),
):
    actor = _evidence_actor(request)
    return _service(request, "evidence_service").upload(
        claim_id, payload.attachment_id, payload.filename, payload.content_base64, actor
    )


@v1_router.get("/claims/{claim_id}/documents", tags=["evidence"])
def list_documents(request: Request, claim_id: str = PathParam(min_length=1, max_length=128, pattern=NO_CONTROL_CHARACTERS)):
    return _service(request, "evidence_service").list_documents(claim_id)


@v1_router.delete("/claims/{claim_id}/documents/{document_id}", tags=["evidence"])
def delete_document(
    request: Request,
    claim_id: str = PathParam(min_length=1, max_length=128, pattern=NO_CONTROL_CHARACTERS),
    document_id: str = PathParam(min_length=1, max_length=64, pattern=NO_CONTROL_CHARACTERS),
):
    actor = _evidence_actor(request)
    return _service(request, "evidence_service").delete(claim_id, document_id, actor)


@v1_router.get("/audit/events", tags=["audit"])
def audit_events(request: Request, limit: int = Query(default=100, ge=1, le=500),
                 after: int | None = Query(default=None, ge=-1), _reader: str = Depends(require_audit_reader)):
    # `after`: only events with a higher index (the Audit Trail page's live tail fetches with it).
    return _service(request, "audit_service").recent_events(limit, after)


@v1_router.get("/audit/verify", tags=["audit"])
def verify_audit(request: Request, _reader: str = Depends(require_audit_reader)):
    return _service(request, "audit_service").verify()


@legacy_router.get("/", include_in_schema=False)
@legacy_router.get("/api", include_in_schema=False)
def legacy_index() -> dict[str, Any]:
    return {
        "name": "ClaimGuard AI backend API",
        "status": "ok",
        "health": "/api/health",
        "datasets": [
            "/api/datasets/development",
            "/api/datasets/validation",
            "/api/datasets/stress",
        ],
    }


@legacy_router.get("/health", include_in_schema=False)
@legacy_router.get("/api/health", include_in_schema=False)
def legacy_health():
    return {"status": "ok", "engine": "backend.rule_engine"}


@legacy_router.get("/v1/models", include_in_schema=False)
def legacy_models():
    return {"object": "list", "data": []}


@legacy_router.get("/api/datasets/{split}", include_in_schema=False)
def legacy_dataset(split: str, request: Request, limit: int | None = Query(default=None, ge=1, le=500)):
    return _service(request, "dataset_service").get_dataset(split, limit)


@legacy_router.get("/api/fhir/export/{split}/{claim_id}", include_in_schema=False)
def legacy_export_fhir(split: str, claim_id: str, request: Request):
    if split not in DATASET_SPLITS:
        raise HTTPException(status_code=404, detail="Claim not found")
    backend_root = _service(request, "ingestion_service").backend_root
    claims = load_claim_file(backend_root / "data" / split / "claims.jsonl")
    claim = next((row for row in claims if row.get("claim_id") == claim_id), None)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    return _service(request, "ingestion_service").export_fhir(claim)


async def _legacy_text_body(request: Request) -> str:
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="Request body is required")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise HTTPException(status_code=400, detail="Request body must be UTF-8 text") from error


@legacy_router.post("/api/fhir/validate", include_in_schema=False)
async def legacy_validate_fhir(request: Request):
    return _service(request, "ingestion_service").validate_fhir(await _legacy_text_body(request))


@legacy_router.post("/api/fhir/ingest", include_in_schema=False)
async def legacy_ingest_fhir(request: Request, sidecar: str | None = None):
    return _service(request, "ingestion_service").ingest_fhir(await _legacy_text_body(request), sidecar, _uploader(request))


@legacy_router.post("/api/fhir/export", include_in_schema=False)
async def legacy_export_fhir_post(request: Request):
    try:
        claim = json.loads(await _legacy_text_body(request))
    except json.JSONDecodeError as error:
        raise HTTPException(status_code=400, detail="Request body must contain valid JSON") from error
    return _service(request, "ingestion_service").export_fhir(claim)
