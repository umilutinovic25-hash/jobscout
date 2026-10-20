"""Low-cardinality operational metrics for the local workflow runtime."""
from __future__ import annotations

import sqlite3
import os
from pathlib import Path
from typing import Iterable

from .config import WorkflowPaths


def _query_counts(connection: sqlite3.Connection, query: str) -> Iterable[tuple[str, int]]:
    return ((str(row[0]), int(row[1])) for row in connection.execute(query).fetchall())


def prometheus_metrics(paths: WorkflowPaths) -> str:
    """Return a small Prometheus-compatible snapshot without run-id labels."""
    configured_postgres = os.getenv("JOBSCOUT_POSTGRES_DSN", "").strip()
    if configured_postgres:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover - optional deployment path
            raise RuntimeError(
                "PostgreSQL support is optional; install with `uv sync --extra postgres`"
            ) from exc
        with psycopg.connect(configured_postgres, row_factory=dict_row, connect_timeout=5) as connection:
            statuses = {
                str(row["status"]): int(row["count"])
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM workflow_runs GROUP BY status"
                ).fetchall()
            }
            attempts = {
                str(row["node"]): int(row["count"])
                for row in connection.execute(
                    "SELECT node, COUNT(*) AS count FROM call_attempts GROUP BY node"
                ).fetchall()
            }
            unknown_tools = connection.execute(
                "SELECT COUNT(*) AS count FROM tool_invocations WHERE status='outcome_unknown'"
            ).fetchone()["count"]
            heartbeat = connection.execute(
                "SELECT COUNT(*) AS count FROM worker_heartbeats"
            ).fetchone()["count"]
    elif not paths.workflow_db.exists():
        return (
            "# HELP jobscout_workflow_db_ready Whether the workflow DB exists.\n"
            "# TYPE jobscout_workflow_db_ready gauge\n"
            "jobscout_workflow_db_ready 0\n"
        )
    else:
        with sqlite3.connect(str(paths.workflow_db), timeout=5) as connection:
            statuses = dict(_query_counts(connection, "SELECT status, COUNT(*) FROM workflow_runs GROUP BY status"))
            attempts = dict(_query_counts(connection, "SELECT node, COUNT(*) FROM call_attempts GROUP BY node"))
            unknown_tools = connection.execute(
                "SELECT COUNT(*) FROM tool_invocations WHERE status='outcome_unknown'"
            ).fetchone()[0]
            heartbeat = connection.execute("SELECT COUNT(*) FROM worker_heartbeats").fetchone()[0]

    lines = [
        "# HELP jobscout_workflow_db_ready Whether the workflow DB is readable.",
        "# TYPE jobscout_workflow_db_ready gauge",
        "jobscout_workflow_db_ready 1",
        "# HELP jobscout_runs Number of runs by lifecycle status.",
        "# TYPE jobscout_runs gauge",
    ]
    for status, count in sorted(statuses.items()):
        lines.append(f'jobscout_runs{{status="{status}"}} {count}')
    lines.extend(
        [
            "# HELP jobscout_call_attempts_total Durable model/provider attempts by node.",
            "# TYPE jobscout_call_attempts_total counter",
        ]
    )
    for node, count in sorted(attempts.items()):
        lines.append(f'jobscout_call_attempts_total{{node="{node}"}} {count}')
    lines.extend(
        [
            "# HELP jobscout_tool_outcome_unknown_total Tool effects awaiting reconciliation.",
            "# TYPE jobscout_tool_outcome_unknown_total gauge",
            f"jobscout_tool_outcome_unknown_total {int(unknown_tools)}",
            "# HELP jobscout_worker_heartbeat_rows Number of known worker heartbeat rows.",
            "# TYPE jobscout_worker_heartbeat_rows gauge",
            f"jobscout_worker_heartbeat_rows {int(heartbeat)}",
        ]
    )
    return "\n".join(lines) + "\n"
