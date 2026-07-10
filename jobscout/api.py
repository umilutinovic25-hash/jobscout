"""Minimal FastAPI layer over the same pipeline (dashboard backend for iteration 2).

Run with: .venv/bin/uvicorn jobscout.api:app --reload
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import analyzer
from .config import DB_PATH, load_cv
from .db import STATUSES, Database
from .scraper import ScrapeError, fetch_job_text

app = FastAPI(title="JobScout", version="0.1.0")


def _db() -> Database:
    return Database(DB_PATH)


class AddJobRequest(BaseModel):
    url: Optional[str] = None
    text: Optional[str] = None


class StatusRequest(BaseModel):
    status: str


@app.get("/jobs")
def list_jobs(status: Optional[str] = None):
    return _db().list_jobs(status=status)


@app.get("/jobs/{job_id}")
def get_job(job_id: int):
    job = _db().get_job(job_id)
    if not job:
        raise HTTPException(404, f"no job #{job_id}")
    return job


@app.post("/jobs")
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


@app.patch("/jobs/{job_id}/status")
def set_status(job_id: int, req: StatusRequest):
    db = _db()
    if not db.get_job(job_id):
        raise HTTPException(404, f"no job #{job_id}")
    if req.status not in STATUSES:
        raise HTTPException(422, f"status must be one of {STATUSES}")
    db.set_status(job_id, req.status)
    return db.get_job(job_id)
