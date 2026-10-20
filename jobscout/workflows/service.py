"""API-facing service methods; API never invokes LangGraph directly."""
from __future__ import annotations

import json
from typing import Any

from .config import MAX_INPUT_CHARS, REVIEW_WORKFLOW_NAME, WORKFLOW_NAME, WorkflowPaths
from .backend import open_workflow_db
from .repository import IdempotencyConflict, NotFound, WorkflowDB, sha256_text


class WorkflowService:
    def __init__(self, paths: WorkflowPaths):
        self.paths = paths

    def _db(self) -> WorkflowDB:
        return open_workflow_db(self.paths)

    def create_run(
        self, request: dict[str, Any], idempotency_key: str, owner: str = "local"
    ) -> tuple[dict[str, Any], bool]:
        workflow = request.get("workflow", WORKFLOW_NAME)
        if workflow not in {WORKFLOW_NAME, REVIEW_WORKFLOW_NAME}:
            raise ValueError(f"unsupported workflow: {workflow}")
        posting_text, cv_text = request["posting_text"], request["cv_text"]
        if not posting_text.strip() or not cv_text.strip():
            raise ValueError("posting_text and cv_text must not be empty")
        if len(posting_text) + len(cv_text) > MAX_INPUT_CHARS:
            raise ValueError(f"input exceeds {MAX_INPUT_CHARS} characters")
        body = {"workflow": workflow, "posting_text": posting_text, "cv_text": cv_text}
        db = self._db()
        try:
            return db.create_run(
                owner=owner, workflow=workflow, posting_text=posting_text, cv_text=cv_text,
                idempotency_key=idempotency_key, body_hash=sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True)),
            )
        finally:
            db.close()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        db = self._db()
        try:
            return db.get_run(run_id)
        finally:
            db.close()

    def get_result(self, run_id: str) -> dict[str, Any] | None:
        db = self._db()
        try:
            return db.get_result(run_id)
        finally:
            db.close()

    def get_events(self, run_id: str, after: int) -> list[dict[str, Any]]:
        db = self._db()
        try:
            return db.get_events(run_id, after)
        finally:
            db.close()

    def retry(self, run_id: str) -> dict[str, Any]:
        db = self._db()
        try:
            return db.request_retry(run_id)
        finally:
            db.close()

    def cancel(self, run_id: str) -> dict[str, Any]:
        db = self._db()
        try:
            return db.request_cancel(run_id)
        finally:
            db.close()

    def get_requests(self, run_id: str) -> list[dict[str, Any]]:
        db = self._db()
        try:
            return db.get_requests(run_id)
        finally:
            db.close()

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        db = self._db()
        try:
            return db.get_artifact(artifact_id)
        finally:
            db.close()

    def decide_approval(
        self,
        *,
        run_id: str,
        request_id: str,
        idempotency_key: str,
        decision: str,
        reason: str | None,
        expected_request_version: int,
        owner: str = "local",
        actor: str = "local-operator",
        role: str = "local-operator-approver",
    ) -> tuple[dict[str, Any], bool]:
        body = {
            "decision": decision,
            "reason": reason,
            "expected_request_version": expected_request_version,
        }
        db = self._db()
        try:
            return db.apply_approval_decision(
                owner=owner, run_id=run_id, request_id=request_id,
                idempotency_key=idempotency_key,
                body_hash=sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True)),
                decision=decision, reason=reason,
                expected_request_version=expected_request_version,
                actor=actor, role=role,
            )
        finally:
            db.close()

    def decide_reconciliation(
        self,
        *,
        run_id: str,
        request_id: str,
        idempotency_key: str,
        resolution: str,
        reason: str | None,
        expected_request_version: int,
        provider_ref: str | None,
        output: dict[str, Any] | None,
        owner: str = "local",
        actor: str = "local-operator",
        role: str = "local-operator-approver",
    ) -> tuple[dict[str, Any], bool]:
        payload = {"provider_ref": provider_ref, "output": output}
        body = {
            "resolution": resolution,
            "reason": reason,
            "expected_request_version": expected_request_version,
            **payload,
        }
        db = self._db()
        try:
            return db.apply_reconciliation_resolution(
                owner=owner, run_id=run_id, request_id=request_id,
                idempotency_key=idempotency_key,
                body_hash=sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True)),
                resolution=resolution, reason=reason, payload=payload,
                expected_request_version=expected_request_version,
                actor=actor, role=role,
            )
        finally:
            db.close()

    def respond_clarification(
        self,
        *,
        run_id: str,
        request_id: str,
        idempotency_key: str,
        response_text: str,
        reason: str | None,
        expected_request_version: int,
        owner: str = "local",
        actor: str = "local-operator",
        role: str = "local-operator-approver",
    ) -> tuple[dict[str, Any], bool]:
        body = {
            "response": response_text,
            "reason": reason,
            "expected_request_version": expected_request_version,
        }
        db = self._db()
        try:
            return db.apply_clarification_response(
                owner=owner, run_id=run_id, request_id=request_id,
                idempotency_key=idempotency_key,
                body_hash=sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True)),
                response_text=response_text, reason=reason,
                expected_request_version=expected_request_version,
                actor=actor, role=role,
            )
        finally:
            db.close()
