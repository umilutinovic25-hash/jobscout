"""Autonomous sourcing: search poslovi-mcp, dedupe against the DB, analyze what's new."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Set

from poslovi_mcp import boards
from poslovi_mcp.models import JobDetails

from . import analyzer
from .config import DB_PATH, load_cv
from .db import Database


def _posting_text(details: JobDetails) -> str:
    parts = [f"{details.title} at {details.company}"]
    if details.location:
        parts.append(f"Location: {details.location}")
    if details.employment_type:
        parts.append(f"Employment type: {details.employment_type}")
    if details.apply_by:
        parts.append(f"Apply by: {details.apply_by}")
    if details.qualifications:
        parts.append("Qualifications:\n" + "\n".join(f"- {q}" for q in details.qualifications))
    parts.append(details.description)
    return "\n\n".join(parts)


@dataclass
class DiscoveryReport:
    found: int = 0
    skipped_seen: int = 0
    analyzed: int = 0
    failed: int = 0
    cost: float = 0.0
    new_job_ids: List[int] = field(default_factory=list)


def run_discovery(queries: List[str], board: str = "all", pages: int = 1) -> DiscoveryReport:
    """Search, dedupe, fetch, and analyze new postings for each query. Reuses the same
    extract -> match -> store flow as `jobscout add`."""
    report = DiscoveryReport()
    db = Database(DB_PATH)
    cv = load_cv()
    seen_urls: Set[str] = set()

    for query in queries:
        for page in range(1, pages + 1):
            jobs = boards.search_all(query, page=page) if board == "all" else boards.search(query, board=board, page=page)
            for job in jobs:
                report.found += 1
                if job.url in seen_urls:
                    continue
                seen_urls.add(job.url)
                existing = db.find_by_url(job.url)
                if existing and existing.get("title"):
                    # Already successfully analyzed — skip. A row with no title means a
                    # prior analysis attempt failed; retry it instead of skipping forever.
                    report.skipped_seen += 1
                    continue

                try:
                    details = boards.fetch_details(job.url)
                    text = _posting_text(details)
                    job_id = existing["id"] if existing else db.insert_job(job.url, text)
                    if existing:
                        db.update_job(job_id, source_text=text)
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
                    report.analyzed += 1
                    report.cost += usage.cost
                    report.new_job_ids.append(job_id)
                except Exception as exc:
                    report.failed += 1
                    print(f"  ! failed to analyze {job.url}: {exc}")

    return report
