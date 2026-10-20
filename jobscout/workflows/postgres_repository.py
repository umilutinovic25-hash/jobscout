"""PostgreSQL implementation of the existing durable domain repository.

The public methods intentionally come from ``WorkflowDB`` so domain and worker
code share one contract. This adapter is opt-in and only imports psycopg when a
PostgreSQL DSN is actually used.
"""
from __future__ import annotations

import json
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .postgres_schema import apply_postgres_schema
from .repository import WorkflowDB


class PostgresRow(dict[str, Any]):
    """Dict row compatible with the small amount of SQLite index access used."""

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _normalize_row(row: Any) -> PostgresRow | None:
    if row is None:
        return None
    normalized: dict[str, Any] = {}
    for key, value in dict(row).items():
        if isinstance(value, uuid.UUID):
            value = str(value)
        if key.endswith("_json") and value is not None and not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        normalized[key] = value
    return PostgresRow(normalized)


class PostgresCursor:
    def __init__(self, cursor: Any):
        self._cursor = cursor

    def fetchone(self) -> PostgresRow | None:
        return _normalize_row(self._cursor.fetchone())

    def fetchall(self) -> list[PostgresRow]:
        return [_normalize_row(row) for row in self._cursor.fetchall()]  # type: ignore[misc]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


_QUESTION_MARK = re.compile(r"\?")


def _rewrite_sql(query: str) -> str:
    query = query.replace(
        "INSERT OR IGNORE INTO step_results", "INSERT INTO step_results"
    )
    if query.lstrip().startswith("INSERT INTO step_results") and "ON CONFLICT" not in query:
        query = query.rstrip().rstrip(";") + (
            " ON CONFLICT (run_id, node, input_revision, node_version) DO NOTHING"
        )
    return _QUESTION_MARK.sub("%s", query)


def _adapt_params(params: Any) -> Any:
    if params is None:
        return None
    try:
        from psycopg.types.json import Jsonb
    except ImportError:  # pragma: no cover - only reached with a broken extra
        return params

    def adapt(value: Any) -> Any:
        if isinstance(value, str) and re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}",
            value,
        ):
            return uuid.UUID(value)
        if isinstance(value, str) and value[:1] in {"{", "["}:
            try:
                return Jsonb(json.loads(value))
            except json.JSONDecodeError:
                return value
        return value

    if isinstance(params, tuple):
        return tuple(adapt(value) for value in params)
    if isinstance(params, list):
        return [adapt(value) for value in params]
    return params


class PostgresConnection:
    def __init__(self, connection: Any):
        self.raw = connection

    def execute(self, query: str, params: Any = None) -> PostgresCursor:
        cursor = self.raw.execute(_rewrite_sql(query), _adapt_params(params))
        return PostgresCursor(cursor)

    def cursor(self) -> PostgresCursor:
        return PostgresCursor(self.raw.cursor())

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw, name)


class PostgresWorkflowDB(WorkflowDB):
    """Run the durable domain repository against PostgreSQL."""

    def __init__(self, dsn: str):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover - optional deployment path
            raise RuntimeError(
                "PostgreSQL support is optional; install with `uv sync --extra postgres`"
            ) from exc
        self.path = Path("postgres-workflow")
        raw = psycopg.connect(dsn, row_factory=dict_row)
        self.conn = PostgresConnection(raw)
        apply_postgres_schema(raw)

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[PostgresConnection]:
        del immediate  # PostgreSQL serializes these short domain transactions normally.
        with self.conn.raw.transaction():
            yield self.conn
