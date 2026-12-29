"""Offline P1 approval/policy tests with isolated workflow and checkpoint stores."""
from __future__ import annotations

import json
import sqlite3
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import local_client
from fastapi.testclient import TestClient

from jobscout.workflows.config import WorkflowPaths
from jobscout.workflows.repository import WorkflowDB
from jobscout.workflows.sandbox import LocalSandbox, SandboxPolicyError
from jobscout.workflows.sandbox_api import create_app
from jobscout.workflows.repository import sha256_text
from jobscout.workflows.service import WorkflowService
from jobscout.workflows.worker import WorkflowWorker


POSTING = """Title: Senior Python Engineer
Company: Synthetic Labs
Location: Belgrade
Requirements:
- Python
- FastAPI
Language: en
"""
CV = "Python and FastAPI engineer with production experience."


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkflowPaths:
    monkeypatch.setenv("JOBSCOUT_WORKFLOW_DATA_DIR", str(tmp_path))
    return WorkflowPaths.from_env(tmp_path)


def _create_review(service: WorkflowService, key: str = "review-1", posting: str = POSTING):
    return service.create_run(
        {"workflow": "job_analysis_review_v1", "posting_text": posting, "cv_text": CV}, key
    )[0]


def test_f11_approval_interrupt_survives_and_resumes_same_thread(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service)
    worker_command = [
        sys.executable, "-m", "jobscout.workflows.worker",
        "--data-dir", str(paths.data_dir), "--once",
    ]
    first_process = subprocess.run(worker_command, capture_output=True, text=True)
    assert first_process.returncode == 0, first_process.stderr
    waiting = service.get_run(run["run_id"])
    assert waiting["status"] == "waiting_approval"
    requests = service.get_requests(run["run_id"])
    assert len(requests) == 1
    request = requests[0]
    assert request["status"] == "pending"
    assert request["preview"]["artifact_excerpt"]
    assert service.get_result(run["run_id"]) is None

    with local_client() as client:
        approved = client.post(
            f"/runs/{run['run_id']}/approvals/{request['id']}/decision",
            headers={"Idempotency-Key": "approval-1"},
            json={"decision": "approve", "reason": "reviewed", "expected_request_version": 1},
        )
        assert approved.status_code == 202
        duplicate = client.post(
            f"/runs/{run['run_id']}/approvals/{request['id']}/decision",
            headers={"Idempotency-Key": "approval-1"},
            json={"decision": "approve", "reason": "reviewed", "expected_request_version": 1},
        )
        assert duplicate.status_code == 202
        assert duplicate.json() == approved.json()
        stale = client.post(
            f"/runs/{run['run_id']}/approvals/{request['id']}/decision",
            headers={"Idempotency-Key": "approval-2"},
            json={"decision": "reject", "expected_request_version": 1},
        )
        assert stale.status_code == 409

    second_process = subprocess.run(worker_command, capture_output=True, text=True)
    assert second_process.returncode == 0, second_process.stderr
    completed = service.get_run(run["run_id"])
    assert completed["status"] == "completed"
    assert completed["outcome"] == "applied"
    result = service.get_result(run["run_id"])
    assert result["result"]["approval"]["decision"] == "approve"
    assert result["result"]["artifact"]["kind"] == "cover_letter_draft"
    assert result["result"]["tool"]["status"] == "succeeded"
    assert service.get_run(run["run_id"])["thread_id"] == waiting["thread_id"]
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.fake_counts() == {"extract": 1, "match": 1}
        assert db.conn.execute("SELECT COUNT(*) FROM human_requests").fetchone()[0] == 1
        assert db.conn.execute("SELECT COUNT(*) FROM human_decisions").fetchone()[0] == 1
    finally:
        db.close()

