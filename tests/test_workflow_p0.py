"""Offline P0 acceptance tests; every test owns a temporary pair of SQLite files."""
from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobscout.api import app
from jobscout.workflows.config import WorkflowPaths
from jobscout.workflows.repository import IdempotencyConflict, WorkflowDB
from jobscout.workflows.service import WorkflowService
from jobscout.workflows.worker import WorkerAlreadyRunning, WorkflowWorker, worker_lock
from jobscout.workflows.job_analysis import build_graph
from langgraph.checkpoint.sqlite import SqliteSaver


POSTING = """Title: Senior Python Engineer
Company: Synthetic Labs
Location: Belgrade
Remote: hybrid
Requirements:
- Python
- FastAPI
- SQLite
Language: en
"""
CV = "Python and FastAPI engineer with production SQLite experience."


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkflowPaths:
    monkeypatch.setenv("JOBSCOUT_WORKFLOW_DATA_DIR", str(tmp_path))
    return WorkflowPaths.from_env(tmp_path)


def create(client: TestClient, key: str = "k-1", posting: str = POSTING):
    return client.post(
        "/runs",
        headers={"Idempotency-Key": key},
        json={"workflow": "job_analysis_v1", "posting_text": posting, "cv_text": CV},
    )


def test_f01_idempotency_and_conflict(paths: WorkflowPaths):
    service = WorkflowService(paths)
    request = {"workflow": "job_analysis_v1", "posting_text": POSTING, "cv_text": CV}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: service.create_run(request, "parallel-key"), range(2)))
    assert responses[0][0]["run_id"] == responses[1][0]["run_id"]
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0] == 1
        assert db.conn.execute("SELECT COUNT(*) FROM workflow_commands").fetchone()[0] == 1
    finally:
        db.close()
    with pytest.raises(IdempotencyConflict):
        service.create_run({**request, "posting_text": POSTING + " changed"}, "parallel-key")


def test_f02_api_receipt_survives_repeated_request(paths: WorkflowPaths):
    with TestClient(app) as client:
        first = create(client, "receipt-key")
        second = create(client, "receipt-key")
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    assert first.headers["location"] == f"/runs/{first.json()['run_id']}"


def test_f03_real_process_crash_resumes_and_reuses_extraction(paths: WorkflowPaths):
    with TestClient(app) as client:
        run_id = create(client, "crash-key").json()["run_id"]
    command = [sys.executable, "-m", "jobscout.workflows.worker", "--data-dir", str(paths.data_dir), "--once"]
    crash_env = {**os.environ, "JOBSCOUT_CRASH_AFTER_STEP_RESULT": "extract"}
    crashed = subprocess.run(command, env=crash_env, capture_output=True, text=True)
    assert crashed.returncode == 70
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.fake_counts() == {"extract": 1}
        assert db.conn.execute("SELECT status FROM workflow_commands").fetchone()[0] == "processing"
    finally:
        db.close()
    resumed = subprocess.run(command, env={**os.environ, "JOBSCOUT_CRASH_AFTER_STEP_RESULT": ""}, capture_output=True, text=True)
    assert resumed.returncode == 0, resumed.stderr
    db = WorkflowDB(paths.workflow_db)
    try:
        run = db.get_run(run_id)
        assert run and run["status"] == "completed"
        assert db.fake_counts() == {"extract": 1, "match": 1}
        assert db.get_step_result(run_id, "extract", 1, "offline-heuristic-1")
    finally:
        db.close()


def test_f04_step_result_is_replay_cache(paths: WorkflowPaths):
    service = WorkflowService(paths)
    response, _ = service.create_run({"workflow": "job_analysis_v1", "posting_text": POSTING, "cv_text": CV}, "cache-key")
    db = WorkflowDB(paths.workflow_db)
    try:
        extraction = {
            "title": "Cached", "company": "Synthetic", "location": "unspecified",
            "remote": "unspecified", "seniority": "unspecified", "salary": "unspecified",
            "visa_sponsorship": "unspecified", "requirements": [], "nice_to_have": [], "language": "en",
        }
        db.save_step_result(response["run_id"], "extract", 1, "offline-heuristic-1", extraction)

        class CacheAdapter:
            def extract(self, _posting):
                raise AssertionError("cached extraction must not call the adapter")

            def match(self, _extraction, _cv):
                return {"score": 50, "verdict": "cached", "matched_skills": [], "gaps": [], "talking_points": []}

        run = db.get_run(response["run_id"])
        with SqliteSaver.from_conn_string(str(paths.checkpoint_db)) as checkpointer:
            graph = build_graph(db, CacheAdapter()).compile(checkpointer=checkpointer)
            graph.invoke(
                {"run_id": response["run_id"], "thread_id": run["thread_id"], "input_revision": 1, "posting_text": POSTING, "cv_text": CV},
                config={"configurable": {"thread_id": run["thread_id"]}}, durability="sync",
            )
        assert db.get_step_result(response["run_id"], "extract", 1, "offline-heuristic-1") == extraction
        assert db.get_result(response["run_id"])
    finally:
        db.close()


