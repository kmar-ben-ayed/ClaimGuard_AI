import logging
from contextlib import asynccontextmanager
from pathlib import Path
import json
import os
from dotenv import load_dotenv

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api_app.routes import legacy_router, v1_router
from api_app.rule_routes import router as rule_router
from api_app.user_routes import auth_router, users_router
from api_app.accounts import LoginThrottle, UserStore
from api_app.invitations import InvitationOutboxWorker, InvitationService, send_invitation_emails
from api_app.read_cache import CachedEvidenceStore, CachedIngestionStore, CachedWorkflowStore, CacheRefresher
from api_app.security import configured_auth_tokens, Principal, principal_from_request
from rule_authoring.drafts import DraftStore
from rule_authoring.llm import AuthoringModels, models_from_environment
from rule_authoring.service import AuthoringError, AuthoringSettings, RuleAuthoringService
from api_app.services import (
    BACKEND_ROOT,
    ApiProblem,
    AuditService,
    ClaimService,
    DatasetService,
    ExplanationService,
    IngestionStore,
    IngestionService,
    ReviewWorkflowStore,
)
from audit.logger import AuditLogger
from audit.pg_store import PostgresAuditStore
from db.connection import RETRY_AFTER_SECONDS, DatabaseUnavailable, database, normalize_url
from db.connection import database_url as configured_database_url
from evidence_rag.service import EvidenceService
from evidence_rag.store import EvidenceStore
from rule_engine.engine_core import config as load_rules_config


MAX_REQUEST_BODY_BYTES = 5 * 1024 * 1024
logger = logging.getLogger(__name__)
READ_ONLY_METHODS = {"GET", "HEAD"}
AUDITOR_WRITE_PATHS = {"/api/v1/auth/logout"}


class RequestBodyTooLarge(Exception):
    pass


class MaxBodySizeMiddleware:
    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        if content_length:
            try:
                if int(content_length) > self.max_bytes:
                    response = JSONResponse(
                        {"error": "Request body exceeds the 5 MB limit", "code": "body_too_large"},
                        status_code=413,
                    )
                    await response(scope, receive, send)
                    return
            except ValueError:
                response = JSONResponse(
                    {"error": "Invalid Content-Length header", "code": "invalid_content_length"},
                    status_code=400,
                )
                await response(scope, receive, send)
                return

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise RequestBodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except RequestBodyTooLarge:
            response = JSONResponse(
                {"error": "Request body exceeds the 5 MB limit", "code": "body_too_large"},
                status_code=413,
            )
            await response(scope, receive, send)


