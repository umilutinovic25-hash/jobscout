"""Runtime backend selection; SQLite is the safe offline default."""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Iterator

from langgraph.checkpoint.sqlite import SqliteSaver

from .config import WorkflowPaths
from .repository import WorkflowDB


def postgres_dsn() -> str | None:
    value = os.getenv("JOBSCOUT_POSTGRES_DSN", "").strip()
    return value or None


def open_workflow_db(paths: WorkflowPaths) -> WorkflowDB:
    dsn = postgres_dsn()
    if dsn:
        from .postgres_repository import PostgresWorkflowDB

        return PostgresWorkflowDB(dsn)
    return WorkflowDB(paths.workflow_db)


def postgres_schema_version(dsn: str) -> int | None:
    """Readiness probe for an already-initialized PostgreSQL domain store."""
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:  # pragma: no cover - optional deployment path
        raise RuntimeError(
            "PostgreSQL support is optional; install with `uv sync --extra postgres`"
        ) from exc
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5) as connection:
        row = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1"
        ).fetchone()
    return int(row["version"]) if row else None


@contextmanager
def workflow_checkpointer(paths: WorkflowPaths) -> Iterator[Any]:
    dsn = postgres_dsn()
    if dsn:
        try:
            from langgraph.checkpoint.postgres import PostgresSaver
        except ImportError as exc:  # pragma: no cover - optional deployment path
            raise RuntimeError(
                "PostgreSQL checkpoints are optional; install with `uv sync --extra postgres`"
            ) from exc
        with PostgresSaver.from_conn_string(dsn) as saver:
            saver.setup()
            yield saver
        return
    with SqliteSaver.from_conn_string(str(paths.checkpoint_db)) as saver:
        yield saver
