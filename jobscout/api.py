"""Minimal FastAPI layer over the same pipeline (dashboard backend for iteration 2).

Run locally with: JOBSCOUT_LOCAL_NO_AUTH=1 .venv/bin/uvicorn jobscout.api:app --reload
See jobscout/auth.py for token authentication.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import analyzer
from .auth import LOCAL_OWNER, LOCAL_ROLE, current_principal
from .config import DB_PATH, load_cv
from .db import STATUSES, Database
from .scraper import ScrapeError, fetch_job_text
from .workflows.config import (
    MAX_CLARIFICATION_CHARS,
    MAX_INPUT_CHARS,
    WORKER_HEARTBEAT_STALE_SECONDS,
    WorkflowPaths,
)
from .workflows.backend import postgres_dsn, postgres_schema_version
from .workflows.repository import ApprovalConflict, IdempotencyConflict, NotFound
from .workflows.service import WorkflowService
from .workflows.review_ui import render_review_page
from .workflows.observability import prometheus_metrics

app = FastAPI(title="JobScout", version="0.1.0")


OPERATOR_ROLES = {"operator", LOCAL_ROLE}
APPROVER_ROLES = {"approver", LOCAL_ROLE}


def _job_owner(principal: dict[str, str] = Depends(current_principal)) -> dict[str, str]:
    """The job tracker is one person's database, so only its owner may use it."""
    if principal["owner"] != LOCAL_OWNER:
        raise HTTPException(403, "the job tracker belongs to another owner")
    return principal


def _operator(principal: dict[str, str] = Depends(_job_owner)) -> dict[str, str]:
    if principal["role"] not in OPERATOR_ROLES:
        raise HTTPException(403, "principal role cannot change jobs")
    return principal


def _owned_run(service: WorkflowService, run_id: str, principal: dict[str, str]) -> dict:
    run = service.get_run(run_id)
    if not run:
        raise HTTPException(404, f"no run {run_id}")
    if run["owner"] != principal["owner"]:
        raise HTTPException(403, "principal does not own this run")
    return run


def _db() -> Database:
    return Database(DB_PATH)


