import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from auth.deps import ALL_ROLES, REVIEWER_OR_ADMIN, require_role
from db.models import User, UserRole
from db.session import get_db

from api_app.schemas import (
    ClaimRequest,
    ClaimsBatchRequest,
    CsvIngestRequest,
    ExplanationRequest,
    FhirIngestRequest,
    FhirValidateRequest,
    ReviewDecisionRequest,
    ReviewOpenedRequest,
    TextIngestRequest,
)
from api_app.services import BACKEND_ROOT
from rule_engine.generator import (
    generate_missing_specs,
    verify as verify_rule_generation,
    write_specs,
)
from rule_engine.implementation_schema import SpecificationError
from rule_engine.engine_core import config as load_rules_config, reload_generated_rules


v1_router = APIRouter(prefix="/api/v1")
legacy_router = APIRouter()

ALLOWED_CONFIG_FILES = {"rules.json", "policies.json", "diagnoses.json", "providers.json", "services.json"}
RULESET_CONTENT_FILES = (
    "rules.json",
    "policies.json",
    "providers.json",
    "services.json",
    "diagnoses.json",
    "implementation_specs.json",
)

# The config documents live in backend/rules/. Kept as a module constant so the
# config routes and the cross-file validator read the same directory.
RULES_DIR = BACKEND_ROOT / "rules"

def _service(request: Request, name: str) -> Any:
    return getattr(request.app.state, name)


def _load_rules_data(filename: str, overrides: dict[str, Any] | None = None):
    """Load a config file from disk, return parsed data (list or dict)."""
    if overrides and filename in overrides:
        return overrides[filename]
    path = RULES_DIR / filename
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _load_ruleset_snapshot(request: Request) -> dict[str, Any]:
    store = _service(request, "ingestion_service").store
    load_snapshot = getattr(store, "get_active_ruleset_snapshot", None)
    if load_snapshot is not None:
        return load_snapshot()
    return {
        filename.removesuffix(".json"): _load_rules_data(filename)
        for filename in RULESET_CONTENT_FILES
    }


def _refresh_runtime_config(
    request: Request,
    *,
    rules_changed: bool = False,
    snapshot: dict[str, Any] | None = None,
) -> None:
    """Make successful Admin Panel saves visible to the running API process."""
    rules_config = (
        {name: snapshot[name] for name in ("rules", "policies", "services")}
        if snapshot is not None
        else load_rules_config(RULES_DIR.parent)
    )
    request.app.state.claim_service.install_ruleset(rules_config)
    request.app.state.explanation_service.rules = {
        rule["rule_id"]: rule for rule in rules_config["rules"]
    }
    if rules_changed:
        reload_generated_rules()


