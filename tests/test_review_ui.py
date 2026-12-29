from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import local_client

from jobscout.workflows.config import WorkflowPaths
from jobscout.workflows.service import WorkflowService
from jobscout.workflows.worker import WorkflowWorker
from jobscout.workflows.review_ui import render_review_page


def test_review_page_is_owner_scoped_and_escapes_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JOBSCOUT_WORKFLOW_DATA_DIR", str(tmp_path))
    paths = WorkflowPaths.from_env(tmp_path)
    service = WorkflowService(paths)
    run, _ = service.create_run(
        {
            "workflow": "job_analysis_review_v1",
            "posting_text": "Title: Python Engineer\nCompany: Synthetic\nLocation: Belgrade\nRequirements:\n- Python\n",
            "cv_text": "Python engineer",
        },
        "review-ui-key",
    )
    assert WorkflowWorker(paths).run_once() is True
    request = service.get_requests(run["run_id"])[0]
    artifact = service.get_artifact(request["artifact_id"])
    assert artifact
    content = artifact["content"]
    with local_client() as client:
        page = client.get(f"/review/{run['run_id']}")
        assert page.status_code == 200
        assert "Immutable artifact" in page.text
        assert content in page.text
        assert f"/review/{run['run_id']}/approvals/{request['id']}" in page.text
        monkeypatch.setenv("JOBSCOUT_API_TOKENS", json.dumps({"o" * 40: {"owner": "another-owner", "role": "approver"}}))
        other = client.get(f"/review/{run['run_id']}", headers={"Authorization": "Bearer " + "o" * 40})
        assert other.status_code == 403


def test_review_form_uses_existing_approval_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JOBSCOUT_WORKFLOW_DATA_DIR", str(tmp_path))
    paths = WorkflowPaths.from_env(tmp_path)
    service = WorkflowService(paths)
    run, _ = service.create_run(
        {
            "workflow": "job_analysis_review_v1",
            "posting_text": "Title: Python Engineer\nCompany: Synthetic\nLocation: Belgrade\nRequirements:\n- Python\n",
            "cv_text": "Python engineer",
        },
        "review-form-key",
    )
    WorkflowWorker(paths).run_once()
    request = service.get_requests(run["run_id"])[0]
    with local_client() as client:
        response = client.post(
            f"/review/{run['run_id']}/approvals/{request['id']}",
            data={
                "decision": "reject",
                "expected_request_version": request["version"],
                "idempotency_key": "review-form-decision",
                "reason": "Synthetic review test",
            },
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert service.get_requests(run["run_id"])[0]["status"] == "rejected"


def test_review_renderer_escapes_untrusted_preview_and_artifact():
    page = render_review_page(
        {"id": "run-1", "status": "waiting_approval"},
        [{
            "id": "request-1",
            "kind": "artifact_approval",
            "status": "pending",
            "version": 1,
            "expires_at": "now",
            "preview": {"title": "<script>alert(1)</script>"},
            "artifact_id": "artifact-1",
        }],
        {"artifact-1": {"content": "<img src=x onerror=alert(1)>"}},
        can_decide=True,
    )
    assert "<script>alert(1)</script>" not in page
    assert "<img src=x onerror=alert(1)>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
