"""Versioned SQLite migrations for the durable workflow database."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


MIGRATIONS: tuple[tuple[int, str], ...] = (
    (
        1,
        """
        CREATE TABLE workflow_runs (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL,
            workflow TEXT NOT NULL,
            status TEXT NOT NULL,
            outcome TEXT,
            current_node TEXT,
            error TEXT,
            workflow_version TEXT NOT NULL,
            schema_version TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            model_config_version TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            input_revision INTEGER NOT NULL DEFAULT 1,
            checkpoint_ref TEXT,
            cancel_requested_at TEXT,
            llm_attempts_used INTEGER NOT NULL DEFAULT 0,
            llm_attempt_budget INTEGER NOT NULL DEFAULT 8,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT
        );

        CREATE TABLE workflow_commands (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            kind TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            dedupe_key TEXT NOT NULL UNIQUE,
            available_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            processing_started_at TEXT,
            consumed_at TEXT,
            last_error TEXT
        );
        CREATE INDEX workflow_commands_ready
            ON workflow_commands(status, available_at);

        CREATE TABLE request_receipts (
            owner TEXT NOT NULL,
            route TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            body_hash TEXT NOT NULL,
            response_json TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            run_id TEXT REFERENCES workflow_runs(id),
            created_at TEXT NOT NULL,
            PRIMARY KEY(owner, route, idempotency_key)
        );

        CREATE TABLE input_snapshots (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            owner TEXT NOT NULL,
            kind TEXT NOT NULL,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            version INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, kind, version)
        );
        CREATE TRIGGER input_snapshots_immutable_update
        BEFORE UPDATE ON input_snapshots BEGIN
            SELECT RAISE(ABORT, 'input snapshots are immutable');
        END;
        CREATE TRIGGER input_snapshots_immutable_delete
        BEFORE DELETE ON input_snapshots BEGIN
            SELECT RAISE(ABORT, 'input snapshots are immutable');
        END;

        CREATE TABLE step_results (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            node TEXT NOT NULL,
            input_revision INTEGER NOT NULL,
            node_version TEXT NOT NULL,
            output_json TEXT NOT NULL,
            output_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, node, input_revision, node_version)
        );
        CREATE INDEX step_results_lookup
            ON step_results(run_id, node, input_revision, node_version);

        CREATE TABLE call_attempts (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            node TEXT NOT NULL,
            attempt_number INTEGER NOT NULL,
            status TEXT NOT NULL,
            reserved_budget INTEGER NOT NULL DEFAULT 1,
            provider_request_id TEXT,
            tokens_in INTEGER,
            tokens_out INTEGER,
            cost_usd REAL,
            error TEXT,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            UNIQUE(run_id, node, attempt_number)
        );

        CREATE TABLE workflow_results (
            run_id TEXT PRIMARY KEY REFERENCES workflow_runs(id),
            outcome TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE audit_events (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            sequence_no INTEGER NOT NULL,
            actor TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_key TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, sequence_no)
        );
        CREATE INDEX audit_events_timeline
            ON audit_events(run_id, sequence_no);
        CREATE TRIGGER audit_events_append_only_update
        BEFORE UPDATE ON audit_events BEGIN
            SELECT RAISE(ABORT, 'audit events are append-only');
        END;
        CREATE TRIGGER audit_events_append_only_delete
        BEFORE DELETE ON audit_events BEGIN
            SELECT RAISE(ABORT, 'audit events are append-only');
        END;

        CREATE TABLE fake_provider_counters (
            provider TEXT NOT NULL,
            node TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(provider, node)
        );
        """,
    ),
    (
        2,
        """
        CREATE TABLE artifacts (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            kind TEXT NOT NULL,
            version INTEGER NOT NULL,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, kind, version)
        );
        CREATE INDEX artifacts_by_run ON artifacts(run_id, kind, version);
        CREATE TRIGGER artifacts_immutable_update
        BEFORE UPDATE ON artifacts BEGIN
            SELECT RAISE(ABORT, 'artifacts are immutable');
        END;
        CREATE TRIGGER artifacts_immutable_delete
        BEFORE DELETE ON artifacts BEGIN
            SELECT RAISE(ABORT, 'artifacts are immutable');
        END;

        CREATE TABLE human_requests (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            request_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            version INTEGER NOT NULL DEFAULT 1,
            artifact_id TEXT NOT NULL REFERENCES artifacts(id),
            binding_json TEXT NOT NULL,
            preview_json TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            decided_at TEXT,
            decision_id TEXT,
            UNIQUE(run_id, request_key)
        );
        CREATE INDEX human_requests_by_run ON human_requests(run_id, status);

        CREATE TABLE human_decisions (
            id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL REFERENCES human_requests(id),
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            actor TEXT NOT NULL,
            decision TEXT NOT NULL,
            reason TEXT,
            payload_hash TEXT NOT NULL,
            expected_request_version INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(request_id, expected_request_version)
        );
        CREATE TRIGGER human_decisions_immutable_update
        BEFORE UPDATE ON human_decisions BEGIN
            SELECT RAISE(ABORT, 'human decisions are immutable');
        END;
        CREATE TRIGGER human_decisions_immutable_delete
        BEFORE DELETE ON human_decisions BEGIN
            SELECT RAISE(ABORT, 'human decisions are immutable');
        END;
        """,
    ),
    (
        3,
        """
        CREATE TABLE tool_invocations (
            id TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            run_id TEXT NOT NULL REFERENCES workflow_runs(id),
            action_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            tool_version TEXT NOT NULL,
            target_identity TEXT NOT NULL,
            input_hash TEXT NOT NULL,
            input_json TEXT NOT NULL,
            status TEXT NOT NULL,
            provider_ref TEXT,
            output_json TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(owner, action_id),
            UNIQUE(owner, idempotency_key)
        );
        CREATE INDEX tool_invocations_by_run
            ON tool_invocations(run_id, created_at);
        """,
    ),
    (
        4,
        """
        ALTER TABLE human_decisions ADD COLUMN decision_payload_json TEXT;
        """,
    ),
    (
        5,
        """
        ALTER TABLE human_decisions ADD COLUMN actor_role TEXT NOT NULL DEFAULT 'approver';
        """,
    ),
    (
        6,
        """
        CREATE TABLE worker_heartbeats (
            worker_id TEXT PRIMARY KEY,
            pid INTEGER NOT NULL,
            state TEXT NOT NULL,
            active_command_id TEXT,
            last_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX worker_heartbeats_last_seen
            ON worker_heartbeats(last_seen_at);
        """,
    ),
)


@contextmanager
def _migration_lock(path: Path | None) -> Iterator[None]:
    if path is None:
        yield
        return
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def migrate(conn: sqlite3.Connection, lock_path: Path | None = None) -> None:
    with _migration_lock(lock_path):
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {
            int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations")
        }
        for version, sql in MIGRATIONS:
            if version in applied:
                continue
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, datetime('now'))",
                (version,),
            )
        conn.commit()
