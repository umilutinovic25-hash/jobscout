"""SQLite persistence for analyzed job postings and application tracking."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT,
    source_text TEXT NOT NULL,
    title TEXT,
    company TEXT,
    location TEXT,
    remote TEXT,
    seniority TEXT,
    salary TEXT,
    visa_sponsorship TEXT,
    requirements TEXT,        -- JSON list
    nice_to_have TEXT,        -- JSON list
    match_score INTEGER,
    match_verdict TEXT,
    matched_skills TEXT,      -- JSON list
    gaps TEXT,                -- JSON list
    talking_points TEXT,      -- JSON list
    cover_letter TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

STATUSES = ["new", "applied", "interview", "offer", "rejected", "skipped"]

JSON_FIELDS = ["requirements", "nice_to_have", "matched_skills", "gaps", "talking_points"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def insert_job(self, url: Optional[str], source_text: str) -> int:
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO jobs (url, source_text, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (url, source_text, now, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        for key in JSON_FIELDS:
            if key in fields and not isinstance(fields[key], str):
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id)
        )
        self.conn.commit()

    def add_usage(self, job_id: int, tokens_in: int, tokens_out: int, cost: float) -> None:
        self.conn.execute(
            "UPDATE jobs SET tokens_in = tokens_in + ?, tokens_out = tokens_out + ?, "
            "cost_usd = cost_usd + ?, updated_at = ? WHERE id = ?",
            (tokens_in, tokens_out, cost, _now(), job_id),
        )
        self.conn.commit()

    def get_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._to_dict(row) if row else None

    def find_by_url(self, url: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM jobs WHERE url = ?", (url,)).fetchone()
        return self._to_dict(row) if row else None

    def list_jobs(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM jobs WHERE status = ? ORDER BY match_score DESC NULLS LAST, id DESC",
                (status,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM jobs ORDER BY match_score DESC NULLS LAST, id DESC"
            ).fetchall()
        return [self._to_dict(r) for r in rows]

    def set_status(self, job_id: int, status: str) -> None:
        if status not in STATUSES:
            raise ValueError(f"Invalid status {status!r}. One of: {', '.join(STATUSES)}")
        self.update_job(job_id, status=status)

    @staticmethod
    def _to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        for key in JSON_FIELDS:
            if d.get(key):
                try:
                    d[key] = json.loads(d[key])
                except (TypeError, ValueError):
                    pass
        return d