@app.get("/health/live")
def health_live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready() -> dict[str, Any]:
    configured_postgres = postgres_dsn()
    if configured_postgres:
        try:
            schema_version = postgres_schema_version(configured_postgres)
        except Exception as exc:
            raise HTTPException(503, f"workflow PostgreSQL is not ready: {exc}") from exc
        if schema_version is None:
            raise HTTPException(503, "workflow PostgreSQL schema is not initialized")
        return {"status": "ready", "workflow_db": "postgres", "schema_version": schema_version}
    paths = WorkflowPaths.from_env()
    if not os.access(paths.data_dir, os.W_OK):
        raise HTTPException(503, "workflow data directory is not writable")
    if not paths.workflow_db.exists():
        return {"status": "ready", "workflow_db": "not_initialized"}
    try:
        readonly_uri = f"file:{paths.workflow_db}?mode=ro"
        with sqlite3.connect(readonly_uri, uri=True, timeout=5) as connection:
            connection.execute("SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise HTTPException(503, f"workflow database is not ready: {exc}") from exc
    heartbeat = None
    with sqlite3.connect(readonly_uri, uri=True, timeout=5) as connection:
        connection.row_factory = sqlite3.Row
        try:
            heartbeat_row = connection.execute(
                "SELECT worker_id, pid, state, active_command_id, last_seen_at "
                "FROM worker_heartbeats ORDER BY last_seen_at DESC LIMIT 1"
            ).fetchone()
            heartbeat = dict(heartbeat_row) if heartbeat_row else None
        except sqlite3.Error:
            heartbeat = None
    payload: dict[str, Any] = {"status": "ready", "workflow_db": "ok"}
    if heartbeat:
        heartbeat_time = datetime.fromisoformat(heartbeat["last_seen_at"])
        heartbeat["age_seconds"] = max(
            0.0, (datetime.now(timezone.utc) - heartbeat_time).total_seconds()
        )
        heartbeat["fresh"] = heartbeat["age_seconds"] <= WORKER_HEARTBEAT_STALE_SECONDS
        payload["worker"] = heartbeat
    return payload


@app.get("/metrics", response_class=Response, dependencies=[Depends(current_principal)])
def metrics() -> Response:
    return Response(prometheus_metrics(WorkflowPaths.from_env()), media_type="text/plain; version=0.0.4")


class AddJobRequest(BaseModel):
    url: Optional[str] = None
    text: Optional[str] = None


class StatusRequest(BaseModel):
    status: str


class RunRequest(BaseModel):
    workflow: str = "job_analysis_v1"
    posting_text: str = Field(min_length=1, max_length=MAX_INPUT_CHARS)
    cv_text: str = Field(min_length=1, max_length=MAX_INPUT_CHARS)


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    expected_request_version: int = Field(ge=1)
    reason: Optional[str] = Field(default=None, max_length=2000)


class ReconciliationResolutionRequest(BaseModel):
    resolution: Literal["verified_success", "verified_not_executed", "unresolved"]
    expected_request_version: int = Field(ge=1)
    reason: Optional[str] = Field(default=None, max_length=2000)
    provider_ref: Optional[str] = Field(default=None, max_length=500)
    output: Optional[dict[str, Any]] = None


class ClarificationResponseRequest(BaseModel):
    response: str = Field(min_length=1, max_length=MAX_CLARIFICATION_CHARS)
    expected_request_version: int = Field(ge=1)
    reason: Optional[str] = Field(default=None, max_length=2000)


def _workflow_service() -> WorkflowService:
    # Resolve on each request so tests and separate local demos can choose a fresh data dir.
    return WorkflowService(WorkflowPaths.from_env())


@app.get("/jobs", dependencies=[Depends(_job_owner)])
def list_jobs(status: Optional[str] = None):
    return _db().list_jobs(status=status)


@app.get("/jobs/{job_id}", dependencies=[Depends(_job_owner)])
def get_job(job_id: int):
    job = _db().get_job(job_id)
    if not job:
        raise HTTPException(404, f"no job #{job_id}")
    return job


@app.post("/jobs", dependencies=[Depends(_operator)])
def add_job(req: AddJobRequest):
    if req.text:
        text, url = req.text, req.url
    elif req.url:
        try:
            text = fetch_job_text(req.url)
        except ScrapeError as exc:
            raise HTTPException(422, str(exc))
        url = req.url
    else:
        raise HTTPException(422, "provide url or text")

    cv = load_cv()
    db = _db()
    job_id = db.insert_job(url, text)
    posting, match, usage = analyzer.analyze(text, cv)
    db.update_job(
        job_id,
        title=posting.title, company=posting.company, location=posting.location,
        remote=posting.remote, seniority=posting.seniority, salary=posting.salary,
        visa_sponsorship=posting.visa_sponsorship,
        requirements=posting.requirements, nice_to_have=posting.nice_to_have,
        match_score=match.score, match_verdict=match.verdict,
        matched_skills=match.matched_skills, gaps=match.gaps,
        talking_points=match.talking_points,
    )
    db.add_usage(job_id, usage.tokens_in, usage.tokens_out, usage.cost)
    return db.get_job(job_id)


@app.patch("/jobs/{job_id}/status", dependencies=[Depends(_operator)])
def set_status(job_id: int, req: StatusRequest):
    db = _db()
    if not db.get_job(job_id):
        raise HTTPException(404, f"no job #{job_id}")
    if req.status not in STATUSES:
        raise HTTPException(422, f"status must be one of {STATUSES}")
    db.set_status(job_id, req.status)
    return db.get_job(job_id)


@app.post("/runs", status_code=202)
def create_run(
    req: RunRequest, response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    principal: dict[str, str] = Depends(current_principal),
):
    if principal["role"] not in OPERATOR_ROLES:
        raise HTTPException(403, "principal role cannot create runs")
    try:
        payload, _ = _workflow_service().create_run(
            req.model_dump(), idempotency_key, owner=principal["owner"]
        )
    except IdempotencyConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Location"] = f"/runs/{payload['run_id']}"
    return payload


@app.get("/runs/{run_id}")
def get_run(run_id: str, principal: dict[str, str] = Depends(current_principal)):
    # Input contents are intentionally absent from the status projection.
    return _owned_run(_workflow_service(), run_id, principal)


@app.get("/runs/{run_id}/result")
def get_run_result(run_id: str, principal: dict[str, str] = Depends(current_principal)):
    service = _workflow_service()
    run = _owned_run(service, run_id, principal)
    result = service.get_result(run_id)
    if run["status"] != "completed" or result is None:
        raise HTTPException(409, "run has no completed result")
    return result


@app.get("/runs/{run_id}/events")
def get_run_events(
    run_id: str, after: int = 0, principal: dict[str, str] = Depends(current_principal)
):
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    return {"events": service.get_events(run_id, after)}


@app.post("/runs/{run_id}/retry", status_code=202)
def retry_run(run_id: str, principal: dict[str, str] = Depends(current_principal)):
    if principal["role"] not in OPERATOR_ROLES:
        raise HTTPException(403, "principal role cannot retry runs")
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    try:
        return service.retry(run_id)
    except NotFound as exc:
        raise HTTPException(404, f"no run {run_id}") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/runs/{run_id}/cancel", status_code=202)
def cancel_run(run_id: str, principal: dict[str, str] = Depends(current_principal)):
    if principal["role"] not in OPERATOR_ROLES:
        raise HTTPException(403, "principal role cannot cancel runs")
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    try:
        return service.cancel(run_id)
    except NotFound as exc:
        raise HTTPException(404, f"no run {run_id}") from exc


@app.get("/runs/{run_id}/requests")
def get_run_requests(run_id: str, principal: dict[str, str] = Depends(current_principal)):
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    return {"requests": service.get_requests(run_id)}


@app.get("/review/{run_id}", response_class=HTMLResponse)
def review_page(run_id: str, principal: dict[str, str] = Depends(current_principal)) -> HTMLResponse:
    service = _workflow_service()
    run = _owned_run(service, run_id, principal)
    requests = service.get_requests(run_id)
    artifacts = {
        request["artifact_id"]: service.get_artifact(request["artifact_id"])
        for request in requests
        if request.get("artifact_id")
    }
    page = render_review_page(
        run,
        requests,
        artifacts,
        can_decide=principal["role"] in APPROVER_ROLES,
    )
    return HTMLResponse(page)


@app.post("/review/{run_id}/approvals/{request_id}", status_code=303)
async def submit_review_approval(
    run_id: str,
    request_id: str,
    request: Request,
    principal: dict[str, str] = Depends(current_principal),
):
    if principal["role"] not in APPROVER_ROLES:
        raise HTTPException(403, "principal role cannot decide approvals")
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    form = await request.form()
    try:
        decision_request = ApprovalDecisionRequest.model_validate(
            {
                "decision": form.get("decision"),
                "expected_request_version": form.get("expected_request_version"),
                "reason": form.get("reason") or None,
            }
        )
        idempotency_key = str(form.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise ValueError("idempotency_key is required")
        service.decide_approval(
            run_id=run_id,
            request_id=request_id,
            idempotency_key=idempotency_key,
            decision=decision_request.decision,
            reason=decision_request.reason,
            expected_request_version=decision_request.expected_request_version,
            owner=principal["owner"],
            actor=principal["actor"],
            role=principal["role"],
        )
    except NotFound as exc:
        raise HTTPException(404, "request not found") from exc
    except (ApprovalConflict, IdempotencyConflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return RedirectResponse(f"/review/{run_id}", status_code=303)


@app.post("/runs/{run_id}/approvals/{request_id}/decision", status_code=202)
def decide_approval(
    run_id: str,
    request_id: str,
    req: ApprovalDecisionRequest,
    response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    principal: dict[str, str] = Depends(current_principal),
):
    if principal["role"] not in APPROVER_ROLES:
        raise HTTPException(403, "principal role cannot decide approvals")
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    try:
        payload, _ = service.decide_approval(
            run_id=run_id, request_id=request_id, idempotency_key=idempotency_key,
            decision=req.decision, reason=req.reason,
            expected_request_version=req.expected_request_version,
            owner=principal["owner"], actor=principal["actor"], role=principal["role"],
        )
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ApprovalConflict, IdempotencyConflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Location"] = f"/runs/{run_id}/requests"
    return payload


@app.post("/runs/{run_id}/reconciliations/{request_id}/resolution", status_code=202)
def resolve_reconciliation(
    run_id: str,
    request_id: str,
    req: ReconciliationResolutionRequest,
    response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    principal: dict[str, str] = Depends(current_principal),
):
    if principal["role"] not in APPROVER_ROLES:
        raise HTTPException(403, "principal role cannot resolve reconciliations")
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    try:
        payload, _ = service.decide_reconciliation(
            run_id=run_id, request_id=request_id, idempotency_key=idempotency_key,
            resolution=req.resolution, reason=req.reason,
            expected_request_version=req.expected_request_version,
            provider_ref=req.provider_ref, output=req.output,
            owner=principal["owner"], actor=principal["actor"], role=principal["role"],
        )
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ApprovalConflict, IdempotencyConflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Location"] = f"/runs/{run_id}/requests"
    return payload


@app.post("/runs/{run_id}/clarifications/{request_id}/response", status_code=202)
def respond_clarification(
    run_id: str,
    request_id: str,
    req: ClarificationResponseRequest,
    response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    principal: dict[str, str] = Depends(current_principal),
):
    if principal["role"] not in OPERATOR_ROLES:
        raise HTTPException(403, "principal role cannot answer clarifications")
    service = _workflow_service()
    _owned_run(service, run_id, principal)
    try:
        payload, _ = service.respond_clarification(
            run_id=run_id, request_id=request_id, idempotency_key=idempotency_key,
            response_text=req.response, reason=req.reason,
            expected_request_version=req.expected_request_version,
            owner=principal["owner"], actor=principal["actor"], role=principal["role"],
        )
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ApprovalConflict, IdempotencyConflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Location"] = f"/runs/{run_id}/requests"
    return payload