def create_app(
    backend_root: Path = BACKEND_ROOT,
    audit_log_path: Path | None = None,
    authoring_models: AuthoringModels | None = None,
    authoring_settings: AuthoringSettings | None = None,
    load_models_from_environment: bool = True,
    auth_tokens: dict[str, Principal] | None = None,
    compatibility_mode: bool = False,
    database_url: str | None = None,
) -> FastAPI:
    """Build the API. Tests pass their own models and load_models_from_environment=False,
    so they never reach a real model endpoint.

    PostgreSQL (database_url, else DATABASE_URL) is required and holds every record. The
    folder of audit_log_path, when given, only holds this app's local read cache, so an
    app built in a temporary folder (as tests do) keeps its cache there.

    compatibility_mode=True is for tests only: it skips the sign-in check for anonymous
    calls. Identities still come only from Bearer tokens, so anything that records who
    acted needs one either way. It is never on unless asked for."""
    backend_root = Path(backend_root)
    load_dotenv(backend_root / ".env.local", override=False)
    load_dotenv(backend_root / ".env", override=False)
    local_folder = Path(audit_log_path).parent if audit_log_path is not None else backend_root / "outputs"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        url = normalize_url(database_url) if database_url else configured_database_url()  # refuses to start without it
        db = database(url).retain()
        app.state.backend_root = backend_root
        app.state.auth_tokens = configured_auth_tokens() if auth_tokens is None else auth_tokens
        app.state.compatibility_mode = compatibility_mode
        claim_schema = json.loads((backend_root / "schemas" / "claim.schema.json").read_text(encoding="utf-8"))
        catalogue = json.loads((backend_root / "rules" / "rules.json").read_text(encoding="utf-8"))

        require_checkpoint_default = "true" if audit_log_path is None else "false"
        require_checkpoint = os.getenv("CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT", require_checkpoint_default).strip().lower() in {"1", "true", "yes"}
        audit_logger = AuditLogger(PostgresAuditStore(db=db), require_checkpoint=require_checkpoint)
        app.state.audit_service = AuditService(None, audit_logger)

        def load_rules() -> dict:
            return load_rules_config(backend_root, url)

        try:
            rules_config = load_rules()
        except DatabaseUnavailable:
            # Started during an outage: cached claims and evidence stay readable; anything
            # that needs the rules answers 503 until PostgreSQL is back.
            logger.warning("PostgreSQL is unreachable at startup; starting read-only")
            rules_config = None
        claim_service = ClaimService(rules_config, claim_schema, audit_logger, rules_loader=load_rules)
        app.state.claim_service = claim_service
        app.state.dataset_service = DatasetService(claim_service, backend_root)

        cache_path = local_folder / "read_cache.sqlite3"
        ingestion_store = CachedIngestionStore(IngestionStore(url), IngestionStore(cache_path))
        workflow_store = CachedWorkflowStore(ReviewWorkflowStore(url), ReviewWorkflowStore(cache_path))
        evidence_store = CachedEvidenceStore(EvidenceStore(url), EvidenceStore(cache_path))
        cache_refresher = CacheRefresher([ingestion_store, workflow_store, evidence_store])
        cache_refresher.refresh_now()
        cache_refresher.start()

        from api_app.services import ReviewWorkflowService
        def lookup_workflow_claim(claim_id: str):
            try:
                return app.state.ingestion_service.store.claim(claim_id)
            except ApiProblem as error:
                if error.status_code != 404:
                    raise
            dataset = app.state.dataset_service.get_dataset("development")
            claim = next((item for item in dataset["claims"] if item.get("claim_id") == claim_id), None)
            if claim is None:
                raise ApiProblem(404, "claim_not_found", "Claim not found")
            return {"claim": claim, "evaluation": dataset["evaluations"].get(claim_id, [])}
        app.state.review_workflow_service = ReviewWorkflowService(
            workflow_store, audit_logger,
            lookup_workflow_claim,
            lambda claim, record_audit=True: app.state.claim_service.evaluate(claim, record_audit=record_audit)["results"],
        )
        app.state.ingestion_service = IngestionService(claim_service, backend_root, ingestion_store)
        app.state.explanation_service = ExplanationService(rules_config or {"rules": catalogue}, claim_service, audit_logger)
        app.state.evidence_service = EvidenceService(evidence_store, claim_service, audit_logger)
        app.state.login_throttle = LoginThrottle()
        app.state.user_store = UserStore(url)
        app.state.invitations = InvitationService(url, app.state.user_store, audit_logger)

        def reload_rules() -> None:
            """Make rule and reference-data changes visible without a restart."""
            fresh = load_rules()
            app.state.claim_service.rules_config = fresh
            app.state.explanation_service.rules = {rule["rule_id"]: rule for rule in fresh["rules"]}

        app.state.reload_rules = reload_rules

        def start_rule_authoring() -> RuleAuthoringService:
            return RuleAuthoringService(
                backend_root=backend_root,
                rules_db=url,
                drafts=DraftStore(url),
                audit_logger=audit_logger,
                models=authoring_models or (models_from_environment() if load_models_from_environment else None),
                on_rules_changed=reload_rules,
                settings=authoring_settings or AuthoringSettings.from_environment(),
            )

        app.state.start_rule_authoring = start_rule_authoring
        try:
            app.state.rule_authoring = start_rule_authoring()
        except DatabaseUnavailable:
            app.state.rule_authoring = None  # started on first use once PostgreSQL is back

        outbox = InvitationOutboxWorker(url) if send_invitation_emails(audit_log_path) else None
        if outbox is not None:
            outbox.start()
        try:
            yield
        finally:
            if outbox is not None:
                outbox.stop()
            cache_refresher.stop()
            if app.state.rule_authoring is not None:
                app.state.rule_authoring.close()
            db.release()

    app = FastAPI(
        title="ClaimGuard AI API",
        version="1.0.0",
        description="Local API for synthetic claim validation and review workflows.",
        lifespan=lifespan,
    )
    cors_origins = [
        origin.strip()
        for origin in os.getenv(
            "CLAIMGUARD_CORS_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173,http://localhost:8443,http://127.0.0.1:8443",
        ).split(",")
        if origin.strip()
    ]

    @app.middleware("http")
    async def authenticate_api_requests(request: Request, call_next):
        # Every /api route needs a principal, the legacy unversioned ones included.
        public_paths = {"/api", "/api/v1/health", "/api/health", "/api/v1/auth/login", "/api/v1/auth/invitations/accept"}
        path = request.url.path
        if (
            (path == "/api" or path.startswith("/api/"))
            and path not in public_paths
            and not getattr(request.app.state, "compatibility_mode", False)
        ):
            try:
                principal = principal_from_request(request)
            except DatabaseUnavailable:
                # Sessions live in PostgreSQL; this one was not confirmed recently enough to
                # read during the outage, or the request would change something.
                return JSONResponse(
                    {"error": "The database is unavailable. Sign-in and changes are paused until it is back.",
                     "code": "database_unavailable"},
                    status_code=503,
                    headers={"Retry-After": str(int(RETRY_AFTER_SECONDS))},
                )
            if principal is None:
                return JSONResponse(
                    {"error": "Authentication required", "code": "authentication_required"},
                    status_code=401,
                )
            # Least privilege: auditors read; any request that changes or produces data is refused.
            # Signing out only ends the caller's own session, so it is allowed.
            if principal.role == "auditor" and request.method not in READ_ONLY_METHODS and path not in AUDITOR_WRITE_PATHS:
                return JSONResponse(
                    {"error": "The auditor role is read-only.", "code": "forbidden"},
                    status_code=403,
                )
            request.state.principal = principal
        return await call_next(request)

    # Added after the authentication check, so they wrap it (the last middleware added runs first):
    # CORS answers preflights before any token is asked for, and puts its headers on refusals too,
    # so the browser can read a 401 or 403 instead of reporting a CORS failure.
    app.add_middleware(MaxBodySizeMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)
    app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "X-Request-ID"])

    @app.exception_handler(ApiProblem)
    async def handle_api_problem(request: Request, error: ApiProblem):
        return JSONResponse(
            {"error": error.message, "code": error.code},
            status_code=error.status_code,
        )

    @app.exception_handler(DatabaseUnavailable)
    async def handle_database_unavailable(request: Request, error: DatabaseUnavailable):
        # Reads that have a local copy never get here; this is a write, or data that is not cached.
        return JSONResponse(
            {
                "error": "The database is unavailable. Changes are paused until it is back; try again shortly.",
                "code": "database_unavailable",
            },
            status_code=503,
            headers={"Retry-After": str(int(RETRY_AFTER_SECONDS))},
        )

    @app.exception_handler(AuthoringError)
    async def handle_authoring_error(request: Request, error: AuthoringError):
        return JSONResponse(
            {"error": error.message, "code": error.code},
            status_code=error.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, error: RequestValidationError):
        details = [
            {"location": item["loc"], "message": item["msg"], "type": item["type"]}
            for item in error.errors()
        ]
        return JSONResponse(
            {"error": "Invalid request", "code": "request_validation_error", "details": details},
            status_code=422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, error: StarletteHTTPException):
        codes = {404: "not_found", 405: "method_not_allowed"}
        if isinstance(error.detail, str):
            message = error.detail
            payload = {"error": message, "code": codes.get(error.status_code, "http_error")}
        else:
            payload = {
                "error": "Request failed",
                "code": codes.get(error.status_code, "http_error"),
                "details": error.detail,
            }
        return JSONResponse(
            payload,
            status_code=error.status_code,
            headers=error.headers,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, error: Exception):
        return JSONResponse(
            {"error": "Internal server error", "code": "internal_error"},
            status_code=500,
        )

    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(rule_router)
    app.include_router(v1_router)
    app.include_router(legacy_router)
    return app


app = create_app()
