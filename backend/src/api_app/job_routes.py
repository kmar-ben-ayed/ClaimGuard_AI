"""Background jobs over REST (docs/REALTIME.md, "Jobs"). Progress also arrives live on the
`jobs` topic; these routes are what a page reloads from.

    POST /api/v1/ingest/jobs                 an upload, processed in the background: 202 + Location
    POST /api/v1/explanations/jobs           explain every FAIL / UNABLE finding of some claims: 202
    GET  /api/v1/jobs/{job_id}[?result=true] state and counts (and an upload's full result)
    GET  /api/v1/jobs[?active=true&kind=...] the caller's jobs (all jobs for administrators and auditors)
    GET  /api/v1/claims/{claim_id}/explanations   stored explanations with their source
    GET  /api/v1/explanations/summary?claim_ids=  how many of each source, per claim (queue badges)

Reviewers and administrators create jobs (auditors are refused, as for every change); a
reviewer reads only their own jobs. Identity always comes from the sign-in.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from api_app.jobs import public
from api_app.schemas import ExplainJobRequest, IngestJobRequest
from api_app.security import bearer_token, require_role
from api_app.services import ApiProblem

router = APIRouter(prefix="/api/v1", tags=["jobs"])

ALL_JOBS_ROLES = {"administrator", "auditor"}


def _jobs(request: Request):
    service = getattr(request.app.state, "job_service", None)
    if service is None:
        raise ApiProblem(503, "jobs_unavailable", "Background jobs are not available.")
    return service


def _owner(request: Request) -> dict[str, Any]:
    principal = require_role(request, "reviewer", "administrator")
    token = bearer_token(request)
    store = getattr(request.app.state, "user_store", None)
    user = store.user_for_session(token) if token and store is not None else None
    return {"user_id": user["user_id"] if user else None, "actor": principal.actor, "role": principal.role}


def _accepted(job: dict[str, Any], reused: bool) -> JSONResponse:
    body = {**public(job, with_owner=False), "reused": reused}
    return JSONResponse(body, status_code=202, headers={"Location": body["location"]})


@router.post("/ingest/jobs", status_code=202)
def create_ingest_job(payload: IngestJobRequest, request: Request):
    content = {"files": payload.files} if payload.format == "csv" else {"text": payload.text}
    if payload.format == "fhir" and payload.sidecar_split:
        content["sidecar_split"] = payload.sidecar_split
    job, reused = _jobs(request).submit_ingest(payload.format, content, _owner(request))
    return _accepted(job, reused)


@router.post("/explanations/jobs", status_code=202)
def create_explain_job(payload: ExplainJobRequest, request: Request):
    job, reused = _jobs(request).submit_explain(payload.claim_ids, _owner(request))
    return _accepted(job, reused)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request, result: bool = False):
    principal = require_role(request, "auditor", "reviewer", "administrator")
    service = _jobs(request)
    job = service.get(job_id) if job_id.startswith("job-") and len(job_id) <= 40 else None
    if job is None or (principal.role not in ALL_JOBS_ROLES and job["owner_actor"] != principal.actor):
        raise ApiProblem(404, "job_not_found", "No such job.")  # another reviewer's job is not revealed
    body = public(job, with_owner=principal.role in ALL_JOBS_ROLES)
    if result:
        body["result"] = service.result(job)
    return body


@router.get("/jobs")
def list_jobs(request: Request, active: bool = False, kind: Literal["ingest", "explain"] | None = None,
              mine: bool = False):
    principal = require_role(request, "auditor", "reviewer", "administrator")
    everyone = principal.role in ALL_JOBS_ROLES and not mine
    jobs = _jobs(request).list(actor=None if everyone else principal.actor, active=active, kind=kind)
    return {"jobs": [public(job, with_owner=principal.role in ALL_JOBS_ROLES) for job in jobs]}


@router.get("/claims/{claim_id}/explanations")
def claim_explanations(claim_id: str, request: Request):
    require_role(request, "auditor", "reviewer", "administrator")
    return {"claim_id": claim_id, "explanations": _jobs(request).explanations_for(claim_id)}


@router.get("/explanations/summary")
def explanation_summary(request: Request, claim_ids: str = Query(default="", max_length=20_000)):
    require_role(request, "auditor", "reviewer", "administrator")
    ids = [claim_id for claim_id in claim_ids.split(",") if claim_id][:500]
    return {"claims": _jobs(request).summary(ids)}
