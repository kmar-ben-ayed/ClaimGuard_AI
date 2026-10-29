import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api_app.job_routes import router as job_router
from api_app.jobs import JobService
from api_app.presence_routes import router as presence_router
from api_app.onboarding_routes import OnboardingStore, router as onboarding_router
from api_app.realtime.audit_tail import AuditTail
from api_app.realtime.drafting import DraftEvents, draft_saved
from api_app.realtime.hub import RealtimeHub
from api_app.realtime.presence import PresenceService
from api_app.realtime.queue import claims_ingested, workflow_saved
from api_app.realtime.routes import router as realtime_router
from api_app.realtime.validate import router as validate_router
from api_app.routes import legacy_router, v1_router
from api_app.learning_routes import router as learning_router
from api_app.rule_routes import router as rule_router
from api_app.user_routes import auth_router, users_router
from api_app.accounts import UnknownAccountFailures, UserStore
from api_app import alerts
from api_app.monitoring import REFUSED_STATUSES, RefusalCounter, model_calls, route_group
from api_app.rate_limits import DatabaseLoginThrottle, RateLimiter
from keys.hashing import client_hash, keyed_hash
from api_app.invitations import InvitationOutboxWorker, InvitationService, send_invitation_emails
from api_app.read_cache import CachedEvidenceStore, CachedIngestionStore, CachedWorkflowStore, CacheRefresher
from api_app.security import configured_auth_tokens, csrf_ok, Principal, principal_from_request
from rule_authoring.drafts import DraftStore
from rule_authoring.llm import AuthoringModels, models_from_environment
from rule_authoring.service import AuthoringError, AuthoringSettings, RuleAuthoringService
from learning.service import LearningError, LearningService, LearningSettings, LearningStore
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
from audit.epochs import EpochSigner, verify_stamps
from audit.publishing import pinned_roots, publish_finished_days, published_lines
from audit.logger import AuditLogger, AuditVerifier
import keys
from keys import KeyProvider, KeyUnavailable, provider_from_environment
from audit.pg_store import PostgresAuditStore
from db.connection import DatabaseUnavailable, RETRY_AFTER_SECONDS, acting_as, database, normalize_url, reset_identity, set_identity
from db.connection import database_url as configured_database_url
from evidence_rag.service import EvidenceService
from evidence_rag.store import EvidenceStore
from rule_engine.engine_core import config as load_rules_config, rules_version


MAX_REQUEST_BODY_BYTES = 5 * 1024 * 1024
logger = logging.getLogger(__name__)
access_log = logging.getLogger("claimguard.access")
if not access_log.handlers:  # one JSON line per request on stderr, whatever the server's own logging does
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    access_log.addHandler(_handler)
    access_log.setLevel(logging.INFO)
    access_log.propagate = False
REQUEST_ID = re.compile(r"[A-Za-z0-9-]{8,64}")

