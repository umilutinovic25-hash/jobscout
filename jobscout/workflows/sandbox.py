"""Small offline mutation gateway with durable idempotency receipts.

This is deliberately a local fake recipient. It exercises the same response-loss
and reconciliation boundary as an external mutation, without making network
calls or claiming exactly-once semantics for a real provider.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

from .repository import json_text, now, sha256_text


class SandboxConflict(ValueError):
    pass


class SandboxPolicyError(SandboxConflict):
    pass


class SandboxOutcomeUnknown(RuntimeError):
    """The recipient did not provide a trustworthy success response."""

    pass


class LocalSandbox:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(self.path), timeout=30, isolation_level=None, check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sandbox_receipts (
                idempotency_key TEXT PRIMARY KEY,
                action_id TEXT NOT NULL UNIQUE,
                input_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                provider_ref TEXT NOT NULL,
                output_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sandbox_cases (
                id TEXT PRIMARY KEY,
                action_id TEXT NOT NULL UNIQUE,
                content_hash TEXT NOT NULL,
                artifact_content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

    def close(self) -> None:
        self.conn.close()

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sandbox_receipts WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        if not row:
            return None
        return self._receipt(row)

    def dispatch(
        self, **kwargs: Any
    ) -> dict[str, Any]:
        with self._lock:
            return self._dispatch_locked(**kwargs)

    def _dispatch_locked(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        target_identity: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        self._validate_action(action_id, target_identity, payload)
        if os.getenv("JOBSCOUT_SANDBOX_FORCE_UNKNOWN") == "1":
            raise SandboxOutcomeUnknown("offline sandbox simulated a timeout before its receipt")
        input_json = json_text(payload)
        input_hash = sha256_text(input_json)
        with self._transaction():
            existing = self.conn.execute(
                "SELECT * FROM sandbox_receipts WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if existing:
                if existing["action_id"] != action_id or existing["input_hash"] != input_hash:
                    raise SandboxConflict("sandbox idempotency key was reused with different input")
                return self._receipt(existing)

            by_action = self.conn.execute(
                "SELECT * FROM sandbox_receipts WHERE action_id=?", (action_id,)
            ).fetchone()
            if by_action:
                if by_action["input_hash"] != input_hash:
                    raise SandboxConflict("sandbox action was reused with different input")
                return self._receipt(by_action)

            case_id = f"case-{uuid.uuid4()}"
            created_at = now()
            artifact_content = str(payload.get("artifact_content", ""))
            self.conn.execute(
                "INSERT INTO sandbox_cases(id, action_id, content_hash, artifact_content, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (case_id, action_id, sha256_text(artifact_content), artifact_content, created_at),
            )
            output = {
                "status": "succeeded",
                "case_id": case_id,
                "provider_ref": f"local-sandbox:{case_id}",
                "action_id": action_id,
                "idempotency_key": idempotency_key,
            }
            self.conn.execute(
                "INSERT INTO sandbox_receipts "
                "(idempotency_key, action_id, input_hash, status, provider_ref, output_json, created_at, updated_at) "
                "VALUES (?, ?, ?, 'succeeded', ?, ?, ?, ?)",
                (idempotency_key, action_id, input_hash, output["provider_ref"], json_text(output), created_at, created_at),
            )

        if os.getenv("JOBSCOUT_CRASH_AFTER_SANDBOX_EFFECT") == "1":
            # The effect and the recipient receipt are committed. The caller
            # intentionally never observes the response in this process.
            os._exit(70)
        return output

    @staticmethod
    def _validate_action(action_id: str, target_identity: str, payload: dict[str, Any]) -> None:
        parts = action_id.split(":")
        if (
            len(parts) != 3
            or parts[0] != "artifact-apply"
            or not parts[1]
            or not parts[2].isdigit()
            or target_identity != "local-review"
        ):
            raise SandboxPolicyError("sandbox action or target is not allowlisted")
        expected_keys = {
            "artifact_id", "artifact_version", "artifact_hash", "artifact_content",
            "input_revision", "target_identity",
        }
        if set(payload) != expected_keys or payload.get("target_identity") != target_identity:
            raise SandboxPolicyError("sandbox payload does not match the typed action contract")
        if payload["artifact_version"] != int(parts[2]) or payload["input_revision"] < 1:
            raise SandboxPolicyError("sandbox artifact binding is invalid")
        if not isinstance(payload["artifact_content"], str) or not payload["artifact_content"].strip():
            raise SandboxPolicyError("sandbox artifact content is empty")
        if not re.fullmatch(r"[0-9a-f]{64}", str(payload["artifact_hash"])):
            raise SandboxPolicyError("sandbox artifact hash is invalid")
        if payload["artifact_id"] != parts[1] or sha256_text(payload["artifact_content"]) != payload["artifact_hash"]:
            raise SandboxPolicyError("sandbox artifact does not match the approved binding")

    def case_count(self) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*) AS count FROM sandbox_cases").fetchone()
        return int(row["count"])

    def _receipt(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "status": row["status"],
            "provider_ref": row["provider_ref"],
            **json.loads(row["output_json"]),
        }

    class _Transaction:
        def __init__(self, owner: "LocalSandbox"):
            self.owner = owner

        def __enter__(self) -> None:
            self.owner.conn.execute("BEGIN IMMEDIATE")

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            if exc_type:
                self.owner.conn.rollback()
            else:
                self.owner.conn.commit()

    def _transaction(self) -> "LocalSandbox._Transaction":
        return self._Transaction(self)