def _validate_config(filename: str, data: Any, overrides: dict[str, Any] | None = None) -> list[str]:
    """
    Cross-file integrity checks.
    Returns a list of human-readable error strings (empty = all good).
    """
    errors: list[str] = []

    # ── Helpers to load reference sets ───────────────────────────────────────
    def svc_codes() -> set[str]:
        raw = _load_rules_data("services.json", overrides) or {}
        return set(raw.keys())

    def provider_ids() -> set[str]:
        raw = _load_rules_data("providers.json", overrides) or []
        return {p["provider_id"] for p in raw if isinstance(p, dict) and "provider_id" in p}

    def diagnosis_codes() -> set[str]:
        raw = _load_rules_data("diagnoses.json", overrides) or []
        return {d["code"] for d in raw if isinstance(d, dict) and "code" in d}

    def policy_ids() -> set[str]:
        raw = _load_rules_data("policies.json", overrides) or {}
        return set(raw.keys())

    # ── rules.json ────────────────────────────────────────────────────────────
    if filename == "rules.json":
        if not isinstance(data, list):
            errors.append("rules.json must be a JSON array.")
            return errors
        seen_ids: set[str] = set()
        for i, rule in enumerate(data):
            if not isinstance(rule, dict):
                errors.append(f"Rule #{i}: must be an object.")
                continue
            rid = rule.get("rule_id", "")
            if not isinstance(rid, str) or not re.fullmatch(r"R[0-9]{3,}", rid):
                errors.append(f"Rule #{i}: rule_id must be R followed by at least three digits.")
            elif rid in seen_ids:
                errors.append(f"Rule #{i}: duplicate rule_id '{rid}'.")
            else:
                seen_ids.add(rid)
            if not rule.get("title", "").strip():
                errors.append(f"Rule '{rid}': title is required.")
            for field in ("logic", "corrective_action", "source"):
                if not isinstance(rule.get(field), str) or not rule[field].strip():
                    errors.append(f"Rule '{rid}': {field} is required.")
            if rule.get("severity") not in ("low", "medium", "high"):
                errors.append(f"Rule '{rid}': severity must be low / medium / high (got {rule.get('severity')!r}).")
            if not rule.get("version", "").strip():
                errors.append(f"Rule '{rid}': version is required.")

    # ── policies.json ─────────────────────────────────────────────────────────
    elif filename == "policies.json":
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
            if not isinstance(policy.get("submission_window_days"), (int, float)) or policy.get("submission_window_days", 0) <= 0:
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
            code = dx.get("code", "")
            if not code:
                errors.append(f"Diagnosis #{i}: missing code.")
            elif code in seen_codes:
                errors.append(f"Diagnosis #{i}: duplicate code '{code}'.")
            else:
                seen_codes.add(code)
            if not dx.get("display", "").strip():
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
            pid = prov.get("provider_id", "")
            if not pid:
                errors.append(f"Provider #{i}: missing provider_id.")
            elif pid in seen_pids:
                errors.append(f"Provider #{i}: duplicate provider_id '{pid}'.")
            else:
                seen_pids.add(pid)
            if not prov.get("display", "").strip():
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
            if not svc.get("description", "").strip():
                errors.append(f"Service '{code}': description is required.")
            bp = svc.get("base_price")
            mp = svc.get("max_price")
            mq = svc.get("max_quantity")
            if not isinstance(bp, (int, float)) or bp < 0:
                errors.append(f"Service '{code}': base_price must be a non-negative number.")
            if not isinstance(mp, (int, float)) or mp < 0:
                errors.append(f"Service '{code}': max_price must be a non-negative number.")
            if isinstance(bp, (int, float)) and isinstance(mp, (int, float)) and mp < bp:
                errors.append(f"Service '{code}': max_price ({mp}) must be >= base_price ({bp}).")
            if not isinstance(mq, int) or mq < 1:
                errors.append(f"Service '{code}': max_quantity must be a positive integer.")

    return errors


@v1_router.get("/config/{filename}", tags=["config"], dependencies=[Depends(require_role(*ALL_ROLES))])
def get_config(filename: str, request: Request):
    if filename not in ALLOWED_CONFIG_FILES:
        raise HTTPException(status_code=400, detail="Invalid config file")
    store = _service(request, "ingestion_service").store
    load_snapshot = getattr(store, "get_active_ruleset_snapshot", None)
    if load_snapshot is not None:
        config_data = load_snapshot().get(filename.removesuffix(".json"))
        if config_data is None:
            raise HTTPException(status_code=404, detail="Config file not found in active ruleset")
        return config_data
    file_path = RULES_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return json.loads(file_path.read_text(encoding="utf-8"))

