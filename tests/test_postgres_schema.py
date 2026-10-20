from pathlib import Path
import uuid

from jobscout.workflows.postgres_schema import (
    POSTGRES_MIGRATIONS,
    POSTGRES_SCHEMA_VERSION,
    render_postgres_schema,
)
from jobscout.workflows.postgres_repository import _normalize_row, _rewrite_sql


ROOT = Path(__file__).resolve().parents[1]
STATIC_SCHEMA = (ROOT / "jobscout" / "workflows" / "postgres_schema.sql").read_text()
COMPOSE = (ROOT / "docker-compose.postgres.yml").read_text()


REQUIRED_TABLES = {
    "workflow_runs",
    "workflow_commands",
    "request_receipts",
    "input_snapshots",
    "step_results",
    "call_attempts",
    "workflow_results",
    "audit_events",
    "fake_provider_counters",
    "artifacts",
    "human_requests",
    "human_decisions",
    "tool_invocations",
}


def test_postgres_contract_is_versioned_and_covers_p0_p1_domain_tables():
    assert POSTGRES_SCHEMA_VERSION == 2
    assert [version for version, _ in POSTGRES_MIGRATIONS] == [1, 2]
    rendered = render_postgres_schema()
    for table in REQUIRED_TABLES:
        assert f"CREATE TABLE {table}" in rendered
        assert f"CREATE TABLE {table}" in STATIC_SCHEMA
    assert "CREATE TABLE IF NOT EXISTS schema_migrations" in rendered
    assert "INSERT INTO schema_migrations(version)" in rendered


def test_postgres_contract_uses_durable_types_constraints_and_append_only_guards():
    rendered = render_postgres_schema()
    assert rendered.count("timestamptz") >= 12
    assert rendered.count("jsonb") >= 8
    assert "PRIMARY KEY (owner, route, idempotency_key)" in rendered
    assert "UNIQUE (run_id, node, input_revision, node_version)" in rendered
    assert "UNIQUE (owner, action_id)" in rendered
    assert "REFERENCES workflow_runs(id)" in rendered
    assert "'waiting_approval'" in rendered
    assert "'cancel_requested'" in rendered
    assert "jobscout_reject_immutable_mutation" in rendered
    assert "CREATE TRIGGER audit_events_append_only_update" in rendered
    assert "CREATE TRIGGER human_decisions_immutable_delete" in rendered


def test_postgres_repository_keeps_existing_string_json_repository_contract():
    run_id = uuid.uuid4()
    row = _normalize_row({"id": run_id, "payload_json": {"ok": True}})
    assert row is not None
    assert row["id"] == str(run_id)
    assert row["payload_json"] == '{"ok":true}'
    assert row[0] == str(run_id)
    rewritten = _rewrite_sql("INSERT OR IGNORE INTO step_results VALUES (?, ?)")
    assert "INSERT INTO step_results" in rewritten
    assert "ON CONFLICT (run_id, node, input_revision, node_version) DO NOTHING" in rewritten
    assert "%s" in rewritten


def test_local_postgres_compose_profile_is_isolated_and_health_checked():
    assert "postgres:16-alpine" in COMPOSE
    assert '"127.0.0.1:54329:5432"' in COMPOSE
    assert "postgres_schema.sql:/docker-entrypoint-initdb.d/001-jobscout-schema.sql:ro" in COMPOSE
    assert "pg_isready -U jobscout -d jobscout" in COMPOSE
    assert "jobscout-postgres-data:/var/lib/postgresql/data" in COMPOSE
