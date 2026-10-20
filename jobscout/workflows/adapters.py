"""Offline P0 model adapter; no network or private CV access is involved."""
from __future__ import annotations

import re
import os
from typing import Any, Protocol

from .repository import WorkflowDB


class ModelAdapter(Protocol):
    def extract(self, posting_text: str) -> dict[str, Any]: ...
    def match(self, extraction: dict[str, Any], cv_text: str) -> dict[str, Any]: ...


def _value(text: str, label: str, default: str = "unspecified") -> str:
    match = re.search(rf"(?im)^\s*{re.escape(label)}\s*:\s*(.+?)\s*$", text)
    return match.group(1).strip() if match else default


def _bullets(text: str, heading: str) -> list[str]:
    match = re.search(rf"(?is){re.escape(heading)}\s*:\s*(.*?)(?:\n\s*\w[\w ]*\s*:|\Z)", text)
    if not match:
        return []
    return [line.strip(" -*\t") for line in match.group(1).splitlines() if line.strip(" -*\t")]


class OfflineAdapter:
    """Deterministic synthetic adapter with durable call counters."""

    def __init__(self, db: WorkflowDB):
        self.db = db

    def extract(self, posting_text: str) -> dict[str, Any]:
        self.db.fake_call("extract")
        if os.getenv("JOBSCOUT_OFFLINE_INVALID_NODE") == "extract":
            return {"invalid": True}
        title = _value(posting_text, "Title")
        company = _value(posting_text, "Company")
        requirements = _bullets(posting_text, "Requirements")
        nice_to_have = _bullets(posting_text, "Nice to have")
        return {
            "title": title,
            "company": company,
            "location": _value(posting_text, "Location"),
            "remote": _value(posting_text, "Remote"),
            "seniority": _value(posting_text, "Seniority"),
            "salary": _value(posting_text, "Salary"),
            "visa_sponsorship": _value(posting_text, "Visa sponsorship"),
            "requirements": requirements,
            "nice_to_have": nice_to_have,
            "language": _value(posting_text, "Language", "en"),
        }

    def match(self, extraction: dict[str, Any], cv_text: str) -> dict[str, Any]:
        self.db.fake_call("match")
        if os.getenv("JOBSCOUT_OFFLINE_INVALID_NODE") == "match":
            return {"invalid": True}
        cv_lower = cv_text.lower()
        requirements = extraction.get("requirements", [])
        matched = [req for req in requirements if req.lower() in cv_lower]
        gaps = [req for req in requirements if req not in matched]
        score = round(100 * len(matched) / len(requirements)) if requirements else 50
        points = [f"Evidence for {req}: {req}" for req in matched[:5]]
        verdict = "Strong fit" if score >= 70 else "Potential fit with gaps"
        return {
            "score": score,
            "verdict": verdict,
            "matched_skills": matched,
            "gaps": gaps,
            "talking_points": points,
        }