@v1_router.post("/config/{filename}", tags=["config"], dependencies=[Depends(require_role(UserRole.admin))])
async def save_config(
    filename: str,
    request: Request,
    user: User = Depends(require_role(UserRole.admin)),
):
    if filename not in ALLOWED_CONFIG_FILES:
        raise HTTPException(status_code=400, detail="Invalid config file")
    data = await request.json()

    snapshot = _load_ruleset_snapshot(request)
    overrides = {
        f"{name}.json": value for name, value in snapshot.items()
    }
    overrides[filename] = data
    errors = _validate_config(filename, data, overrides)
    # Provider and service edits can invalidate references from existing policies.
    if filename in {"providers.json", "services.json"}:
        policies = overrides.get("policies.json")
        errors.extend(_validate_config("policies.json", policies, overrides))
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})

    generated_specs = None
    if filename == "rules.json":
        try:
            generated_specs = generate_missing_specs(data)
            verify_rule_generation(data, generated_specs)
            write_specs(generated_specs)
        except (SpecificationError, SystemExit) as exc:
            message = str(exc) or "Rule generation failed."
            raise HTTPException(
                status_code=422,
                detail={"errors": [f"Rule generation failed: {message}"]},
            ) from exc

    updated_snapshot = deepcopy(snapshot)
    updated_snapshot[filename.removesuffix(".json")] = data
    if generated_specs is not None:
        updated_snapshot["implementation_specs"] = generated_specs
    store = _service(request, "ingestion_service").store
    activate_ruleset = getattr(store, "activate_ruleset", None)
    if activate_ruleset is not None:
        version = activate_ruleset(
            updated_snapshot,
            created_by=user.id,
            note=f"Admin panel update: {filename}",
        )
        _refresh_runtime_config(
            request,
            rules_changed=filename == "rules.json",
            snapshot=updated_snapshot,
        )
        return {
            "status": "ok",
            "message": f"{filename} saved as an immutable PostgreSQL ruleset version.",
            "ruleset_id": version["id"],
            "ruleset_hash": version["content_hash"],
        }

    file_path = RULES_DIR / filename
    temporary_path = file_path.with_suffix(f"{file_path.suffix}.tmp")
    temporary_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary_path.replace(file_path)
    _refresh_runtime_config(
        request,
        rules_changed=filename == "rules.json",
        snapshot=updated_snapshot,
    )
    response = {"status": "ok", "message": f"{filename} saved successfully."}
    if filename == "rules.json":
        response["generation"] = {
            "status": "verified",
            "message": "Rule catalog saved and deterministic implementations verified.",
        }
    return response


@v1_router.get("/health", tags=["system"])
def health(request: Request) -> dict[str, str]:
    return {"status": "ok", "service": "claimguard-api", "version": request.app.version}


@v1_router.get("/datasets/{split}", tags=["datasets"], dependencies=[Depends(require_role(*ALL_ROLES))])
def get_dataset(split: str, request: Request, limit: int | None = Query(default=None, ge=1, le=500)):
    return _service(request, "dataset_service").get_dataset(split, limit)


