"""Background jobs (docs/REALTIME.md, "Jobs"): an upload processed claim by claim, and the
explanation of every FAIL / UNABLE_TO_ASSESS finding for a set of claims.

A job is a row in app.jobs (migration 0012), so it survives a page reload; GET /api/v1/jobs/{id}
reads it. Worker threads in each API process take queued jobs one at a time (FOR UPDATE SKIP
LOCKED: two processes never take the same job) and work as the job's creator, so row-level
security and the audit log see who asked. A job whose process stopped mid-run is marked failed
("interrupted") once its heartbeat is older than STALE_SECONDS; queued jobs keep their (encrypted)
request and run after a restart.

Same content, same answer: an upload identical to one this account already submitted under the
same rules returns that job (no new job, no new audit event), and the ingestion cache answers
identical uploads without evaluating or auditing them again.

Events (api_app/realtime/jobs.py) carry ids, states and counts. The explanation job publishes,
for each finding, "fallback" when the engine's own text is stored, then "llm" when a model
explanation passed the guards and replaced it. The text itself is only ever read over REST.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from AI_agent.llm_adapter import deterministic_fallback, validate_explanation
from api_app.realtime.events import publish, publish_now
from api_app.realtime.jobs import reject_code
from api_app.services import ApiProblem, ReviewWorkflowService, ingest_progress
from audit.logger import AuditWriteError
from db.connection import DatabaseUnavailable, acting_as
from db.sql import Sql
from keys import seal_json, unseal_json
from keys.hashing import keyed_hash
from rule_engine.engine_core import baseline, rules_version

log = logging.getLogger("claimguard.jobs")

ACTIVE = ("queued", "running")
STALE_SECONDS = 60
HEARTBEAT_SECONDS = 15
MAX_EXPLAIN_CLAIMS = 200
NEEDS_EXPLAINING = {"FAIL", "UNABLE_TO_ASSESS"}
FAILURE_TEXT = {
    "interrupted": "The server stopped while this job ran. Nothing after its last progress was kept: submit it again.",
    "claim_under_review": "The upload would change a claim a reviewer already acted on; that claim was not replaced.",
    "invalid_upload": "The upload could not be read.",
    "too_many_claims": "The upload holds more claims than one upload may.",
    "audit_unavailable": "The audit log could not record the work, so it was not applied.",
    "database_unavailable": "The database was unavailable.",
    "internal_error": "An internal error stopped the job.",
}
COLUMNS = ("job_id, kind, state, owner_user_id, owner_actor, owner_role, total, processed, accepted, rejected, "
           "explained_llm, explained_fallback, rejected_reasons, result_key, failure, created_at, started_at, finished_at")


def _setting(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else value


def _row(row) -> dict[str, Any]:
    job = dict(row) if not isinstance(row, dict) else dict(row)
    reasons = job.get("rejected_reasons")
    job["rejected_reasons"] = json.loads(reasons) if isinstance(reasons, str) else (reasons or {})
    for key in ("created_at", "started_at", "finished_at"):
        job[key] = _iso(job.get(key))
    return job


class JobLimitReached(ApiProblem):
    pass


class JobService:
    def __init__(self, url: str, ingestion_service, explanation_service, audit_logger, rate_limiter=None):
        self.sql = Sql(url)
        self.ingestion = ingestion_service
        self.explanations = explanation_service
        self.audit = audit_logger
        self.limiter = rate_limiter
        self.per_account = int(_setting("CLAIMGUARD_JOBS_PER_ACCOUNT", 2))
        self.global_cap = int(_setting("CLAIMGUARD_JOBS_MAX", 10))
        self.workers = max(1, int(_setting("CLAIMGUARD_JOB_WORKERS", 2)))
        self.model_timeout = _setting("CLAIMGUARD_JOB_EXPLANATION_TIMEOUT_SECONDS", 20)
        self.poll_seconds = 2.0
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ================================================================ submitting

    def submit_ingest(self, kind: str, request: dict[str, Any], owner: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        fingerprint = self.ingestion.cache_key(self.ingestion.upload_fingerprint(kind, request))
        return self._submit("ingest", fingerprint, {"kind": kind, **request}, owner)

    def submit_explain(self, claim_ids: list[str], owner: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        ids = sorted(set(claim_ids))
        if not ids or len(ids) > MAX_EXPLAIN_CLAIMS:
            raise ApiProblem(422, "invalid_claim_ids", f"Give between 1 and {MAX_EXPLAIN_CLAIMS} claim ids.")
        hashes = []
        for claim_id in ids:  # 404 claim_not_found for an id that is not stored
            hashes.append(ReviewWorkflowService.claim_sha256(self.ingestion.store.claim(claim_id)["claim"]))
        rules = rules_version(self.ingestion.claims_service.rules_config)
        content = hashlib.sha256(json.dumps([ids, hashes]).encode("utf-8")).hexdigest()
        return self._submit("explain", f"explain:{rules}:{content}", {"claim_ids": ids}, owner)

    def _submit(self, kind: str, fingerprint: str, request: dict[str, Any], owner: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with self.sql.transaction() as db:
            db.advisory_lock("jobs-submit")  # counting and inserting are one step across processes
            same = db.one(f"SELECT {COLUMNS} FROM jobs WHERE kind = ? AND fingerprint = ? AND owner_actor = ? "
                          "AND state IN ('queued', 'running', 'succeeded') ORDER BY created_at DESC LIMIT 1",
                          (kind, fingerprint, owner["actor"]))
            if same is not None:
                return _row(same), True
            mine = db.one("SELECT count(*) FROM jobs WHERE owner_actor = ? AND state IN ('queued', 'running')",
                          (owner["actor"],))[0]
            if mine >= self.per_account:
                raise JobLimitReached(429, "too_many_jobs",
                                      f"You already have {mine} jobs queued or running; wait for one to finish.")
            everyone = db.one("SELECT count(*) FROM jobs WHERE state IN ('queued', 'running')")[0]
            if everyone >= self.global_cap:
                raise JobLimitReached(429, "too_many_jobs", "The server is busy with other jobs; try again shortly.")
            job_id = f"job-{uuid.uuid4().hex}"
            try:  # audit before apply: no job exists that the audit log does not know about
                self.audit.log("job_created", f"job:{job_id}", owner["actor"], {
                    "kind": kind, "request_kind": request.get("kind", kind),
                    "fingerprint_sha256": hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()})
            except AuditWriteError as error:
                raise ApiProblem(503, "audit_unavailable", "Could not safely record the job") from error
            db.execute("INSERT INTO jobs (job_id, kind, state, owner_user_id, owner_actor, owner_role, fingerprint, request) "
                       "VALUES (?, ?, 'queued', ?, ?, ?, ?, ?)",
                       (job_id, kind, owner.get("user_id"), owner["actor"], owner["role"], fingerprint,
                        seal_json(request, f"jobs/{job_id}/request")))
            job = _row(db.one(f"SELECT {COLUMNS} FROM jobs WHERE job_id = ?", (job_id,)))
            self._publish_state(db, job)
        self._wake.set()
        return job, False

    # ================================================================ reading

    def get(self, job_id: str) -> dict[str, Any] | None:
        row = self.sql.query_one(f"SELECT {COLUMNS} FROM jobs WHERE job_id = ?", (job_id,))
        return _row(row) if row is not None else None

    def list(self, *, actor: str | None, active: bool, kind: str | None, limit: int = 20) -> list[dict[str, Any]]:
        where, params = [], []
        if actor is not None:
            where.append("owner_actor = ?")
            params.append(actor)
        if active:
            where.append("state IN ('queued', 'running')")
        if kind:
            where.append("kind = ?")
            params.append(kind)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        rows = self.sql.query(f"SELECT {COLUMNS} FROM jobs {clause} ORDER BY created_at DESC LIMIT ?", (*params, limit))
        return [_row(row) for row in rows]

    def result(self, job: dict[str, Any]) -> dict[str, Any] | None:
        """A finished upload's full result, from the ingestion cache (the same answer as the
        synchronous endpoint gives)."""
        if job["kind"] != "ingest" or job["state"] != "succeeded" or not job.get("result_key"):
            return None
        return self.ingestion.store.get_cached(job["result_key"])

    # ================================================================ the runner

    def start(self) -> None:
        self._stop.clear()
        for index in range(self.workers):
            thread = threading.Thread(target=self._work, args=(index,), name=f"job-worker-{index}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for thread in self._threads:
            thread.join(timeout=30)
        self._threads = []

    def wake(self) -> None:
        self._wake.set()

    def _work(self, index: int) -> None:
        while not self._stop.is_set():
            try:
                if index == 0:
                    self.sweep()
                job = self._take()
            except DatabaseUnavailable:
                job = None
            except Exception:
                log.exception("The job runner could not read the queue")
                job = None
            if job is None:
                self._wake.wait(self.poll_seconds)
                self._wake.clear()
                continue
            self._run(job)

    def sweep(self, stale_seconds: float = STALE_SECONDS) -> list[str]:
        """Jobs left running by a process that stopped: failed, with the reason, never lost."""
        with acting_as("system", "job-runner"):
            with self.sql.transaction() as db:
                rows = db.execute(
                    f"UPDATE jobs SET state = 'failed', failure = 'interrupted', finished_at = now(), request = NULL "
                    f"WHERE state = 'running' AND heartbeat_at < now() - make_interval(secs => ?) RETURNING {COLUMNS}",
                    (stale_seconds,))
                jobs = [_row(row) for row in rows]
                for job in jobs:
                    self._publish_state(db, job)
        for job in jobs:
            self._audit_finished(job)
        return [job["job_id"] for job in jobs]

    def _take(self) -> dict[str, Any] | None:
        with acting_as("system", "job-runner"):
            with self.sql.transaction() as db:
                row = db.one(
                    f"UPDATE jobs SET state = 'running', started_at = now(), heartbeat_at = now() WHERE job_id = "
                    f"(SELECT job_id FROM jobs WHERE state = 'queued' ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED) "
                    f"RETURNING {COLUMNS}, request")
                if row is None:
                    return None
                job = _row(row)
                self._publish_state(db, job)
        job["request"] = unseal_json(job["request"], f"jobs/{job['job_id']}/request")
        return job

    def _run(self, job: dict[str, Any]) -> None:
        beating = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(job["job_id"], beating), daemon=True)
        beat.start()
        failure = None
        try:
            with acting_as(job["owner_role"], job["owner_actor"]):
                if job["kind"] == "ingest":
                    self._run_ingest(job)
                else:
                    self._run_explain(job)
        except ApiProblem as problem:
            failure = {"claim_under_review": "claim_under_review", "too_many_claims": "too_many_claims",
                       "audit_unavailable": "audit_unavailable"}.get(problem.code, "invalid_upload")
        except DatabaseUnavailable:
            failure = "database_unavailable"
        except Exception:
            log.exception("Job %s stopped by an unexpected error", job["job_id"])
            failure = "internal_error"
        finally:
            beating.set()
        try:
            self._finish(job, failure)
        except Exception:  # the sweep marks it interrupted once its heartbeat is stale
            log.exception("Could not record the end of job %s", job["job_id"])

    def _heartbeat(self, job_id: str, done: threading.Event) -> None:
        while not done.wait(HEARTBEAT_SECONDS):
            try:
                self._save(job_id, {})
            except Exception:
                pass

    def _save(self, job_id: str, changes: dict[str, Any], *, publish_state: bool = False) -> dict[str, Any] | None:
        sets = ", ".join(f"{name} = ?" for name in changes)
        with acting_as("system", "job-runner"):
            with self.sql.transaction() as db:
                row = db.one(f"UPDATE jobs SET {sets + ', ' if sets else ''}heartbeat_at = now() WHERE job_id = ? "
                             f"AND state = 'running' RETURNING {COLUMNS}",
                             (*[json.dumps(v) if isinstance(v, dict) else v for v in changes.values()], job_id))
                job = _row(row) if row is not None else None
                if job is not None and publish_state:
                    self._publish_state(db, job)
        return job

    def _finish(self, job: dict[str, Any], failure: str | None) -> None:
        counts = {key: job[key] for key in ("total", "processed", "accepted", "rejected", "explained_llm",
                                             "explained_fallback", "rejected_reasons", "result_key")}
        with acting_as("system", "job-runner"):
            with self.sql.transaction() as db:
                row = db.one(
                    f"UPDATE jobs SET state = ?, failure = ?, finished_at = now(), request = NULL, total = ?, processed = ?, "
                    f"accepted = ?, rejected = ?, explained_llm = ?, explained_fallback = ?, rejected_reasons = ?, "
                    f"result_key = ? WHERE job_id = ? AND state = 'running' RETURNING {COLUMNS}",
                    ("failed" if failure else "succeeded", failure, counts["total"], counts["processed"], counts["accepted"],
                     counts["rejected"], counts["explained_llm"], counts["explained_fallback"],
                     json.dumps(counts["rejected_reasons"]), counts["result_key"], job["job_id"]))
                if row is None:
                    return  # already swept as interrupted
                finished = _row(row)
                self._publish_state(db, finished)
        self._audit_finished(finished)

    def _audit_finished(self, job: dict[str, Any]) -> None:
        try:
            self.audit.log("job_finished", f"job:{job['job_id']}", job["owner_actor"], {
                "kind": job["kind"], "state": job["state"], "failure": job.get("failure"),
                **{key: job[key] for key in ("total", "processed", "accepted", "rejected", "explained_llm", "explained_fallback")}})
        except Exception:
            log.error("Could not record the end of job %s in the audit log", job["job_id"])

    # ================================================================ events

    def _publish_state(self, db, job: dict[str, Any]) -> None:
        if not job.get("owner_user_id"):
            return  # a break-glass token's job: no account to send events to
        publish(db, "job.state", "jobs", {
            key: job[key] for key in ("job_id", "kind", "state", "total", "processed", "accepted", "rejected",
                                      "explained_llm", "explained_fallback", "failure")
        }, audience=job["owner_user_id"], job_id=job["job_id"])

    def _progress(self, job: dict[str, Any], data: dict[str, Any]) -> None:
        if not job.get("owner_user_id"):
            return
        try:
            publish_now(self.sql, "job.progress", "jobs", {"job_id": job["job_id"], **data},
                        audience=job["owner_user_id"], job_id=job["job_id"])
        except Exception:  # a claim id that is not an id-shaped value, or the database: the job goes on
            if "claim_id" in data:
                self._progress(job, {key: value for key, value in data.items() if key != "claim_id"})

    # ================================================================ the upload job

    def _run_ingest(self, job: dict[str, Any]) -> None:
        request = dict(job["request"])
        kind = request.pop("kind")
        last_saved = [0.0]

        def save(force: bool = False) -> None:
            if force or time.monotonic() - last_saved[0] >= 0.5:
                last_saved[0] = time.monotonic()
                self._save(job["job_id"], {key: job[key] for key in ("total", "processed", "accepted", "rejected",
                                                                      "rejected_reasons")}, publish_state=True)

        def progress(what: str, key: Any, value: Any) -> None:
            if what == "total":
                job["total"] = int(value)
                save(force=True)
                return
            index = job["processed"]
            job["processed"] += 1
            if what == "rejected":
                job["rejected"] += 1
                code = reject_code(value)
                job["rejected_reasons"][code] = job["rejected_reasons"].get(code, 0) + 1
                self._progress(job, {"index": index, "outcome": "rejected", "reason": code})
            else:
                job["accepted"] += 1
                statuses = [result.get("status") for result in value]
                self._progress(job, {"index": index, "claim_id": key, "outcome": "accepted",
                                     "failed": statuses.count("FAIL"), "unable": statuses.count("UNABLE_TO_ASSESS"),
                                     "passed": statuses.count("PASS")})
            save()

        token = ingest_progress.set(progress)
        try:
            response = self.ingestion.ingest(kind, request, job["owner_actor"])
        finally:
            ingest_progress.reset(token)
        if job["processed"] == 0:
            # The ingestion cache answered (the same upload under the same rules): nothing was
            # evaluated or audited again; report its records from the stored result.
            evaluations = response.get("evaluations", {})
            progress("total", None, len(response.get("claims", [])) + len(response.get("rejected", [])))
            for item in response.get("rejected", []):
                progress("rejected", item.get("index"), item.get("reason"))
            for claim in response.get("claims", []):
                progress("accepted", claim["claim_id"], evaluations.get(claim["claim_id"], []))
        job["result_key"] = self.ingestion.cache_key(self.ingestion.upload_fingerprint(kind, request))
        save(force=True)

    # ================================================================ the explanation job

    def _run_explain(self, job: dict[str, Any]) -> None:
        claim_ids = job["request"]["claim_ids"]
        job["total"] = len(claim_ids)
        self._save(job["job_id"], {"total": job["total"]}, publish_state=True)
        provider, label = self.explanations.model_provider(self.model_timeout)
        caller = keyed_hash("caller", job["owner_actor"])
        rules_config = self.ingestion.claims_service.rules_config
        for index, claim_id in enumerate(claim_ids):
            try:
                claim = self.ingestion.store.claim(claim_id)["claim"]
            except ApiProblem:
                job["processed"] += 1
                job["rejected"] += 1
                self._progress(job, {"index": index, "outcome": "rejected", "reason": "claim_not_found"})
                continue
            findings = [f for f in baseline(claim, rules_config) if f["status"] in NEEDS_EXPLAINING]
            for finding in findings:
                rule = self.explanations.rules.get(finding["rule_id"])
                if rule is None:
                    continue
                if self._explain_finding(job, claim, finding, rule, provider, label, caller, rules_config):
                    job["explained_llm"] += 1
                else:
                    job["explained_fallback"] += 1
            job["processed"] += 1
            job["accepted"] += 1
            statuses = [finding["status"] for finding in findings]
            self._progress(job, {"index": index, "claim_id": claim_id, "outcome": "explained",
                                 "failed": statuses.count("FAIL"), "unable": statuses.count("UNABLE_TO_ASSESS")})
            self._save(job["job_id"], {key: job[key] for key in ("processed", "accepted", "rejected", "explained_llm",
                                                                  "explained_fallback")}, publish_state=True)

    def _explain_finding(self, job, claim, finding, rule, provider, label, caller, rules_config) -> bool:
        """The fallback first (stored, announced), then the guarded model explanation as an upgrade.
        True when the model's explanation passed the guards and replaced the fallback."""
        claim_id, rule_id = claim["claim_id"], finding["rule_id"]
        fallback = deterministic_fallback(finding, rule)
        quality = self.explanations.record(claim, rule_id, finding, fallback, "engine", "fallback", True)
        # Stored as POST /api/v1/explanations answers, so the claim page shows it the same way.
        self._store_explanation(job, claim, rule_id, "fallback", {
            **fallback, "provider": "engine", "fallback_used": True, "assessment": quality}, rules_config)
        if provider is None:
            return False
        if self.limiter is not None:
            try:
                allowed, _ = self.limiter.allow("explanation", caller)
            except DatabaseUnavailable:
                allowed = False
            if not allowed:
                return False  # the account's explanation budget is used up: the fallback stays
        try:
            explanation = validate_explanation(provider.explain(finding, rule), finding)
        except Exception:  # unavailable, timed out (model_timeout), or refused by the guards
            return False
        quality = self.explanations.record(claim, rule_id, finding, explanation, label, "llm", False)
        self._store_explanation(job, claim, rule_id, "llm", {
            **explanation, "provider": label, "fallback_used": False, "assessment": quality}, rules_config)
        return True

    def _store_explanation(self, job, claim, rule_id, source, explanation, rules_config) -> None:
        claim_id = claim["claim_id"]
        with self.sql.transaction() as db:
            db.execute(
                "INSERT INTO claim_explanations (claim_id, rule_id, source, claim_sha256, rules_version, explanation, job_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, now()) ON CONFLICT (claim_id, rule_id) DO UPDATE SET source = excluded.source, "
                "claim_sha256 = excluded.claim_sha256, rules_version = excluded.rules_version, explanation = excluded.explanation, "
                "job_id = excluded.job_id, created_at = excluded.created_at",
                (claim_id, rule_id, source, ReviewWorkflowService.claim_sha256(claim), rules_version(rules_config),
                 seal_json(explanation, f"explanations/{claim_id}/{rule_id}"), job["job_id"]))
            try:
                publish(db, "explanation.stage", f"claim:{claim_id}",
                        {"claim_id": claim_id, "rule_id": rule_id, "source": source, "job_id": job["job_id"]},
                        claim_id=claim_id, job_id=job["job_id"])
            except Exception:  # a claim id that is not id-shaped: stored, just not announced
                log.warning("No live event for an explanation of a claim whose id is not id-shaped")

    # ================================================================ stored explanations

    def explanations_for(self, claim_id: str) -> list[dict[str, Any]]:
        stored = self.ingestion.store.claim(claim_id)["claim"]
        current_claim = ReviewWorkflowService.claim_sha256(stored)
        current_rules = rules_version(self.ingestion.claims_service.rules_config)
        rows = self.sql.query("SELECT rule_id, source, claim_sha256, rules_version, explanation, job_id, created_at "
                              "FROM claim_explanations WHERE claim_id = ? ORDER BY rule_id", (claim_id,))
        return [{
            "rule_id": row[0], "source": row[1], "job_id": row[5], "created_at": _iso(row[6]),
            "current": row[2] == current_claim and row[3] == current_rules,
            "explanation": unseal_json(row[4], f"explanations/{claim_id}/{row[0]}"),
        } for row in rows]

    def summary(self, claim_ids: list[str]) -> dict[str, dict[str, int]]:
        if not claim_ids:
            return {}
        marks = ", ".join("?" for _ in claim_ids)
        rows = self.sql.query(f"SELECT claim_id, source, count(*) FROM claim_explanations WHERE claim_id IN ({marks}) "
                              "GROUP BY claim_id, source", tuple(claim_ids))
        result: dict[str, dict[str, int]] = {}
        for claim_id, source, count in rows:
            result.setdefault(claim_id, {"llm": 0, "fallback": 0})[source] = int(count)
        return result


def public(job: dict[str, Any], *, with_owner: bool) -> dict[str, Any]:
    """What GET /api/v1/jobs returns for a job: no request content, no internal keys."""
    shown = {key: job[key] for key in ("job_id", "kind", "state", "total", "processed", "accepted", "rejected",
                                       "explained_llm", "explained_fallback", "rejected_reasons", "failure",
                                       "created_at", "started_at", "finished_at")}
    shown["failure_message"] = FAILURE_TEXT.get(job.get("failure") or "")
    shown["location"] = f"/api/v1/jobs/{job['job_id']}"
    if with_owner:
        shown["owner"] = job["owner_actor"]
    return shown

