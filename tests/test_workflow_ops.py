"""Offline operational checks for health and consistent workflow backups."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobscout.api import app
from jobscout.workflows.backup import BackupError, backup_data_dir, restore_data_dir
from jobscout.workflows.config import WorkflowPaths
from jobscout.workflows.repository import WorkflowDB
from jobscout.workflows.service import WorkflowService


def test_health_endpoints_use_isolated_workflow_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JOBSCOUT_WORKFLOW_DATA_DIR", str(tmp_path / "workflow"))
    with TestClient(app) as client:
        assert client.get("/health/live").json() == {"status": "ok"}
        assert client.get("/health/ready").json() == {
            "status": "ready", "workflow_db": "not_initialized"
        }


def test_sqlite_backup_restore_uses_consistent_backup_api(tmp_path: Path):
    source_dir = tmp_path / "source"
    backup_dir = tmp_path / "backup"
    restored_dir = tmp_path / "restored"
    paths = WorkflowPaths.from_env(source_dir)
    service = WorkflowService(paths)
    service.create_run(
        {"workflow": "job_analysis_v1", "posting_text": "Synthetic", "cv_text": "Synthetic CV"},
        "backup-test",
    )
    source_db = WorkflowDB(paths.workflow_db)
    source_count = source_db.conn.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0]
    source_db.close()

    manifest = backup_data_dir(source_dir, backup_dir)
    assert "workflow.sqlite3" in manifest["databases"]
    assert (backup_dir / "manifest.json").exists()
    restored = restore_data_dir(backup_dir, restored_dir)
    assert restored == manifest
    restored_db = WorkflowDB(restored_dir / "workflow.sqlite3")
    try:
        assert restored_db.conn.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0] == source_count
    finally:
        restored_db.close()
    with pytest.raises(BackupError):
        restore_data_dir(backup_dir, restored_dir)


def test_health_and_metrics_expose_worker_heartbeat_without_run_id_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "workflow"
    monkeypatch.setenv("JOBSCOUT_WORKFLOW_DATA_DIR", str(data_dir))
    paths = WorkflowPaths.from_env(data_dir)
    db = WorkflowDB(paths.workflow_db)
    try:
        db.record_worker_heartbeat("local-worker", state="idle")
    finally:
        db.close()

    with TestClient(app) as client:
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json()["worker"]["state"] == "idle"
        assert ready.json()["worker"]["fresh"] is True
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert "jobscout_workflow_db_ready 1" in metrics.text
        assert 'jobscout_runs{run_id=' not in metrics.text
        assert "jobscout_worker_heartbeat_rows 1" in metrics.text
