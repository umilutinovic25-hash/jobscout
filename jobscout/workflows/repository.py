"""Transactional domain repository for P0 runs, commands, and audit."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import (
    MAX_LLM_ATTEMPTS,
    MAX_CLARIFICATION_CHARS,
    MAX_INPUT_CHARS,
    MODEL_CONFIG_VERSION,
    POLICY_VERSION,
    PROMPT_VERSION,
    REVIEW_POLICY_VERSION,
    REVIEW_WORKFLOW_NAME,
    REVIEW_WORKFLOW_VERSION,
    SCHEMA_VERSION,
    WORKFLOW_NAME,
    WORKFLOW_VERSION,
)
from .migrations import migrate


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def uid() -> str:
    return str(uuid.uuid4())


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class IdempotencyConflict(ValueError):
    pass


class NotFound(LookupError):
    pass


class BudgetExhausted(RuntimeError):
    pass


class ApprovalConflict(ValueError):
    pass


class ToolConflict(ValueError):
    pass


class WorkflowDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        migrate(self.conn, self.path.with_name(self.path.name + ".migration.lock"))

    def close(self) -> None:
        self.conn.close()

    def record_worker_heartbeat(
        self, worker_id: str, *, state: str, active_command_id: str | None = None
    ) -> None:
        timestamp = now()
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO worker_heartbeats
                    (worker_id, pid, state, active_command_id, last_seen_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    pid=excluded.pid,
                    state=excluded.state,
                    active_command_id=excluded.active_command_id,
                    last_seen_at=excluded.last_seen_at,
                    updated_at=excluded.updated_at
                """,
                (worker_id, os.getpid(), state, active_command_id, timestamp, timestamp),
            )

    def get_worker_heartbeat(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM worker_heartbeats ORDER BY last_seen_at DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield self.conn
        except BaseException:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()

    def create_run(
        self,
        *,
        owner: str,
        workflow: str,
        posting_text: str,
        cv_text: str,
        idempotency_key: str,
        body_hash: str,
    ) -> tuple[dict[str, Any], bool]:
        route = "POST /runs"
        with self.transaction(immediate=True) as conn:
            receipt = conn.execute(
                "SELECT * FROM request_receipts WHERE owner=? AND route=? AND idempotency_key=?",
                (owner, route, idempotency_key),
            ).fetchone()
            if receipt:
                if receipt["body_hash"] != body_hash:
                    raise IdempotencyConflict("Idempotency-Key was already used with a different body")
                return json.loads(receipt["response_json"]), True

            run_id, thread_id = uid(), uid()
            timestamp = now()
            workflow_version = REVIEW_WORKFLOW_VERSION if workflow == REVIEW_WORKFLOW_NAME else WORKFLOW_VERSION
            policy_version = REVIEW_POLICY_VERSION if workflow == REVIEW_WORKFLOW_NAME else POLICY_VERSION
            conn.execute(
                """INSERT INTO workflow_runs
                (id, thread_id, owner, workflow, status, current_node,
                 workflow_version, schema_version, prompt_version, model_config_version,
                 policy_version, created_at, updated_at, llm_attempt_budget)
                VALUES (?, ?, ?, ?, 'queued', 'queued', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, thread_id, owner, workflow, workflow_version, SCHEMA_VERSION,
                    PROMPT_VERSION, MODEL_CONFIG_VERSION, policy_version,
                    timestamp, timestamp, MAX_LLM_ATTEMPTS,
                ),
            )
            for kind, content in (("posting", posting_text), ("cv", cv_text)):
                conn.execute(
                    """INSERT INTO input_snapshots
                    (id, run_id, owner, kind, content, content_hash, version, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?)""",
                    (uid(), run_id, owner, kind, content, sha256_text(content), timestamp),
                )
            command_id = uid()
            conn.execute(
                """INSERT INTO workflow_commands
                (id, run_id, kind, payload_json, dedupe_key, available_at)
                VALUES (?, ?, 'start', ?, ?, ?)""",
                (command_id, run_id, json_text({"run_id": run_id}), f"start:{run_id}", timestamp),
            )
            self._audit_locked(
                conn, run_id, "api", "run_created", f"run-created:{run_id}",
                {"command_id": command_id, "workflow": workflow},
            )
            response = {"run_id": run_id, "thread_id": thread_id, "status": "queued"}
            conn.execute(
                """INSERT INTO request_receipts
                (owner, route, idempotency_key, body_hash, response_json, status_code, run_id, created_at)
                VALUES (?, ?, ?, ?, ?, 202, ?, ?)""",
                (owner, route, idempotency_key, body_hash, json_text(response), run_id, timestamp),
            )
            return response, False

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_inputs(self, run_id: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT kind, content FROM input_snapshots WHERE run_id=? ORDER BY kind, version", (run_id,)
        ).fetchall()
        return {row["kind"]: row["content"] for row in rows}

    def get_result(self, run_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM workflow_results WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["result"] = json.loads(result.pop("result_json"))
        return result

    def get_events(self, run_id: str, after: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM audit_events WHERE run_id=? AND sequence_no>? "
            "ORDER BY sequence_no LIMIT ?", (run_id, after, min(limit, 500)),
        ).fetchall()
        return [
            {**dict(row), "payload": json.loads(row["payload_json"])}
            for row in rows
        ]

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
        if not row:
            return None
        artifact = dict(row)
        artifact["metadata"] = json.loads(artifact.pop("metadata_json"))
        return artifact

    def save_artifact(
        self, run_id: str, kind: str, content: str, metadata: dict[str, Any]
    ) -> dict[str, Any]:
        content_hash = sha256_text(content)
        with self.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM artifacts WHERE run_id=? AND kind=? ORDER BY version DESC LIMIT 1",
                (run_id, kind),
            ).fetchone()
            if existing:
                artifact = dict(existing)
                artifact["metadata"] = json.loads(artifact.pop("metadata_json"))
                return artifact
            version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM artifacts WHERE run_id=? AND kind=?",
                (run_id, kind),
            ).fetchone()[0]
            artifact_id = uid()
            timestamp = now()
            conn.execute(
                """INSERT INTO artifacts
                (id, run_id, kind, version, content, content_hash, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (artifact_id, run_id, kind, version, content, content_hash, json_text(metadata), timestamp),
            )
            self._audit_locked(
                conn, run_id, "worker", "artifact_created", f"artifact-created:{artifact_id}",
                {"artifact_id": artifact_id, "kind": kind, "version": version, "content_hash": content_hash},
            )
        return self.get_artifact(artifact_id)  # type: ignore[return-value]

    def ensure_human_request(
        self,
        *,
        run_id: str,
        request_key: str,
        kind: str,
        artifact: dict[str, Any],
        binding: dict[str, Any],
        preview: dict[str, Any],
        ttl_seconds: int,
    ) -> dict[str, Any]:
        with self.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM human_requests WHERE run_id=? AND request_key=?",
                (run_id, request_key),
            ).fetchone()
            if existing:
                return self._request_dict(existing)
            request_id = uid()
            timestamp = now()
            expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat(timespec="milliseconds")
            conn.execute(
                """INSERT INTO human_requests
                (id, run_id, request_key, kind, status, version, artifact_id, binding_json,
                 preview_json, expires_at, created_at)
                VALUES (?, ?, ?, ?, 'pending', 1, ?, ?, ?, ?, ?)""",
                (request_id, run_id, request_key, kind, artifact["id"], json_text(binding), json_text(preview), expires_at, timestamp),
            )
            self._audit_locked(
                conn, run_id, "worker", "approval_requested", f"approval-requested:{request_id}",
                {"request_id": request_id, "kind": kind, "artifact_id": artifact["id"], "expires_at": expires_at},
            )
            row = conn.execute("SELECT * FROM human_requests WHERE id=?", (request_id,)).fetchone()
            return self._request_dict(row)  # type: ignore[arg-type]

    def _request_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        request = dict(row)
        request["binding"] = json.loads(request.pop("binding_json"))
        request["preview"] = json.loads(request.pop("preview_json"))
        if request.get("decision_id"):
            decision = self.conn.execute(
                "SELECT decision, reason, actor, created_at, decision_payload_json "
                "FROM human_decisions WHERE id=?",
                (request["decision_id"],),
            ).fetchone()
            request["decision"] = self._decision_dict(decision) if decision else None
        else:
            request["decision"] = None
        return request

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM human_requests WHERE id=?", (request_id,)).fetchone()
        return self._request_dict(row) if row else None

    def get_requests(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM human_requests WHERE run_id=? ORDER BY created_at, id", (run_id,)
        ).fetchall()
        return [self._request_dict(row) for row in rows]

    def get_request_decision(self, request_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """SELECT d.* FROM human_decisions d
            JOIN human_requests r ON r.decision_id=d.id WHERE r.id=?""", (request_id,)
        ).fetchone()
        return self._decision_dict(row) if row else None

    def _decision_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        decision = dict(row)
        payload_json = decision.pop("decision_payload_json", None)
        decision["payload"] = json.loads(payload_json) if payload_json else None
        return decision

    def start_tool_invocation(
        self,
        *,
        owner: str,
        run_id: str,
        action_id: str,
        idempotency_key: str,
        tool_name: str,
        tool_version: str,
        target_identity: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        input_json = json_text(payload)
        input_hash = sha256_text(input_json)
        with self.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM tool_invocations WHERE owner=? AND action_id=?",
                (owner, action_id),
            ).fetchone()
            if not existing:
                existing = conn.execute(
                    "SELECT * FROM tool_invocations WHERE owner=? AND idempotency_key=?",
                    (owner, idempotency_key),
                ).fetchone()
            if existing:
                if (
                    existing["run_id"] != run_id
                    or existing["idempotency_key"] != idempotency_key
                    or existing["input_hash"] != input_hash
                ):
                    raise ToolConflict("tool action or idempotency key was reused with different input")
                return self._tool_dict(existing)

            invocation_id = uid()
            timestamp = now()
            conn.execute(
                """INSERT INTO tool_invocations
                (id, owner, run_id, action_id, idempotency_key, tool_name, tool_version,
                 target_identity, input_hash, input_json, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'started', ?, ?)""",
                (
                    invocation_id, owner, run_id, action_id, idempotency_key, tool_name,
                    tool_version, target_identity, input_hash, input_json, timestamp, timestamp,
                ),
            )
            self._audit_locked(
                conn, run_id, "worker", "tool_invocation_started", f"tool-started:{invocation_id}",
                {"invocation_id": invocation_id, "action_id": action_id, "tool_name": tool_name},
            )
            row = conn.execute("SELECT * FROM tool_invocations WHERE id=?", (invocation_id,)).fetchone()
            return self._tool_dict(row)  # type: ignore[arg-type]

    def _tool_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        invocation = dict(row)
        invocation["input"] = json.loads(invocation.pop("input_json"))
        output_json = invocation.pop("output_json")
        invocation["output"] = json.loads(output_json) if output_json else None
        return invocation

    def get_tool_invocation(self, invocation_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM tool_invocations WHERE id=?", (invocation_id,)).fetchone()
        return self._tool_dict(row) if row else None

    def get_tool_invocations(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM tool_invocations WHERE run_id=? ORDER BY created_at, id", (run_id,)
        ).fetchall()
        return [self._tool_dict(row) for row in rows]

    def complete_tool_invocation(
        self, invocation_id: str, *, output: dict[str, Any], provider_ref: str | None = None
    ) -> dict[str, Any]:
        output_json = json_text(output)
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM tool_invocations WHERE id=?", (invocation_id,)).fetchone()
            if not row:
                raise NotFound(invocation_id)
            if row["status"] == "succeeded":
                return self._tool_dict(row)
            timestamp = now()
            conn.execute(
                """UPDATE tool_invocations SET status='succeeded', provider_ref=?, output_json=?,
                error=NULL, updated_at=? WHERE id=?""",
                (provider_ref or output.get("provider_ref"), output_json, timestamp, invocation_id),
            )
            self._audit_locked(
                conn, row["run_id"], "worker", "tool_invocation_succeeded",
                f"tool-succeeded:{invocation_id}",
                {"invocation_id": invocation_id, "provider_ref": provider_ref or output.get("provider_ref")},
            )
            updated = conn.execute("SELECT * FROM tool_invocations WHERE id=?", (invocation_id,)).fetchone()
            return self._tool_dict(updated)  # type: ignore[arg-type]

    def mark_tool_invocation_unknown(self, invocation_id: str, error: str) -> dict[str, Any]:
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM tool_invocations WHERE id=?", (invocation_id,)).fetchone()
            if not row:
                raise NotFound(invocation_id)
            if row["status"] == "succeeded":
                return self._tool_dict(row)
            timestamp = now()
            conn.execute(
                "UPDATE tool_invocations SET status='outcome_unknown', error=?, updated_at=? WHERE id=?",
                (error[:1000], timestamp, invocation_id),
            )
            self._audit_locked(
                conn, row["run_id"], "worker", "tool_invocation_outcome_unknown",
                f"tool-unknown:{invocation_id}:{timestamp}",
                {"invocation_id": invocation_id, "error": error[:1000]},
            )
            updated = conn.execute("SELECT * FROM tool_invocations WHERE id=?", (invocation_id,)).fetchone()
            return self._tool_dict(updated)  # type: ignore[arg-type]

    def apply_approval_decision(
        self,
        *,
        owner: str,
        run_id: str,
        request_id: str,
        idempotency_key: str,
        body_hash: str,
        decision: str,
        reason: str | None,
        expected_request_version: int,
        actor: str = "local-operator",
        role: str = "approver",
    ) -> tuple[dict[str, Any], bool]:
        if decision not in {"approve", "reject"}:
            raise ApprovalConflict("decision must be approve or reject")
        if role not in {"approver", "local-operator-approver"}:
            raise ApprovalConflict("principal role cannot decide approvals")
        route = f"POST /runs/{run_id}/approvals/{request_id}/decision"
        with self.transaction(immediate=True) as conn:
            receipt = conn.execute(
                "SELECT * FROM request_receipts WHERE owner=? AND route=? AND idempotency_key=?",
                (owner, route, idempotency_key),
            ).fetchone()
            if receipt:
                if receipt["body_hash"] != body_hash:
                    raise IdempotencyConflict("Idempotency-Key was already used with a different body")
                return json.loads(receipt["response_json"]), True
            request = conn.execute(
                "SELECT * FROM human_requests WHERE id=? AND run_id=?", (request_id, run_id)
            ).fetchone()
            if not request:
                raise NotFound(request_id)
            if request["kind"] != "artifact_approval":
                raise ApprovalConflict("request is not an artifact approval")
            run = conn.execute(
                "SELECT owner, status, input_revision FROM workflow_runs WHERE id=?", (run_id,)
            ).fetchone()
            if not run or run["owner"] != owner:
                raise ApprovalConflict("principal does not own this run")
            if not run or run["status"] != "waiting_approval":
                raise ApprovalConflict("run is not waiting for an approval decision")
            if request["status"] != "pending":
                raise ApprovalConflict("approval request is no longer pending")
            if request["version"] != expected_request_version:
                raise ApprovalConflict("stale approval request version")
            if request["expires_at"] <= now():
                timestamp = now()
                conn.execute(
                    "UPDATE human_requests SET status='expired', decided_at=? WHERE id=?",
                    (timestamp, request_id),
                )
                self._audit_locked(conn, run_id, "worker", "approval_expired", f"approval-expired:{request_id}", {})
                # Expiry is itself a durable terminal transition. Commit it
                # before returning the 409 instead of rolling it back with the
                # rejected decision transaction.
                conn.commit()
                raise ApprovalConflict("approval request has expired")
            artifact = conn.execute("SELECT * FROM artifacts WHERE id=?", (request["artifact_id"],)).fetchone()
            binding = json.loads(request["binding_json"])
            if not artifact or artifact["content_hash"] != binding["artifact_hash"]:
                raise ApprovalConflict("approval binding no longer matches the artifact")
            if binding.get("policy_version") != REVIEW_POLICY_VERSION:
                raise ApprovalConflict("approval policy version is stale")
            if binding.get("input_revision") != run["input_revision"]:
                raise ApprovalConflict("approval input revision is stale")
            timestamp = now()
            decision_id = uid()
            payload_hash = sha256_text(body_hash + ":" + decision)
            conn.execute(
                """INSERT INTO human_decisions
                (id, request_id, run_id, actor, actor_role, decision, reason, payload_hash,
                 expected_request_version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (decision_id, request_id, run_id, actor, role, decision, reason, payload_hash, expected_request_version, timestamp),
            )
            conn.execute(
                """UPDATE human_requests SET status=?, version=version+1, decided_at=?, decision_id=?
                WHERE id=?""",
                ("approved" if decision == "approve" else "rejected", timestamp, decision_id, request_id),
            )
            command_id = uid()
            resume = {"decision": decision, "decision_id": decision_id, "request_id": request_id}
            conn.execute(
                """INSERT INTO workflow_commands
                (id, run_id, kind, payload_json, dedupe_key, available_at)
                VALUES (?, ?, 'resume_approval', ?, ?, ?)""",
                (command_id, run_id, json_text({"request_id": request_id, "resume": resume}), f"approval-resume:{decision_id}", timestamp),
            )
            self._audit_locked(
                conn, run_id, actor, "approval_decided", f"approval-decided:{decision_id}",
                {"request_id": request_id, "decision_id": decision_id, "decision": decision, "role": role},
            )
            response = {
                "run_id": run_id, "request_id": request_id, "decision_id": decision_id,
                "decision": decision, "actor": actor, "role": role,
                "status": "queued", "command_id": command_id,
            }
            conn.execute(
                """INSERT INTO request_receipts
                (owner, route, idempotency_key, body_hash, response_json, status_code, run_id, created_at)
                VALUES (?, ?, ?, ?, ?, 202, ?, ?)""",
                (owner, route, idempotency_key, body_hash, json_text(response), run_id, timestamp),
            )
            return response, False

    def apply_reconciliation_resolution(
        self,
        *,
        owner: str,
        run_id: str,
        request_id: str,
        idempotency_key: str,
        body_hash: str,
        resolution: str,
        reason: str | None,
        payload: dict[str, Any],
        expected_request_version: int,
        actor: str = "local-operator",
        role: str = "approver",
    ) -> tuple[dict[str, Any], bool]:
        allowed = {"verified_success", "verified_not_executed", "unresolved"}
        if resolution not in allowed:
            raise ApprovalConflict(f"resolution must be one of {sorted(allowed)}")
        if role not in {"approver", "local-operator-approver"}:
            raise ApprovalConflict("principal role cannot resolve reconciliations")
        if resolution == "verified_success":
            if not payload.get("provider_ref"):
                raise ApprovalConflict("verified_success requires provider_ref")
            if payload.get("output") is not None and not isinstance(payload["output"], dict):
                raise ApprovalConflict("resolution output must be an object")
        route = f"POST /runs/{run_id}/reconciliations/{request_id}/resolution"
        with self.transaction(immediate=True) as conn:
            receipt = conn.execute(
                "SELECT * FROM request_receipts WHERE owner=? AND route=? AND idempotency_key=?",
                (owner, route, idempotency_key),
            ).fetchone()
            if receipt:
                if receipt["body_hash"] != body_hash:
                    raise IdempotencyConflict("Idempotency-Key was already used with a different body")
                return json.loads(receipt["response_json"]), True

            request = conn.execute(
                "SELECT * FROM human_requests WHERE id=? AND run_id=?", (request_id, run_id)
            ).fetchone()
            if not request:
                raise NotFound(request_id)
            if request["kind"] != "tool_reconciliation":
                raise ApprovalConflict("request is not a tool reconciliation")
            run = conn.execute(
                "SELECT owner, status, input_revision FROM workflow_runs WHERE id=?", (run_id,)
            ).fetchone()
            if not run or run["owner"] != owner:
                raise ApprovalConflict("principal does not own this run")
            if not run or run["status"] != "waiting_approval":
                raise ApprovalConflict("run is not waiting for reconciliation")
            if request["status"] != "pending":
                raise ApprovalConflict("reconciliation request is no longer pending")
            if request["version"] != expected_request_version:
                raise ApprovalConflict("stale reconciliation request version")
            if request["expires_at"] <= now():
                timestamp = now()
                conn.execute(
                    "UPDATE human_requests SET status='expired', decided_at=? WHERE id=?",
                    (timestamp, request_id),
                )
                self._audit_locked(
                    conn, run_id, "worker", "reconciliation_expired",
                    f"reconciliation-expired:{request_id}", {},
                )
                conn.commit()
                raise ApprovalConflict("reconciliation request has expired")

            binding = json.loads(request["binding_json"])
            invocation = conn.execute(
                "SELECT * FROM tool_invocations WHERE id=? AND run_id=? AND owner=?",
                (binding.get("invocation_id"), run_id, owner),
            ).fetchone()
            if not invocation or invocation["status"] != "outcome_unknown":
                raise ApprovalConflict("tool invocation is not awaiting reconciliation")
            if binding.get("input_hash") != invocation["input_hash"]:
                raise ApprovalConflict("reconciliation binding no longer matches invocation")
            artifact = conn.execute(
                "SELECT content_hash FROM artifacts WHERE id=? AND run_id=?",
                (binding.get("artifact_id"), run_id),
            ).fetchone()
            if not artifact or artifact["content_hash"] != binding.get("artifact_hash"):
                raise ApprovalConflict("reconciliation artifact binding is stale")
            if binding.get("policy_version") != REVIEW_POLICY_VERSION:
                raise ApprovalConflict("reconciliation policy version is stale")
            if binding.get("input_revision") != run["input_revision"]:
                raise ApprovalConflict("reconciliation input revision is stale")

            timestamp = now()
            decision_id = uid()
            decision_payload = {"resolution": resolution, **payload}
            payload_hash = sha256_text(body_hash + ":" + json_text(decision_payload))
            conn.execute(
                """INSERT INTO human_decisions
                (id, request_id, run_id, actor, actor_role, decision, reason, payload_hash,
                 expected_request_version, created_at, decision_payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    decision_id, request_id, run_id, actor, role, resolution, reason,
                    payload_hash, expected_request_version, timestamp, json_text(decision_payload),
                ),
            )
            conn.execute(
                """UPDATE human_requests SET status='resolved', version=version+1,
                decided_at=?, decision_id=? WHERE id=?""",
                (timestamp, decision_id, request_id),
            )
            command_id = uid()
            resume = {
                "resolution": resolution, "decision_id": decision_id,
                "request_id": request_id, **payload,
            }
            conn.execute(
                """INSERT INTO workflow_commands
                (id, run_id, kind, payload_json, dedupe_key, available_at)
                VALUES (?, ?, 'resume_reconciliation', ?, ?, ?)""",
                (
                    command_id, run_id, json_text({"request_id": request_id, "resume": resume}),
                    f"reconciliation-resume:{decision_id}", timestamp,
                ),
            )
            self._audit_locked(
                conn, run_id, actor, "reconciliation_resolved",
                f"reconciliation-resolved:{decision_id}",
                {"request_id": request_id, "decision_id": decision_id, "resolution": resolution, "role": role},
            )
            response = {
                "run_id": run_id, "request_id": request_id, "decision_id": decision_id,
                "resolution": resolution, "actor": actor, "role": role,
                "status": "queued", "command_id": command_id,
            }
            conn.execute(
                """INSERT INTO request_receipts
                (owner, route, idempotency_key, body_hash, response_json, status_code, run_id, created_at)
                VALUES (?, ?, ?, ?, ?, 202, ?, ?)""",
                (owner, route, idempotency_key, body_hash, json_text(response), run_id, timestamp),
            )
            return response, False

    def apply_clarification_response(
        self,
        *,
        owner: str,
        run_id: str,
        request_id: str,
        idempotency_key: str,
        body_hash: str,
        response_text: str,
        reason: str | None,
        expected_request_version: int,
        actor: str = "local-operator",
        role: str = "operator",
    ) -> tuple[dict[str, Any], bool]:
        if not response_text.strip() or len(response_text) > MAX_CLARIFICATION_CHARS:
            raise ApprovalConflict(f"clarification response must be 1-{MAX_CLARIFICATION_CHARS} characters")
        if role not in {"operator", "local-operator-approver"}:
            raise ApprovalConflict("principal role cannot answer clarifications")
        route = f"POST /runs/{run_id}/clarifications/{request_id}/response"
        with self.transaction(immediate=True) as conn:
            receipt = conn.execute(
                "SELECT * FROM request_receipts WHERE owner=? AND route=? AND idempotency_key=?",
                (owner, route, idempotency_key),
            ).fetchone()
            if receipt:
                if receipt["body_hash"] != body_hash:
                    raise IdempotencyConflict("Idempotency-Key was already used with a different body")
                return json.loads(receipt["response_json"]), True
            request = conn.execute(
                "SELECT * FROM human_requests WHERE id=? AND run_id=?", (request_id, run_id)
            ).fetchone()
            if not request:
                raise NotFound(request_id)
            if request["kind"] != "clarification":
                raise ApprovalConflict("request is not a clarification")
            run = conn.execute(
                "SELECT owner, status, input_revision FROM workflow_runs WHERE id=?", (run_id,)
            ).fetchone()
            if not run or run["owner"] != owner:
                raise ApprovalConflict("principal does not own this run")
            if run["status"] != "waiting_approval":
                raise ApprovalConflict("run is not waiting for clarification")
            if request["status"] != "pending":
                raise ApprovalConflict("clarification request is no longer pending")
            if request["version"] != expected_request_version:
                raise ApprovalConflict("stale clarification request version")
            if request["expires_at"] <= now():
                timestamp = now()
                conn.execute(
                    "UPDATE human_requests SET status='expired', decided_at=? WHERE id=?",
                    (timestamp, request_id),
                )
                self._audit_locked(
                    conn, run_id, "worker", "clarification_expired",
                    f"clarification-expired:{request_id}", {},
                )
                conn.commit()
                raise ApprovalConflict("clarification request has expired")
            binding = json.loads(request["binding_json"])
            if binding.get("input_revision") != run["input_revision"]:
                raise ApprovalConflict("clarification input revision is stale")
            original = conn.execute(
                """SELECT content, version FROM input_snapshots
                WHERE run_id=? AND kind='posting' ORDER BY version DESC LIMIT 1""", (run_id,)
            ).fetchone()
            if not original or original["content"] is None:
                raise ApprovalConflict("posting snapshot is missing")
            clarified_posting = (
                original["content"].replace("Clarification required: yes", "").rstrip()
                + "\n\nClarification:\n" + response_text.strip()
            )
            if len(clarified_posting) + len(self.get_inputs(run_id).get("cv", "")) > MAX_INPUT_CHARS:
                raise ApprovalConflict(f"clarified input exceeds {MAX_INPUT_CHARS} characters")
            timestamp = now()
            new_revision = run["input_revision"] + 1
            conn.execute(
                """INSERT INTO input_snapshots
                (id, run_id, owner, kind, content, content_hash, version, created_at)
                VALUES (?, ?, ?, 'posting', ?, ?, ?, ?)""",
                (uid(), run_id, owner, clarified_posting, sha256_text(clarified_posting), new_revision, timestamp),
            )
            decision_id = uid()
            decision_payload = {"response": response_text.strip()}
            payload_hash = sha256_text(body_hash + ":" + json_text(decision_payload))
            conn.execute(
                """INSERT INTO human_decisions
                (id, request_id, run_id, actor, actor_role, decision, reason, payload_hash,
                 expected_request_version, created_at, decision_payload_json)
                VALUES (?, ?, ?, ?, ?, 'provided', ?, ?, ?, ?, ?)""",
                (
                    decision_id, request_id, run_id, actor, role, reason, payload_hash,
                    expected_request_version, timestamp, json_text(decision_payload),
                ),
            )
            conn.execute(
                """UPDATE human_requests SET status='resolved', version=version+1,
                decided_at=?, decision_id=? WHERE id=?""",
                (timestamp, decision_id, request_id),
            )
            conn.execute(
                """UPDATE workflow_runs SET input_revision=?, status='queued',
                current_node='clarification_interrupt', updated_at=? WHERE id=?""",
                (new_revision, timestamp, run_id),
            )
            command_id = uid()
            resume = {"response": response_text.strip(), "decision_id": decision_id, "request_id": request_id}
            conn.execute(
                """INSERT INTO workflow_commands
                (id, run_id, kind, payload_json, dedupe_key, available_at)
                VALUES (?, ?, 'resume_clarification', ?, ?, ?)""",
                (
                    command_id, run_id, json_text({"request_id": request_id, "resume": resume}),
                    f"clarification-resume:{decision_id}", timestamp,
                ),
            )
            self._audit_locked(
                conn, run_id, actor, "clarification_provided",
                f"clarification-provided:{decision_id}",
                {"request_id": request_id, "decision_id": decision_id, "input_revision": new_revision, "role": role},
            )
            result = {
                "run_id": run_id, "request_id": request_id, "decision_id": decision_id,
                "input_revision": new_revision, "status": "queued", "command_id": command_id,
            }
            conn.execute(
                """INSERT INTO request_receipts
                (owner, route, idempotency_key, body_hash, response_json, status_code, run_id, created_at)
                VALUES (?, ?, ?, ?, ?, 202, ?, ?)""",
                (owner, route, idempotency_key, body_hash, json_text(result), run_id, timestamp),
            )
            return result, False

    def claim_next_command(self) -> dict[str, Any] | None:
        with self.transaction(immediate=True) as conn:
            row = conn.execute(
                """SELECT * FROM workflow_commands
                WHERE status='pending' AND available_at <= ?
                ORDER BY available_at, id LIMIT 1""", (now(),),
            ).fetchone()
            if not row:
                return None
            timestamp = now()
            conn.execute(
                """UPDATE workflow_commands
                SET status='processing', attempts=attempts+1, processing_started_at=?
                WHERE id=? AND status='pending'""", (timestamp, row["id"]),
            )
            claimed = dict(row)
            claimed["status"] = "processing"
            claimed["attempts"] = row["attempts"] + 1
            return claimed

    def recover_processing_commands(self) -> int:
        with self.transaction(immediate=True) as conn:
            cursor = conn.execute(
                """UPDATE workflow_commands SET status='pending', processing_started_at=NULL
                WHERE status='processing'"""
            )
            return cursor.rowcount

    def recover_expired_human_requests(self) -> int:
        """Expire stale human pauses and cancel their runs before new work."""
        with self.transaction(immediate=True) as conn:
            rows = conn.execute(
                """SELECT h.id, h.run_id FROM human_requests h
                JOIN workflow_runs r ON r.id=h.run_id
                WHERE h.status='pending' AND h.expires_at <= ?
                AND r.status='waiting_approval'""",
                (now(),),
            ).fetchall()
            for row in rows:
                timestamp = now()
                conn.execute(
                    "UPDATE human_requests SET status='expired', decided_at=? WHERE id=?",
                    (timestamp, row["id"]),
                )
                self._audit_locked(
                    conn, row["run_id"], "worker", "human_request_expired",
                    f"human-expired:{row['id']}", {"request_id": row["id"]},
                )
                conn.execute(
                    """UPDATE workflow_runs SET status='cancelled', outcome='cancelled',
                    current_node='cancelled', updated_at=?, completed_at=? WHERE id=?""",
                    (timestamp, timestamp, row["run_id"]),
                )
                self._audit_locked(
                    conn, row["run_id"], "worker", "run_cancelled",
                    f"expired-run-cancelled:{row['id']}",
                    {"request_id": row["id"], "reason": "human request expired"},
                )
            return len(rows)

    def incomplete_result_runs(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT r.* FROM workflow_runs r
            JOIN workflow_results wr ON wr.run_id=r.id
            WHERE r.status NOT IN ('completed', 'failed', 'cancelled')"""
        ).fetchall()
        return [dict(row) for row in rows]

    def reconcile_completed_projection(self, run_id: str, checkpoint_ref: str) -> None:
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT status FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            if not row or row["status"] == "completed":
                return
            result_row = conn.execute(
                "SELECT outcome FROM workflow_results WHERE run_id=?", (run_id,)
            ).fetchone()
            outcome = result_row["outcome"] if result_row else "completed"
            timestamp = now()
            conn.execute(
                """UPDATE workflow_runs SET status='completed', outcome=?, current_node='completed',
                checkpoint_ref=?, updated_at=?, completed_at=COALESCE(completed_at, ?) WHERE id=?""",
                (outcome, checkpoint_ref, timestamp, timestamp, run_id),
            )
            self._audit_locked(
                conn, run_id, "worker", "run_completed", f"run-completed:{run_id}",
                {"checkpoint_ref": checkpoint_ref, "recovered_projection": True},
            )

    def command_done(self, command_id: str) -> None:
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE workflow_commands SET status='consumed', consumed_at=? WHERE id=?",
                (now(), command_id),
            )

    def mark_failed(self, command_id: str, run_id: str, error: str) -> None:
        timestamp = now()
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE workflow_commands SET status='consumed', consumed_at=?, last_error=? WHERE id=?",
                (timestamp, error[:1000], command_id),
            )
            conn.execute(
                "UPDATE workflow_runs SET status='failed', outcome='failed', error=?, "
                "current_node='failed', updated_at=? WHERE id=?",
                (error[:1000], timestamp, run_id),
            )
            self._audit_locked(
                conn, run_id, "worker", "run_failed", f"run-failed:{command_id}:{timestamp}",
                {"error": error[:1000]},
            )

    def set_running(self, run_id: str) -> None:
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE workflow_runs SET status='running', started_at=COALESCE(started_at, ?), "
                "updated_at=? WHERE id=? AND status IN ('queued','running','waiting_approval')",
                (now(), now(), run_id),
            )

    def mark_waiting_approval(
        self, run_id: str, command_id: str, checkpoint_ref: str, request_id: str,
        current_node: str = "approval_interrupt",
    ) -> None:
        with self.transaction(immediate=True) as conn:
            timestamp = now()
            conn.execute(
                """UPDATE workflow_runs SET status='waiting_approval', current_node=?,
                checkpoint_ref=?, updated_at=? WHERE id=?""",
                (current_node, checkpoint_ref, timestamp, run_id),
            )
            conn.execute(
                "UPDATE workflow_commands SET status='consumed', consumed_at=? WHERE id=?",
                (timestamp, command_id),
            )
            self._audit_locked(
                conn, run_id, "worker",
                "run_waiting_approval" if current_node == "approval_interrupt" else "run_waiting_reconciliation",
                f"waiting-{current_node}:{request_id}",
                {"request_id": request_id, "checkpoint_ref": checkpoint_ref},
            )

    def set_current_node(self, run_id: str, node: str) -> None:
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE workflow_runs SET current_node=?, updated_at=? WHERE id=?",
                (node, now(), run_id),
            )

    def is_cancel_requested(self, run_id: str) -> bool:
        row = self.conn.execute(
            "SELECT cancel_requested_at FROM workflow_runs WHERE id=?", (run_id,)
        ).fetchone()
        return bool(row and row["cancel_requested_at"])

    def request_cancel(self, run_id: str) -> dict[str, Any]:
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise NotFound(run_id)
            if row["status"] in ("completed", "failed", "cancelled"):
                return dict(row)
            timestamp = now()
            if row["status"] == "waiting_approval":
                conn.execute(
                    """UPDATE workflow_runs SET status='cancelled', outcome='cancelled',
                    current_node='cancelled', cancel_requested_at=?, updated_at=?, completed_at=? WHERE id=?""",
                    (timestamp, timestamp, timestamp, run_id),
                )
                self._audit_locked(conn, run_id, "api", "cancel_requested", f"cancel:{run_id}", {})
                self._audit_locked(conn, run_id, "api", "run_cancelled", f"run-cancelled:{run_id}", {})
                return self.get_run(run_id)  # type: ignore[return-value]
            conn.execute(
                "UPDATE workflow_runs SET cancel_requested_at=?, status='cancel_requested', updated_at=? WHERE id=?",
                (timestamp, timestamp, run_id),
            )
            self._audit_locked(conn, run_id, "api", "cancel_requested", f"cancel:{run_id}", {})
        return self.get_run(run_id)  # type: ignore[return-value]

    def cancel_run(self, run_id: str, command_id: str) -> None:
        with self.transaction(immediate=True) as conn:
            timestamp = now()
            conn.execute(
                "UPDATE workflow_commands SET status='consumed', consumed_at=? WHERE id=?",
                (timestamp, command_id),
            )
            conn.execute(
                "UPDATE workflow_runs SET status='cancelled', outcome='cancelled', current_node='cancelled', "
                "updated_at=?, completed_at=? WHERE id=?",
                (timestamp, timestamp, run_id),
            )
            self._audit_locked(conn, run_id, "worker", "run_cancelled", f"run-cancelled:{run_id}", {})

    def request_retry(self, run_id: str) -> dict[str, Any]:
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise NotFound(run_id)
            if row["status"] != "failed":
                raise ValueError("only failed runs can be retried")
            conn.execute(
                "UPDATE workflow_runs SET status='queued', outcome=NULL, error=NULL, current_node='queued', "
                "cancel_requested_at=NULL, updated_at=? WHERE id=?", (now(), run_id),
            )
            command_id = uid()
            conn.execute(
                """INSERT INTO workflow_commands
                (id, run_id, kind, payload_json, dedupe_key, available_at)
                VALUES (?, ?, 'retry', ?, ?, ?)""",
                (command_id, run_id, json_text({"run_id": run_id}), f"retry:{run_id}:{command_id}", now()),
            )
            self._audit_locked(conn, run_id, "api", "retry_requested", f"retry:{command_id}", {})
        return {"run_id": run_id, "status": "queued", "command_id": command_id}

    def get_step_result(self, run_id: str, node: str, input_revision: int, node_version: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """SELECT output_json FROM step_results
            WHERE run_id=? AND node=? AND input_revision=? AND node_version=?""",
            (run_id, node, input_revision, node_version),
        ).fetchone()
        return json.loads(row["output_json"]) if row else None

    def save_step_result(self, run_id: str, node: str, input_revision: int, node_version: str, output: dict[str, Any]) -> None:
        output_json = json_text(output)
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT OR IGNORE INTO step_results
                (id, run_id, node, input_revision, node_version, output_json, output_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (uid(), run_id, node, input_revision, node_version, output_json, sha256_text(output_json), now()),
            )
            self._audit_locked(
                conn, run_id, "worker", "step_result_saved", f"step-result:{run_id}:{node}:{input_revision}:{node_version}",
                {"node": node, "reused": False},
            )

    def reserve_attempt(self, run_id: str, node: str) -> tuple[str, int]:
        with self.transaction(immediate=True) as conn:
            row = conn.execute(
                "SELECT llm_attempts_used, llm_attempt_budget FROM workflow_runs WHERE id=?", (run_id,)
            ).fetchone()
            if not row:
                raise NotFound(run_id)
            if row["llm_attempts_used"] >= row["llm_attempt_budget"]:
                raise BudgetExhausted(f"LLM attempt budget exhausted for {run_id}")
            number = row["llm_attempts_used"] + 1
            attempt_id = uid()
            timestamp = now()
            conn.execute(
                "UPDATE workflow_runs SET llm_attempts_used=?, updated_at=? WHERE id=?",
                (number, timestamp, run_id),
            )
            conn.execute(
                """INSERT INTO call_attempts
                (id, run_id, node, attempt_number, status, started_at)
                VALUES (?, ?, ?, ?, 'started', ?)""",
                (attempt_id, run_id, node, number, timestamp),
            )
            self._audit_locked(
                conn, run_id, "worker", "call_attempt_started", f"attempt-started:{attempt_id}",
                {"node": node, "attempt_number": number},
            )
            return attempt_id, number

    def finish_attempt(self, attempt_id: str, status: str, error: str | None = None) -> None:
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE call_attempts SET status=?, error=?, completed_at=? WHERE id=?",
                (status, error[:1000] if error else None, now(), attempt_id),
            )

    def fake_call(self, node: str) -> int:
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT INTO fake_provider_counters(provider, node, count) VALUES ('offline', ?, 1)
                ON CONFLICT(provider, node) DO UPDATE SET count=count+1""", (node,)
            )
            row = conn.execute(
                "SELECT count FROM fake_provider_counters WHERE provider='offline' AND node=?", (node,)
            ).fetchone()
            return int(row["count"])

    def fake_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT node, count FROM fake_provider_counters WHERE provider='offline'"
        ).fetchall()
        return {row["node"]: row["count"] for row in rows}

    def persist_result(self, run_id: str, result: dict[str, Any], outcome: str = "completed") -> None:
        result_json = json_text(result)
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT INTO workflow_results(run_id, outcome, result_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET outcome=excluded.outcome, result_json=excluded.result_json, updated_at=excluded.updated_at""",
                (run_id, outcome, result_json, now(), now()),
            )
            self._audit_locked(
                conn, run_id, "worker", "result_persisted", f"result-persisted:{run_id}",
                {"outcome": outcome},
            )

    def finalize_run(self, run_id: str, command_id: str, checkpoint_ref: str) -> None:
        with self.transaction(immediate=True) as conn:
            timestamp = now()
            result_row = conn.execute(
                "SELECT outcome FROM workflow_results WHERE run_id=?", (run_id,)
            ).fetchone()
            outcome = result_row["outcome"] if result_row else "completed"
            conn.execute(
                "UPDATE workflow_runs SET status='completed', outcome=?, current_node='completed', "
                "checkpoint_ref=?, updated_at=?, completed_at=? WHERE id=?",
                (outcome, checkpoint_ref, timestamp, timestamp, run_id),
            )
            conn.execute(
                "UPDATE workflow_commands SET status='consumed', consumed_at=? WHERE id=?",
                (timestamp, command_id),
            )
            self._audit_locked(
                conn, run_id, "worker", "run_completed", f"run-completed:{run_id}",
                {"checkpoint_ref": checkpoint_ref},
            )

    def _audit_locked(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        actor: str,
        event_type: str,
        event_key: str,
        payload: dict[str, Any],
    ) -> None:
        existing = conn.execute("SELECT 1 FROM audit_events WHERE event_key=?", (event_key,)).fetchone()
        if existing:
            return
        row = conn.execute(
            "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM audit_events WHERE run_id=?", (run_id,)
        ).fetchone()
        conn.execute(
            """INSERT INTO audit_events
            (id, run_id, sequence_no, actor, event_type, event_key, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (uid(), run_id, row[0], actor, event_type, event_key, json_text(payload), now()),
        )
