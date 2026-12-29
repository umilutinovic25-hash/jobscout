from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path

import pytest

from jobscout.workflows.mcp_server import authorize_headers, create_mcp_server
from jobscout.workflows.sandbox import LocalSandbox


def test_mcp_bearer_contract_does_not_accept_tool_identity():
    assert authorize_headers(None, None) is True
    assert authorize_headers({"authorization": "Bearer local-secret"}, "local-secret") is True
    assert authorize_headers({"authorization": "Bearer wrong"}, "local-secret") is False
    assert authorize_headers({"x-jobscout-owner": "other"}, "local-secret") is False


def test_mcp_in_memory_tool_is_typed_allowlisted_and_idempotent(tmp_path: Path):
    mcp = pytest.importorskip("mcp")
    from mcp import Client

    artifact_hash = hashlib.sha256(b"Synthetic approved artifact").hexdigest()
    payload = {
        "artifact_id": "artifact-1",
        "artifact_version": 1,
        "artifact_hash": artifact_hash,
        "artifact_content": "Synthetic approved artifact",
        "input_revision": 1,
        "target_identity": "local-review",
    }

    async def exercise():
        async with Client(mcp_server) as client:
            tools = await client.list_tools()
            assert [tool.name for tool in tools.tools] == ["apply_artifact"]
            first = await client.call_tool(
                "apply_artifact",
                {"action_id": "artifact-apply:artifact-1:1", "idempotency_key": "mcp-1", "target_identity": "local-review", "payload": payload},
            )
            second = await client.call_tool(
                "apply_artifact",
                {"action_id": "artifact-apply:artifact-1:1", "idempotency_key": "mcp-1", "target_identity": "local-review", "payload": payload},
            )
            assert not first.is_error and not second.is_error
            assert first.structured_content == second.structured_content

    mcp_server = create_mcp_server(tmp_path / "sandbox.sqlite3")
    asyncio.run(exercise())


def test_mcp_timeout_is_a_tool_error_without_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mcp = pytest.importorskip("mcp")
    from mcp import Client

    def slow_dispatch(self, **_kwargs):
        time.sleep(0.05)
        return {"status": "succeeded"}

    monkeypatch.setattr(LocalSandbox, "dispatch", slow_dispatch)
    mcp_server = create_mcp_server(tmp_path / "sandbox.sqlite3", timeout_seconds=0.001)

    async def exercise():
        async with Client(mcp_server) as client:
            result = await client.call_tool(
                "apply_artifact",
                {
                    "action_id": "artifact-apply:artifact-1:1",
                    "idempotency_key": "mcp-timeout-1",
                    "target_identity": "local-review",
                    "payload": {
                        "artifact_id": "artifact-1",
                        "artifact_version": 1,
                        "artifact_hash": hashlib.sha256(b"Synthetic approved artifact").hexdigest(),
                        "artifact_content": "Synthetic approved artifact",
                        "input_revision": 1,
                        "target_identity": "local-review",
                    },
                },
            )
            assert result.is_error
            assert "timed out" in result.content[0].text

    asyncio.run(exercise())
