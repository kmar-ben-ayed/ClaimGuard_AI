import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
import json
from typing import Any, Callable
from dotenv import load_dotenv

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api_app.routes import legacy_router, v1_router
from auth.deps import require_authenticated_route
from auth.routes import router as auth_router
from auth.outbox import run_invitation_outbox_worker
from api_app.services import (
    BACKEND_ROOT,
    ApiProblem,
    AuditService,
    ClaimService,
    ExplanationService,
    DatasetService,
    IngestionService,
)
from audit.factory import build_audit_store
from audit.logger import AuditLogger
from db.pg_ingestion_store import IngestionStoreError, PgIngestionStore
from rule_engine.engine_core import config as load_rules_config


MAX_REQUEST_BODY_BYTES = 5 * 1024 * 1024
logger = logging.getLogger(__name__)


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
    audit_store_mode: str | None = None,
    ingestion_store: Any | None = None,
    dataset_claims_loader: Callable[
        [str, int | None], list[dict[str, Any]]
    ] | None = None,
    invitation_outbox_worker: bool | None = None,
) -> FastAPI:
    backend_root = Path(backend_root)
    load_dotenv(backend_root / ".env.local", override=False)
    load_dotenv(backend_root / ".env", override=False)
    configured_audit_path = audit_log_path or Path(
        os.getenv("CLAIMGUARD_AUDIT_LOG", str(backend_root / "outputs" / "audit_log.jsonl"))
    )
    resolved_audit_path = Path(configured_audit_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker_task = None
        claim_schema = json.loads((backend_root / "schemas" / "claim.schema.json").read_text(encoding="utf-8"))
        active_ingestion_store = ingestion_store
        if active_ingestion_store is None:
            ingestion_mode = os.getenv("CLAIMGUARD_INGESTION_STORE", "postgres").strip().lower()
            if ingestion_mode != "postgres":
                raise RuntimeError(
                    "Claim persistence is PostgreSQL-only; set "
                    "CLAIMGUARD_INGESTION_STORE=postgres and migrate the database."
                )
            from db.session import engine

            active_ingestion_store = PgIngestionStore(engine)
        resolved_audit_mode = (
            audit_store_mode
            or os.getenv("CLAIMGUARD_AUDIT_STORE", "postgres")
        ).strip().lower()
        if ingestion_store is None and resolved_audit_mode != "postgres":
            raise RuntimeError(
                "Audit persistence is PostgreSQL-only; set "
                "CLAIMGUARD_AUDIT_STORE=postgres."
            )
        audit_store = build_audit_store(resolved_audit_path, resolved_audit_mode)
        audit_logger = AuditLogger(audit_store)
        ruleset_loader = getattr(active_ingestion_store, "get_active_engine_rules", None)
        split_claims_loader = (
            dataset_claims_loader
            or getattr(active_ingestion_store, "get_split_claims", None)
        )
        rules_config = (
            ruleset_loader()
            if ruleset_loader is not None
            else load_rules_config(backend_root)
        )
        claim_service = ClaimService(
            rules_config,
            claim_schema,
            audit_logger,
            ruleset_loader=ruleset_loader,
        )
        app.state.claim_service = claim_service
        app.state.dataset_service = DatasetService(
            claim_service,
            backend_root,
            claims_loader=split_claims_loader,
        )
        app.state.audit_service = AuditService(
            resolved_audit_path,
            audit_logger,
            audit_store,
            review_store=active_ingestion_store,
        )
        app.state.ingestion_service = IngestionService(
            claim_service,
            backend_root,
            active_ingestion_store,
            dataset_claims_loader=split_claims_loader,
        )
        app.state.explanation_service = ExplanationService(
            rules_config, claim_service, audit_logger, active_ingestion_store
        )
        run_outbox_worker = (
            ingestion_store is None
            if invitation_outbox_worker is None
            else invitation_outbox_worker
        )
        if run_outbox_worker:
            from db.session import engine as database_engine

            worker_task = asyncio.create_task(
                run_invitation_outbox_worker(database_engine)
            )
        try:
            yield
        finally:
            if worker_task is not None:
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    logger.info("Invitation email outbox worker stopped")

    app = FastAPI(
        title="ClaimGuard AI API",
        version="1.0.0",
        description="Local API for synthetic claim validation and review workflows.",
        lifespan=lifespan,
        dependencies=[Depends(require_authenticated_route)],
    )
    cors_origins = [
        origin.strip()
        for origin in os.getenv(
            "CLAIMGUARD_CORS_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173,http://localhost:8443,http://127.0.0.1:8443",
        ).split(",")
        if origin.strip()
    ]
    app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "X-Request-ID"])
    app.add_middleware(MaxBodySizeMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)

    @app.exception_handler(ApiProblem)
    async def handle_api_problem(request: Request, error: ApiProblem):
        return JSONResponse(
            {"error": error.message, "code": error.code},
            status_code=error.status_code,
        )

    @app.exception_handler(IngestionStoreError)
    async def handle_ingestion_store_error(request: Request, error: IngestionStoreError):
        return JSONResponse(
            {"error": str(error), "code": error.code},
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

    app.include_router(v1_router)
    app.include_router(auth_router)
    app.include_router(legacy_router)
    return app


app = create_app()