def test_f05_result_and_audit_are_idempotent(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run, _ = service.create_run({"workflow": "job_analysis_v1", "posting_text": POSTING, "cv_text": CV}, "audit-key")
    WorkflowWorker(paths).run_once()
    db = WorkflowDB(paths.workflow_db)
    try:
        result = db.get_result(run["run_id"])
        assert result and result["outcome"] == "completed"
        db.persist_result(run["run_id"], result["result"])
        assert db.conn.execute("SELECT COUNT(*) FROM workflow_results").fetchone()[0] == 1
        events = db.get_events(run["run_id"])
        assert [e["event_type"] for e in events].count("result_persisted") == 1
    finally:
        db.close()


def test_f06_restart_preserves_budget_and_snapshots(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run, _ = service.create_run({"workflow": "job_analysis_v1", "posting_text": POSTING, "cv_text": CV}, "budget-key")
    db = WorkflowDB(paths.workflow_db)
    try:
        db.conn.execute("UPDATE workflow_commands SET available_at='2999-01-01T00:00:00+00:00'")
        db.conn.commit()
        before = db.get_run(run["run_id"])
        inputs = db.get_inputs(run["run_id"])
    finally:
        db.close()
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.get_run(run["run_id"])["llm_attempts_used"] == before["llm_attempts_used"]
        assert inputs == {"posting": POSTING, "cv": CV}
    finally:
        db.close()


def test_f07_invalid_schema_is_terminal_and_bounded(paths: WorkflowPaths, monkeypatch: pytest.MonkeyPatch):
    service = WorkflowService(paths)
    run, _ = service.create_run({"workflow": "job_analysis_v1", "posting_text": POSTING, "cv_text": CV}, "limit-key")
    monkeypatch.setenv("JOBSCOUT_OFFLINE_INVALID_NODE", "extract")
    with pytest.raises(Exception):
        WorkflowWorker(paths).run_once()
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.get_run(run["run_id"])["status"] == "failed"
        assert db.conn.execute("SELECT COUNT(*) FROM call_attempts").fetchone()[0] == 3
        assert db.conn.execute("SELECT COUNT(*) FROM call_attempts WHERE status='failed'").fetchone()[0] == 3
    finally:
        db.close()


def test_f08_second_worker_is_rejected_before_graph_write(paths: WorkflowPaths):
    with worker_lock(paths.worker_lock):
        with pytest.raises(WorkerAlreadyRunning):
            with worker_lock(paths.worker_lock):
                pass


def test_f09_failed_api_commit_does_not_return_202(paths, monkeypatch):
    class BrokenService:
        def create_run(self, *_args, **_kwargs):
            raise OSError("simulated database outage")

    monkeypatch.setattr("jobscout.api._workflow_service", lambda: BrokenService())
    with TestClient(app, raise_server_exceptions=False) as client:
        response = create(client, "db-outage")
    assert response.status_code == 500


def test_f10_terminal_result_reconciles_late_projection(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run, _ = service.create_run({"workflow": "job_analysis_v1", "posting_text": POSTING, "cv_text": CV}, "projection-key")
    WorkflowWorker(paths).run_once()
    db = WorkflowDB(paths.workflow_db)
    try:
        db.conn.execute("UPDATE workflow_runs SET status='running', outcome=NULL, checkpoint_ref=NULL WHERE id=?", (run["run_id"],))
        db.conn.commit()
    finally:
        db.close()
    assert WorkflowWorker(paths).run_once() is False
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.get_run(run["run_id"])["status"] == "completed"
        assert db.fake_counts() == {"extract": 1, "match": 1}
    finally:
        db.close()


def test_f18_input_and_version_pins_are_immutable(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run, _ = service.create_run({"workflow": "job_analysis_v1", "posting_text": POSTING, "cv_text": CV}, "version-key")
    db = WorkflowDB(paths.workflow_db)
    try:
        stored = db.get_inputs(run["run_id"])
        projection = db.get_run(run["run_id"])
        assert stored["cv"] == CV
        assert projection["workflow_version"] == "job-analysis-1"
        assert projection["prompt_version"] == "offline-heuristic-1"
        assert db.conn.execute("SELECT COUNT(*) FROM input_snapshots WHERE run_id=?", (run["run_id"],)).fetchone()[0] == 2
    finally:
        db.close()
    with TestClient(app) as client:
        unsupported = client.post("/runs", headers={"Idempotency-Key": "bad-workflow"}, json={"workflow": "other", "posting_text": POSTING, "cv_text": CV})
    assert unsupported.status_code == 422