@v1_router.get("/claims", tags=["claims"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def get_ingested_claims(request: Request, limit: int | None = Query(default=None, ge=1)):
    return _service(request, "ingestion_service").store.latest(limit)


@v1_router.get("/claims/{claim_id}", tags=["claims"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def get_ingested_claim(claim_id: str, request: Request):
    return _service(request, "ingestion_service").store.claim(claim_id)


@v1_router.get("/runs", tags=["ingestion"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def get_ingestion_runs(request: Request):
    return {"runs": _service(request, "ingestion_service").store.runs()}


@v1_router.post("/claims/evaluate", tags=["claims"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def evaluate_claim(payload: ClaimRequest, request: Request):
    return _service(request, "claim_service").evaluate(payload.claim)


@v1_router.post("/claims/evaluate/batch", tags=["claims"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def evaluate_claims(payload: ClaimsBatchRequest, request: Request):
    return {"evaluations": _service(request, "claim_service").evaluate_many(payload.claims)}


@v1_router.post("/ingest/jsonl", tags=["ingestion"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def ingest_jsonl(payload: TextIngestRequest, request: Request):
    return _service(request, "ingestion_service").ingest_jsonl(payload.text)


@v1_router.post("/ingest/csv", tags=["ingestion"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def ingest_csv(payload: CsvIngestRequest, request: Request):
    return _service(request, "ingestion_service").ingest_csv(payload.files)


@v1_router.post("/ingest/fhir", tags=["ingestion"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def ingest_fhir(payload: FhirIngestRequest, request: Request):
    return _service(request, "ingestion_service").ingest_fhir(payload.text, payload.sidecar_split)


@v1_router.post("/fhir/validate", tags=["fhir"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def validate_fhir(payload: FhirValidateRequest, request: Request):
    text = payload.text if payload.text is not None else json.dumps(payload.bundle)
    return _service(request, "ingestion_service").validate_fhir(text)


@v1_router.post("/fhir/export", tags=["fhir"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def export_fhir(payload: ClaimRequest, request: Request):
    return _service(request, "ingestion_service").export_fhir(payload.claim)


@v1_router.post("/explanations", tags=["explanations"], dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def explain(payload: ExplanationRequest, request: Request):
    return _service(request, "explanation_service").explain(
        payload.claim, payload.rule_id, payload.provider
    )


@v1_router.post("/reviews", status_code=201, tags=["reviews"])
def record_review(
    payload: ReviewDecisionRequest,
    request: Request,
    user: User = Depends(require_role(*REVIEWER_OR_ADMIN)),
):
    decision = payload.model_dump(mode="python")
    decision["actor"] = str(user.id)

    return _service(request, "audit_service").record_review(decision)


@v1_router.get(
    "/reviews/reconcile",
    tags=["reviews"],
    dependencies=[Depends(require_role(UserRole.admin, UserRole.auditor))],
)
def reconcile_reviews(request: Request):
    return _service(request, "audit_service").reconcile_reviews()


@v1_router.post("/reviews/opened", status_code=201, tags=["reviews"])
def record_review_opened(
    payload: ReviewOpenedRequest,
    request: Request,
    user: User = Depends(require_role(*REVIEWER_OR_ADMIN)),
):
    visit = payload.model_dump(mode="python")
    visit["actor"] = str(user.id)
    return _service(request, "audit_service").record_review_open(visit)


@v1_router.get("/audit/events", tags=["audit"], dependencies=[Depends(require_role(*ALL_ROLES))])
def audit_events(
    request: Request,
    db: Session = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    response = _service(request, "audit_service").recent_events(limit, offset)
    actor_ids = set()
    for event in response["events"]:
        try:
            actor_ids.add(UUID(event["actor"]))
        except (TypeError, ValueError):
            continue
    if actor_ids:
        actors = db.execute(
            select(User.id, User.display_name, User.role).where(
                User.id.in_(actor_ids)
            )
        ).all()
        actor_names = {
            str(user_id): f"{display_name} ({role.value})"
            for user_id, display_name, role in actors
        }
        for event in response["events"]:
            event["actor_name"] = actor_names.get(event["actor"])
    else:
        for event in response["events"]:
            event["actor_name"] = None
    return response


@v1_router.get("/audit/export", tags=["audit"], dependencies=[Depends(require_role(*ALL_ROLES))])
def export_audit(request: Request):
    return _service(request, "audit_service").export_chain()


@v1_router.get("/audit/verify", tags=["audit"], dependencies=[Depends(require_role(*ALL_ROLES))])
def verify_audit(request: Request):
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


@legacy_router.get("/api/datasets/{split}", include_in_schema=False, dependencies=[Depends(require_role(*ALL_ROLES))])
def legacy_dataset(split: str, request: Request, limit: int | None = Query(default=None, ge=1, le=500)):
    return _service(request, "dataset_service").get_dataset(split, limit)


@legacy_router.get("/api/fhir/export/{split}/{claim_id}", include_in_schema=False, dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
def legacy_export_fhir(split: str, claim_id: str, request: Request):
    claim = _service(request, "dataset_service").get_stored_claim(split, claim_id)
    return _service(request, "ingestion_service").export_fhir(claim)


async def _legacy_text_body(request: Request) -> str:
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="Request body is required")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise HTTPException(status_code=400, detail="Request body must be UTF-8 text") from error


@legacy_router.post("/api/fhir/validate", include_in_schema=False, dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
async def legacy_validate_fhir(request: Request):
    return _service(request, "ingestion_service").validate_fhir(await _legacy_text_body(request))


@legacy_router.post("/api/fhir/ingest", include_in_schema=False, dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
async def legacy_ingest_fhir(request: Request, sidecar: str | None = None):
    return _service(request, "ingestion_service").ingest_fhir(await _legacy_text_body(request), sidecar)


@legacy_router.post("/api/fhir/export", include_in_schema=False, dependencies=[Depends(require_role(*REVIEWER_OR_ADMIN))])
async def legacy_export_fhir_post(request: Request):
    try:
        claim = json.loads(await _legacy_text_body(request))
    except json.JSONDecodeError as error:
        raise HTTPException(status_code=400, detail="Request body must contain valid JSON") from error
    return _service(request, "ingestion_service").export_fhir(claim)