# On every API response (security plan P4.1). The API serves JSON only: nothing in it may be
# framed, sniffed as another type, cached, or given access to the browser's devices.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-site",
    "Cache-Control": "no-store",
}
READ_ONLY_METHODS = {"GET", "HEAD"}
# An auditor writes nothing, except about their own sign-in: ending sessions, two-step sign-in.
AUDITOR_WRITE_PATHS = {"/api/v1/auth/logout", "/api/v1/auth/sessions/revoke-all", "/api/v1/auth/two-step/start",
                       "/api/v1/auth/two-step/confirm", "/api/v1/auth/two-step/disable",
                       "/api/v1/auth/ws-ticket"}  # a ticket only opens a read-only live-update socket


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
    key_provider: "KeyProvider | None" = None,
    learning_settings: LearningSettings | None = None,
    learning_run_inline: bool = False,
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
        # Starting and stopping are the app's own work (row-level security: the system identity).
        with acting_as("system", "startup"):
            async with _lifespan(app):
                yield

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        url = normalize_url(database_url) if database_url else configured_database_url()  # refuses to start without it
        db = database(url).retain()
        app.state.backend_root = backend_root
        app.state.auth_tokens = configured_auth_tokens() if auth_tokens is None else auth_tokens
        app.state.compatibility_mode = compatibility_mode
        # Encryption at rest and keyed hashes (security plan Phase 2): CLAIMGUARD_MASTER_KEY, or
        # the provider a test passes. Without one, records are stored unencrypted (logged below).
        provider = key_provider if key_provider is not None else provider_from_environment()
        keys.configure(provider)
        app.state.key_provider = provider
        if provider is None:
            logger.warning("CLAIMGUARD_MASTER_KEY is not set: claims, notes and evidence are stored unencrypted")
        claim_schema = json.loads((backend_root / "schemas" / "claim.schema.json").read_text(encoding="utf-8"))
        catalogue = json.loads((backend_root / "rules" / "rules.json").read_text(encoding="utf-8"))

        require_checkpoint_default = "true" if audit_log_path is None else "false"
        require_checkpoint = os.getenv("CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT", require_checkpoint_default).strip().lower() in {"1", "true", "yes"}
        audit_logger = AuditLogger(PostgresAuditStore(db=db), require_checkpoint=require_checkpoint)
        audit_logger.listeners.append(alerts.on_audit_event)  # Phase 7: security events reach a person
        audit_logger.failure_listeners.append(alerts.on_audit_failure)
        if audit_logger.failure:  # found broken while opening, before the listener was there
            alerts.on_audit_failure(audit_logger.failure)
        app.state.audit_service = AuditService(None, audit_logger)
        audit_verifier = AuditVerifier(audit_logger)
        epoch_signer = None
        if provider is not None:
            # Forward-secure epoch stamps, checked with public keys only (security plan P2.2).
            epoch_signer = EpochSigner(audit_logger.store, provider)
            audit_logger.signer = epoch_signer
            # The root to verify with comes from outside the database: the operator's pin, or the
            # pin file written on the first start; a different master key refuses to start (G1).
            root = pinned_roots(provider)
            audit_verifier.stamps_check = lambda: verify_stamps(audit_logger.store, root, published=published_lines())
            app.state.audit_service.stamps_check = audit_verifier.stamps_check
            # Each finished day's digest is written (and sent off the server) by the scheduled check.
            audit_verifier.jobs.append(lambda: publish_finished_days(audit_logger.store))
            try:
                epoch_signer.open()
                # A restart never reloads an old key: an epoch the last process left open is
                # recorded as closed uncleanly, its last stamp being the last point it vouches for (G2).
                for unclean in epoch_signer.unclean_epochs():
                    audit_logger.log("audit_epoch_closed_uncleanly", "audit", "system", unclean)
            except DatabaseUnavailable:
                pass  # the first append opens the epoch once PostgreSQL is back
        audit_verifier.start()
        app.state.audit_verifier = audit_verifier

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
        # The queue's live events commit with the claims and workflow they announce (realtime/queue.py).
        ingestion_store = CachedIngestionStore(IngestionStore(url, on_saved=claims_ingested), IngestionStore(cache_path))
        workflow_store = CachedWorkflowStore(ReviewWorkflowStore(url, on_saved=workflow_saved), ReviewWorkflowStore(cache_path))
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
            # None while the rules are unreadable (started during an outage): no approval check then.
            lambda: rules_version(app.state.claim_service.rules_config) if app.state.claim_service.rules_config else None,
        )
        app.state.ingestion_service = IngestionService(claim_service, backend_root, ingestion_store)
        app.state.ingestion_service.workflow = app.state.review_workflow_service
        app.state.explanation_service = ExplanationService(rules_config or {"rules": catalogue}, claim_service, audit_logger)
        app.state.evidence_service = EvidenceService(evidence_store, claim_service, audit_logger)
        # Budgets and the sign-in throttle are counted in PostgreSQL, shared by every process (P4.3).
        app.state.rate_limiter = RateLimiter(url)
        app.state.login_throttle = DatabaseLoginThrottle(app.state.rate_limiter)
        app.state.refusals = RefusalCounter()
        app.state.refusals.start(lambda summary: audit_logger.log("requests_refused", "api", "system", summary))
        app.state.model_calls = model_calls
        model_calls._stop.clear()
        model_calls.start(lambda summary: audit_logger.log("ai_model_calls", "ai", "system", summary))
        app.state.unknown_account_failures = UnknownAccountFailures()
        app.state.unknown_account_failures.start(
            lambda summary: audit_logger.log("login_failed_summary", "user:unknown", "anonymous", summary))
        app.state.user_store = UserStore(url)
        app.state.onboarding = OnboardingStore(url)  # Blobby's welcome tour, one row per account
        # Live updates (docs/REALTIME.md): one hub per process, fed by PostgreSQL LISTEN/NOTIFY.
        realtime_hub = RealtimeHub(url, app.state.user_store)
        app.state.user_store.on_sessions_ended = realtime_hub.announce_session_ended
        await realtime_hub.start()
        app.state.realtime = realtime_hub
        # Who has a claim open (advisory), and the audit log's live tail (docs/REALTIME.md).
        app.state.presence = realtime_hub.presence = PresenceService(realtime_hub.sql)
        audit_tail = AuditTail(realtime_hub.sql)
        audit_logger.append_listeners.append(audit_tail.appended)
        audit_logger.failure_listeners.append(audit_tail.integrity_failed)
        app.state.audit_service.verified_listeners.append(audit_tail.verified)
        audit_tail.start()
        app.state.audit_tail = audit_tail
        # Background jobs (docs/REALTIME.md, "Jobs"): uploads and explanations, worked by threads
        # of this process that take queued jobs from PostgreSQL.
        app.state.job_service = JobService(url, app.state.ingestion_service, app.state.explanation_service,
                                           audit_logger, app.state.rate_limiter)
        app.state.job_service.start()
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
                # Live activity for the admin panel (rules.drafts): states and waiting questions commit
                # with the draft; the drafter's turns and the checks are published as they happen.
                drafts=DraftStore(url, on_saved=draft_saved),
                audit_logger=audit_logger,
                models=authoring_models or (models_from_environment() if load_models_from_environment else None),
                on_rules_changed=reload_rules,
                settings=authoring_settings or AuthoringSettings.from_environment(),
                events=DraftEvents(realtime_hub.sql),
            )

        app.state.start_rule_authoring = start_rule_authoring
        try:
            app.state.rule_authoring = start_rule_authoring()
        except DatabaseUnavailable:
            app.state.rule_authoring = None  # started on first use once PostgreSQL is back

        def current_rule_authoring():
            if app.state.rule_authoring is None:
                app.state.rule_authoring = start_rule_authoring()
            return app.state.rule_authoring

        def learning_claim(claim_id: str):
            # The claim as the reviewer saw it: edited, when it was edited.
            pack = lookup_workflow_claim(claim_id)
            modified = app.state.review_workflow_service.store.get(claim_id).get("modified_claim")
            return {**pack, "modified_claim": modified} if modified else pack

        # Learning from reviewer overrides (docs/LEARNING.md): counts reviews and edits, proposes
        # rule revisions through rule authoring; never changes a rule or a status itself.
        app.state.learning = LearningService(
            LearningStore(url), audit_logger,
            lambda: app.state.claim_service.rules_config,
            authoring=current_rule_authoring,
            get_claim=learning_claim,
            settings=learning_settings,
            run_inline=learning_run_inline,
        )
        app.state.review_workflow_service.learning = app.state.learning
        app.state.learning.on_proposal_changed = DraftEvents(realtime_hub.sql).proposal

        def learning_claim_results():
            # What "review these first" ranks: each claim a reviewer can act on now, with its current results.
            try:
                dataset = app.state.ingestion_service.store.latest()
            except ApiProblem as error:
                if error.status_code != 404:
                    raise
                return []
            rows = []
            for claim in dataset.get("claims", []):
                claim_id = claim.get("claim_id")
                if not claim_id:
                    continue
                record = app.state.review_workflow_service.store.get(claim_id)
                if record["workflow_state"] not in ReviewWorkflowStore.REVIEWABLE_STATES:
                    continue
                rows.append((claim_id, record["workflow_state"],
                             record.get("latest_evaluation", dataset.get("evaluations", {}).get(claim_id, []))))
            return rows
        app.state.learning.claim_results = learning_claim_results

        outbox = InvitationOutboxWorker(url) if send_invitation_emails(audit_log_path) else None
        if outbox is not None:
            outbox.start()
        try:
            yield
        finally:
            app.state.job_service.stop()
            audit_tail.stop()
            await realtime_hub.stop()
            if outbox is not None:
                outbox.stop()
            cache_refresher.stop()
            audit_verifier.stop()
            if epoch_signer is not None:
                try:
                    epoch_signer.close()
                except Exception:  # shutting down without PostgreSQL: the epoch shows as unclosed
                    logger.warning("Could not sign the closing audit stamp")
            calls = model_calls.stop()
            if calls:
                try:
                    audit_logger.log("ai_model_calls", "ai", "system", calls)
                except Exception:
                    logger.warning("Could not record the last AI call counts")
            refused = app.state.refusals.stop()
            if refused:
                try:
                    audit_logger.log("requests_refused", "api", "system", refused)
                except Exception:  # shutting down: losing one count must not block it
                    logger.warning("Could not record the last refused-request counts")
            pending = app.state.unknown_account_failures.stop()
            if pending:
                try:
                    audit_logger.log("login_failed_summary", "user:unknown", "anonymous", pending)
                except Exception:  # shutting down: losing one count must not block it
                    logger.warning("Could not record the last failed sign-in summary")
            if app.state.rule_authoring is not None:
                app.state.rule_authoring.close()
            db.release()

    # The interactive API docs describe every route to anyone who asks: development only
    # (CLAIMGUARD_API_DOCS=true), never in a deployment (security plan P4.4).
    docs = os.getenv("CLAIMGUARD_API_DOCS", "").strip().lower() in {"1", "true", "yes"}
    app = FastAPI(
        title="ClaimGuard AI API",
        version="1.0.0",
        description="Local API for synthetic claim validation and review workflows.",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    cors_origins = [
        origin.strip()
        for origin in os.getenv(
            "CLAIMGUARD_CORS_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173,http://localhost:8443,http://127.0.0.1:8443",
        ).split(",")
        if origin.strip()
    ]

    def _over_budget(request: Request, principal) -> JSONResponse | None:
        """429 when this signed-in caller has used up a budget for this kind of request (P4.3)."""
        limiter = getattr(request.app.state, "rate_limiter", None)
        if limiter is None or request.method in READ_ONLY_METHODS:
            return None
        path = request.url.path
        kinds = ["write"]
        if path.startswith("/api/v1/ingest") or path.endswith("/documents"):
            kinds.append("upload")
        elif path.startswith("/api/v1/explanations"):
            kinds.append("explanation")
        elif path.startswith("/api/v1/rules/drafts"):
            kinds.append("drafting")
        elif path == "/api/v1/auth/ws-ticket":
            kinds.append("realtime")
        # Each budget is counted per signed-in caller AND per client address: many accounts from
        # one address, or one account from many addresses, both run out (P4.3).
        callers = [keyed_hash("caller", principal.actor),
                   "ip:" + client_hash(request.client.host if request.client else "unknown")]
        try:
            for kind, caller in ((kind, caller) for kind in kinds for caller in callers):
                allowed, retry = limiter.allow(kind, caller)
                if not allowed:
                    return JSONResponse(
                        {"error": "Too many requests of this kind. Wait and try again.", "code": "rate_limited", "budget": kind},
                        status_code=429, headers={"Retry-After": str(max(1, retry))})
        except DatabaseUnavailable:
            return None  # the request itself will meet the outage and say so
        return None

    @app.middleware("http")
    async def authenticate_api_requests(request: Request, call_next):
        # Every /api route needs a principal, the legacy unversioned ones included.
        public_paths = {"/api", "/api/v1/health", "/api/health", "/api/v1/auth/login", "/api/v1/auth/invitations/accept"}
        path = request.url.path
        # An EventSource cannot send headers: the live-update stream may sign in with a ticket in
        # its URL instead, which the route itself redeems (api_app/realtime/routes.py).
        ticket_stream = path == "/api/v1/events/stream" and "ticket" in request.query_params
        if (
            (path == "/api" or path.startswith("/api/"))
            and path not in public_paths
            and not ticket_stream
            and not getattr(request.app.state, "compatibility_mode", False)
        ):
            if not csrf_ok(request):
                return JSONResponse(
                    {"error": "This change was not sent by the ClaimGuard app. Reload the page and try again.",
                     "code": "csrf_failed"},
                    status_code=403,
                )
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
            refused = _over_budget(request, principal)
            if refused is not None:
                return refused
        elif getattr(request.app.state, "compatibility_mode", False):
            principal = principal_from_request(request)  # tests only: anonymous calls act as the system
        else:
            principal = None
        # Row-level security: this request's database work acts as its caller (db.connection).
        token = set_identity(principal.role, principal.actor) if principal is not None else (
            set_identity("system", "test-compatibility") if getattr(request.app.state, "compatibility_mode", False) else None)
        try:
            return await call_next(request)
        finally:
            if token is not None:
                reset_identity(token)

    # Added after the authentication check, so they wrap it (the last middleware added runs first):
    # CORS answers preflights before any token is asked for, and puts its headers on refusals too,
    # so the browser can read a 401 or 403 instead of reporting a CORS failure.
    app.add_middleware(MaxBodySizeMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)
    # Credentials: the browser sends the HttpOnly session cookie, only to these exact origins (P4.2).
    app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_credentials=True,
                       allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                       allow_headers=["Content-Type", "Authorization", "X-Request-ID", "X-CSRF-Token"])

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # Added last, so it runs outermost: refusals and CORS answers carry the headers too (P4.1).
        given = request.headers.get("X-Request-ID", "")
        request_id = given if REQUEST_ID.fullmatch(given) else uuid.uuid4().hex
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        client = request.client.host if request.client else "unknown"
        # One structured line per request (Phase 7 monitoring): no tokens, bodies, query strings or
        # raw addresses; the caller by keyed hash, so repeated refusals can be told apart.
        access_log.info(json.dumps({
            "request_id": request_id, "method": request.method, "route": route_group(request.url.path),
            "status": response.status_code, "ms": round((time.perf_counter() - started) * 1000, 1),
            "client": client_hash(client)[-16:],
        }, separators=(",", ":")))
        refusals = getattr(request.app.state, "refusals", None)
        if refusals is not None and response.status_code in REFUSED_STATUSES:
            refusals.record(request.url.path, response.status_code, client_hash(client))
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if not request.url.path.startswith(("/docs", "/redoc")):  # the docs page loads its own scripts
            response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        if request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.exception_handler(ApiProblem)
    async def handle_api_problem(request: Request, error: ApiProblem):
        return JSONResponse(
            {"error": error.message, "code": error.code},
            status_code=error.status_code,
        )

    @app.exception_handler(KeyUnavailable)
    async def handle_key_unavailable(request: Request, error: KeyUnavailable):
        logger.error("Encrypted data could not be read: %s", error)
        return JSONResponse(
            {"error": "Stored data could not be decrypted with this server's keys.", "code": "key_unavailable"},
            status_code=503,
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

    @app.exception_handler(LearningError)
    async def handle_learning_error(request: Request, error: LearningError):
        return JSONResponse({"error": error.message, "code": error.code}, status_code=error.status_code)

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
        elif isinstance(error.detail, dict) and "code" in error.detail:
            payload = {"error": error.detail.get("error", "Request refused"), "code": error.detail["code"]}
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

    app.state.cors_origins = cors_origins  # the WebSocket checks Origin against the same list
    app.include_router(realtime_router)
    app.include_router(validate_router)  # streaming claim validation for integrations
    app.include_router(job_router)
    app.include_router(presence_router)
    app.include_router(onboarding_router)
    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(rule_router)
    app.include_router(learning_router)
    app.include_router(v1_router)
    app.include_router(legacy_router)
    return app


app = create_app()