def test_f12_reject_is_terminal_and_artifact_is_immutable(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service, "reject-1")
    WorkflowWorker(paths).run_once()
    request = service.get_requests(run["run_id"])[0]
    decision, _ = service.decide_approval(
        run_id=run["run_id"], request_id=request["id"], idempotency_key="reject-decision",
        decision="reject", reason="draft needs changes", expected_request_version=1,
    )
    assert decision["decision"] == "reject"
    WorkflowWorker(paths).run_once()
    assert service.get_run(run["run_id"])["outcome"] == "rejected"
    db = WorkflowDB(paths.workflow_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute("UPDATE artifacts SET content='tampered'")
        db.conn.rollback()
    finally:
        db.close()


def test_f13_policy_block_skips_approval_and_artifact(paths: WorkflowPaths):
    posting = POSTING.replace("Location: Belgrade", "Location: Dubai").replace(
        "Requirements:", "Salary: 9000 AED monthly\nRequirements:"
    )
    service = WorkflowService(paths)
    run = _create_review(service, "blocked-1", posting)
    assert WorkflowWorker(paths).run_once() is True
    assert service.get_run(run["run_id"])["outcome"] == "policy_blocked"
    assert service.get_requests(run["run_id"]) == []
    result = service.get_result(run["run_id"])
    assert result["outcome"] == "policy_blocked"
    assert result["result"]["policy"]["decision"] == "blocked"
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0
    finally:
        db.close()


def test_f11_restart_does_not_duplicate_human_request(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service, "restart-approval")
    assert WorkflowWorker(paths).run_once() is True
    assert WorkflowWorker(paths).run_once() is False
    assert len(service.get_requests(run["run_id"])) == 1
    request = service.get_requests(run["run_id"])[0]
    service.decide_approval(
        run_id=run["run_id"], request_id=request["id"], idempotency_key="restart-approval-decision",
        decision="approve", reason=None, expected_request_version=1,
    )
    WorkflowWorker(paths).run_once()
    assert service.get_run(run["run_id"])["outcome"] == "applied"


def test_f14_sandbox_effect_is_reconciled_after_worker_crash(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service, "sandbox-crash")
    assert WorkflowWorker(paths).run_once() is True
    request = service.get_requests(run["run_id"])[0]
    service.decide_approval(
        run_id=run["run_id"], request_id=request["id"], idempotency_key="sandbox-approval",
        decision="approve", reason="apply synthetic draft", expected_request_version=1,
    )
    worker_command = [
        sys.executable, "-m", "jobscout.workflows.worker",
        "--data-dir", str(paths.data_dir), "--once",
    ]
    crash_env = dict(os.environ)
    crash_env["JOBSCOUT_CRASH_AFTER_SANDBOX_EFFECT"] = "1"
    crashed = subprocess.run(worker_command, env=crash_env, capture_output=True, text=True)
    assert crashed.returncode == 70

    db = WorkflowDB(paths.workflow_db)
    try:
        invocation = db.get_tool_invocations(run["run_id"])[0]
        assert len(db.get_tool_invocations(run["run_id"])) == 1
        assert invocation["status"] == "started"
        assert db.fake_counts() == {"extract": 1, "match": 1}
        event_types = {event["event_type"] for event in db.get_events(run["run_id"])}
        assert "tool_invocation_started" in event_types
    finally:
        db.close()
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        assert sandbox.case_count() == 1
    finally:
        sandbox.close()

    resumed = subprocess.run(worker_command, capture_output=True, text=True)
    assert resumed.returncode == 0, resumed.stderr
    assert service.get_run(run["run_id"])["outcome"] == "applied"
    result = service.get_result(run["run_id"])
    assert result["result"]["tool"]["status"] == "succeeded"

    db = WorkflowDB(paths.workflow_db)
    try:
        assert len(db.get_tool_invocations(run["run_id"])) == 1
        assert db.get_tool_invocations(run["run_id"])[0]["status"] == "succeeded"
        assert db.fake_counts() == {"extract": 1, "match": 1}
        event_types = {event["event_type"] for event in db.get_events(run["run_id"])}
        assert "tool_invocation_succeeded" in event_types
    finally:
        db.close()
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        assert sandbox.case_count() == 1
    finally:
        sandbox.close()


def test_f16_cancel_waiting_approval_has_no_sandbox_effect(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service, "cancel-review")
    assert WorkflowWorker(paths).run_once() is True
    assert service.get_run(run["run_id"])["status"] == "waiting_approval"
    assert service.cancel(run["run_id"])["status"] == "cancelled"
    assert WorkflowWorker(paths).run_once() is False
    assert service.get_run(run["run_id"])["outcome"] == "cancelled"

    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.get_tool_invocations(run["run_id"]) == []
    finally:
        db.close()
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        assert sandbox.case_count() == 0
    finally:
        sandbox.close()


def test_f15_unknown_tool_outcome_requires_reconciliation(paths: WorkflowPaths, monkeypatch: pytest.MonkeyPatch):
    service = WorkflowService(paths)
    run = _create_review(service, "unknown-tool")
    assert WorkflowWorker(paths).run_once() is True
    approval = service.get_requests(run["run_id"])[0]
    service.decide_approval(
        run_id=run["run_id"], request_id=approval["id"], idempotency_key="unknown-approval",
        decision="approve", reason="apply", expected_request_version=1,
    )

    monkeypatch.setenv("JOBSCOUT_SANDBOX_FORCE_UNKNOWN", "1")
    assert WorkflowWorker(paths).run_once() is True
    waiting = service.get_run(run["run_id"])
    assert waiting["status"] == "waiting_approval"
    requests = service.get_requests(run["run_id"])
    reconciliation = [request for request in requests if request["kind"] == "tool_reconciliation"][0]
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.get_tool_invocations(run["run_id"])[0]["status"] == "outcome_unknown"
    finally:
        db.close()
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        assert sandbox.case_count() == 0
    finally:
        sandbox.close()

    # No pending command means an unknown outcome is not retried by a worker restart.
    assert WorkflowWorker(paths).run_once() is False

    with local_client() as client:
        resolution = client.post(
            f"/runs/{run['run_id']}/reconciliations/{reconciliation['id']}/resolution",
            headers={"Idempotency-Key": "unknown-resolution"},
            json={
                "resolution": "verified_not_executed",
                "reason": "sandbox confirmed no case exists",
                "expected_request_version": reconciliation["version"],
            },
        )
        assert resolution.status_code == 202
        duplicate = client.post(
            f"/runs/{run['run_id']}/reconciliations/{reconciliation['id']}/resolution",
            headers={"Idempotency-Key": "unknown-resolution"},
            json={
                "resolution": "verified_not_executed",
                "reason": "sandbox confirmed no case exists",
                "expected_request_version": reconciliation["version"],
            },
        )
        assert duplicate.status_code == 202
        assert duplicate.json() == resolution.json()

    monkeypatch.delenv("JOBSCOUT_SANDBOX_FORCE_UNKNOWN")
    assert WorkflowWorker(paths).run_once() is True
    assert service.get_run(run["run_id"])["outcome"] == "applied"
    db = WorkflowDB(paths.workflow_db)
    try:
        invocation = db.get_tool_invocations(run["run_id"])[0]
        assert invocation["status"] == "succeeded"
        assert len(db.get_tool_invocations(run["run_id"])) == 1
    finally:
        db.close()
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        assert sandbox.case_count() == 1
    finally:
        sandbox.close()


def test_f13_owner_and_role_gate_approval(paths: WorkflowPaths, monkeypatch: pytest.MonkeyPatch):
    bob, viewer, alice = "b" * 40, "v" * 40, "a" * 40
    monkeypatch.setenv("JOBSCOUT_API_TOKENS", json.dumps({
        bob: {"owner": "bob", "role": "approver"},
        viewer: {"owner": "alice", "role": "viewer"},
        alice: {"owner": "alice", "role": "approver"},
    }))
    service = WorkflowService(paths)
    run = service.create_run(
        {"workflow": "job_analysis_review_v1", "posting_text": POSTING, "cv_text": CV},
        "owner-gate", owner="alice",
    )[0]
    assert WorkflowWorker(paths).run_once() is True
    request = service.get_requests(run["run_id"])[0]

    body = {"decision": "approve", "reason": "ok", "expected_request_version": 1}
    with local_client() as client:
        wrong_owner = client.post(
            f"/runs/{run['run_id']}/approvals/{request['id']}/decision",
            headers={"Idempotency-Key": "wrong-owner", "Authorization": f"Bearer {bob}"},
            json=body,
        )
        assert wrong_owner.status_code == 403
        wrong_role = client.post(
            f"/runs/{run['run_id']}/approvals/{request['id']}/decision",
            headers={"Idempotency-Key": "wrong-role", "Authorization": f"Bearer {viewer}"},
            json=body,
        )
        assert wrong_role.status_code == 403
        valid = client.post(
            f"/runs/{run['run_id']}/approvals/{request['id']}/decision",
            headers={"Idempotency-Key": "valid-owner", "Authorization": f"Bearer {alice}"},
            json=body,
        )
        assert valid.status_code == 202
        assert valid.json()["actor"] == "alice:approver"

    assert WorkflowWorker(paths).run_once() is True
    db = WorkflowDB(paths.workflow_db)
    try:
        decision = db.conn.execute("SELECT actor, actor_role FROM human_decisions").fetchone()
        assert tuple(decision) == ("alice:approver", "approver")
    finally:
        db.close()


def test_f17_sandbox_rejects_disallowed_action(paths: WorkflowPaths):
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        with pytest.raises(SandboxPolicyError):
            sandbox.dispatch(
                action_id="send-email:external-recipient:1",
                idempotency_key="forbidden-action",
                target_identity="external-mail",
                payload={"instruction": "send the draft now"},
            )
        assert sandbox.case_count() == 0
    finally:
        sandbox.close()


def test_p1_openapi_sandbox_contract_is_typed_and_idempotent(paths: WorkflowPaths, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JOBSCOUT_SANDBOX_TOKEN", "sandbox-secret")
    headers = {"Authorization": "Bearer sandbox-secret"}
    sandbox_app = create_app(paths.sandbox_db)
    content = "Synthetic approved draft"
    payload = {
        "artifact_id": "00000000-0000-0000-0000-000000000001",
        "artifact_version": 1,
        "artifact_hash": sha256_text(content),
        "artifact_content": content,
        "input_revision": 1,
        "target_identity": "local-review",
    }
    request = {
        "action_id": "artifact-apply:00000000-0000-0000-0000-000000000001:1",
        "idempotency_key": "openapi-contract-1",
        "target_identity": "local-review",
        "payload": payload,
    }
    with TestClient(sandbox_app) as client:
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        assert "SandboxDispatchRequest" in schema.json()["components"]["schemas"]
        first = client.post("/v1/dispatch", json=request, headers=headers)
        assert first.status_code == 200
        second = client.post("/v1/dispatch", json=request, headers=headers)
        assert second.status_code == 200
        assert second.json() == first.json()
        health = client.get("/health")
        assert health.json() == {"status": "ok"}
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        assert sandbox.case_count() == 1
    finally:
        sandbox.close()


def test_f20_terminal_checkpoint_crash_after_resume_is_reconciled(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service, "terminal-crash")
    worker_command = [
        sys.executable, "-m", "jobscout.workflows.worker",
        "--data-dir", str(paths.data_dir), "--once",
    ]
    waiting = subprocess.run(worker_command, capture_output=True, text=True)
    assert waiting.returncode == 0, waiting.stderr
    request = service.get_requests(run["run_id"])[0]
    service.decide_approval(
        run_id=run["run_id"], request_id=request["id"], idempotency_key="terminal-approval",
        decision="approve", reason="terminal crash test", expected_request_version=1,
    )

    crash_env = dict(os.environ)
    crash_env["JOBSCOUT_CRASH_AFTER_TERMINAL_CHECKPOINT"] = "1"
    crashed = subprocess.run(worker_command, env=crash_env, capture_output=True, text=True)
    assert crashed.returncode == 70

    resumed = subprocess.run(worker_command, capture_output=True, text=True)
    assert resumed.returncode == 0, resumed.stderr
    assert service.get_run(run["run_id"])["status"] == "completed"
    assert service.get_run(run["run_id"])["outcome"] == "applied"
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.fake_counts() == {"extract": 1, "match": 1}
        assert len(db.get_tool_invocations(run["run_id"])) == 1
        assert db.get_tool_invocations(run["run_id"])[0]["status"] == "succeeded"
        assert db.conn.execute("SELECT COUNT(*) FROM human_decisions").fetchone()[0] == 1
        assert db.conn.execute(
            "SELECT COUNT(*) FROM workflow_commands WHERE status='consumed'"
        ).fetchone()[0] == 2
    finally:
        db.close()
    sandbox = LocalSandbox(paths.sandbox_db)
    try:
        assert sandbox.case_count() == 1
    finally:
        sandbox.close()

def test_f13_expired_approval_is_rejected_and_audited(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service, "expired-approval")
    WorkflowWorker(paths).run_once()
    request = service.get_requests(run["run_id"])[0]
    db = WorkflowDB(paths.workflow_db)
    try:
        db.conn.execute("UPDATE human_requests SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (request["id"],))
        db.conn.commit()
    finally:
        db.close()
    with pytest.raises(ValueError):
        service.decide_approval(
            run_id=run["run_id"], request_id=request["id"], idempotency_key="expired-decision",
            decision="approve", reason=None, expected_request_version=1,
        )
    assert service.get_requests(run["run_id"])[0]["status"] == "expired"


def test_f13_worker_expiry_recovery_cancels_stale_human_pause(paths: WorkflowPaths):
    service = WorkflowService(paths)
    run = _create_review(service, "expiry-recovery")
    assert WorkflowWorker(paths).run_once() is True
    request = service.get_requests(run["run_id"])[0]
    db = WorkflowDB(paths.workflow_db)
    try:
        db.conn.execute(
            "UPDATE human_requests SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (request["id"],),
        )
        db.conn.commit()
    finally:
        db.close()

    assert WorkflowWorker(paths).run_once() is False
    assert service.get_run(run["run_id"])["status"] == "cancelled"
    assert service.get_requests(run["run_id"])[0]["status"] == "expired"
    db = WorkflowDB(paths.workflow_db)
    try:
        event_types = {event["event_type"] for event in db.get_events(run["run_id"])}
        assert "human_request_expired" in event_types
        assert "run_cancelled" in event_types
    finally:
        db.close()


def test_p1_clarification_creates_new_input_revision_and_rechecks(paths: WorkflowPaths):
    service = WorkflowService(paths)
    posting = POSTING.replace("Location: Belgrade\n", "Clarification required: yes\n")
    run = _create_review(service, "clarification-flow", posting)
    assert WorkflowWorker(paths).run_once() is True
    clarification = service.get_requests(run["run_id"])[0]
    assert clarification["kind"] == "clarification"
    assert service.get_run(run["run_id"])["input_revision"] == 1

    with local_client() as client:
        response = client.post(
            f"/runs/{run['run_id']}/clarifications/{clarification['id']}/response",
            headers={"Idempotency-Key": "clarification-response"},
            json={
                "response": "Location: Belgrade\nRemote: hybrid",
                "reason": "synthetic operator clarification",
                "expected_request_version": clarification["version"],
            },
        )
        assert response.status_code == 202

    assert WorkflowWorker(paths).run_once() is True
    assert service.get_run(run["run_id"])["input_revision"] == 2
    requests = service.get_requests(run["run_id"])
    approval = [request for request in requests if request["kind"] == "artifact_approval"][0]
    assert clarification["id"] != approval["id"]
    service.decide_approval(
        run_id=run["run_id"], request_id=approval["id"], idempotency_key="clarification-approval",
        decision="approve", reason="clarified", expected_request_version=approval["version"],
    )
    assert WorkflowWorker(paths).run_once() is True
    assert service.get_run(run["run_id"])["outcome"] == "applied"
    result = service.get_result(run["run_id"])
    assert result["result"]["extraction"]["location"] == "Belgrade"
    assert result["result"]["clarification"]["response"] == "Location: Belgrade\nRemote: hybrid"
    db = WorkflowDB(paths.workflow_db)
    try:
        assert db.fake_counts() == {"extract": 2, "match": 2}
        assert db.conn.execute(
            "SELECT COUNT(*) FROM input_snapshots WHERE run_id=? AND kind='posting'",
            (run["run_id"],),
        ).fetchone()[0] == 2
    finally:
        db.close()
