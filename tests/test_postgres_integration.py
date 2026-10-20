"""Opt-in PostgreSQL contract checks.

The default suite never needs a database server. Set
JOBSCOUT_POSTGRES_TEST_DSN to run this against a disposable PostgreSQL
database (the test creates and drops an isolated schema).
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest

from jobscout.workflows.postgres_schema import apply_postgres_schema
from jobscout.workflows.config import WorkflowPaths
from jobscout.workflows.service import WorkflowService
from jobscout.workflows.worker import WorkflowWorker


@pytest.mark.integration
def test_postgres_schema_migrates_and_enforces_immutable_snapshots():
    dsn = os.getenv("JOBSCOUT_POSTGRES_TEST_DSN")
    if not dsn:
        pytest.skip("set JOBSCOUT_POSTGRES_TEST_DSN for the PostgreSQL smoke test")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql

    schema_name = f"jobscout_test_{uuid.uuid4().hex}"
    with psycopg.connect(dsn) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
        connection.execute(
            sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema_name))
        )
        try:
            apply_postgres_schema(connection)
            apply_postgres_schema(connection)
            versions = connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            assert [row[0] for row in versions] == [1, 2]

            run_id = uuid.uuid4()
            timestamp = datetime.now(timezone.utc)
            connection.execute(
                """
                INSERT INTO workflow_runs
                    (id, thread_id, owner, workflow, status, current_node,
                     workflow_version, schema_version, prompt_version,
                     model_config_version, policy_version, created_at, updated_at)
                VALUES (%s, %s, 'integration', 'job_analysis_v1', 'queued', 'queued',
                        'test', 'test', 'test', 'test', 'test', %s, %s)
                """,
                (run_id, uuid.uuid4(), timestamp, timestamp),
            )
            snapshot_id = uuid.uuid4()
            connection.execute(
                """
                INSERT INTO input_snapshots
                    (id, run_id, owner, kind, content, content_hash, version, created_at)
                VALUES (%s, %s, 'integration', 'cv', 'synthetic', 'hash', 1, %s)
                """,
                (snapshot_id, run_id, timestamp),
            )
            with pytest.raises(psycopg.Error):
                connection.execute(
                    "UPDATE input_snapshots SET content='changed' WHERE id=%s",
                    (snapshot_id,),
                )
            connection.rollback()
        finally:
            connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema_name))
            )
            connection.commit()


@pytest.mark.integration
def test_postgres_backend_runs_the_offline_workflow(tmp_path, monkeypatch):
    dsn = os.getenv("JOBSCOUT_POSTGRES_TEST_DSN")
    if not dsn:
        pytest.skip("set JOBSCOUT_POSTGRES_TEST_DSN for the PostgreSQL backend smoke test")
    pytest.importorskip("psycopg")
    monkeypatch.setenv("JOBSCOUT_POSTGRES_DSN", dsn)
    paths = WorkflowPaths.from_env(tmp_path)
    service = WorkflowService(paths)
    response, reused = service.create_run(
        {
            "workflow": "job_analysis_v1",
            "posting_text": "Title: Python Engineer\nCompany: Synthetic\nRequirements:\n- Python\n",
            "cv_text": "Python engineer",
        },
        "postgres-backend-smoke",
    )
    assert not reused
    assert WorkflowWorker(paths).run_once() is True
    result = service.get_result(response["run_id"])
    assert result is not None
    assert result["result"]["workflow"] == "job_analysis_v1"
