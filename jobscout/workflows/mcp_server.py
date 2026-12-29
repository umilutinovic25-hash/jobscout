"""Optional MCP v2 surface for the typed local sandbox action.

This is an adapter over the same allowlist and durable idempotency boundary as
``sandbox_api``. It does not expose arbitrary tool execution. The SDK is an
optional dependency so the offline SQLite/API install remains lightweight.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Mapping

from ..auth import bearer_matches
from .sandbox import LocalSandbox, SandboxConflict, SandboxOutcomeUnknown, SandboxPolicyError

try:  # Keep importing the base package safe when the optional extra is absent.
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - exercised only without the optional extra
    Context = Any  # type: ignore[misc,assignment]

    class ToolError(RuntimeError):
        pass


def authorize_headers(headers: Mapping[str, str] | None, expected_token: str | None) -> bool:
    """Check the local bearer-token contract without accepting tool arguments as identity."""
    if not expected_token:
        return headers is None  # only stdio and in-memory calls have no HTTP request
    return bearer_matches((headers or {}).get("authorization"), expected_token)


def create_mcp_server(
    path: str | Path,
    *,
    shared_token: str | None = None,
    timeout_seconds: float = 10.0,
) -> Any:
    """Create an MCP server exposing one typed, allowlisted sandbox tool.

    ``shared_token`` is intended for a local Streamable HTTP profile. For
    production HTTP, use the SDK's OAuth/token-verifier integration instead of
    a static token.
    """
    try:
        from mcp.server import MCPServer
    except ImportError as exc:  # pragma: no cover - optional deployment path
        raise RuntimeError("install MCP support with `uv sync --extra mcp`") from exc

    configured_token = shared_token or os.getenv("JOBSCOUT_MCP_SHARED_TOKEN")

    @asynccontextmanager
    async def lifespan(_server: Any):
        sandbox = LocalSandbox(path)
        try:
            yield {"sandbox": sandbox}
        finally:
            sandbox.close()

    mcp = MCPServer(
        name="JobScout Offline Sandbox",
        version="sandbox-mcp-1",
        instructions="Only apply the exact approved artifact action to local-review.",
        lifespan=lifespan,
    )

    @mcp.tool(structured_output=True)
    async def apply_artifact(
        action_id: str,
        idempotency_key: str,
        target_identity: Literal["local-review"],
        payload: dict[str, Any],
        ctx: Context,
    ) -> dict[str, Any]:
        """Apply one approved artifact to the allowlisted local review target."""
        if not authorize_headers(ctx.request_context.request.headers if ctx.request_context.request else None, configured_token):
            raise ToolError("unauthorized MCP request")
        sandbox = ctx.request_context.lifespan_context["sandbox"]
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    sandbox.dispatch,
                    action_id=action_id,
                    idempotency_key=idempotency_key,
                    target_identity=target_identity,
                    payload=payload,
                ),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise ToolError("sandbox dispatch timed out") from exc
        except (SandboxPolicyError, SandboxConflict, SandboxOutcomeUnknown) as exc:
            raise ToolError(str(exc)) from exc

    return mcp


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run the JobScout MCP sandbox server")
    parser.add_argument("--sandbox-db", type=Path, default=Path(".jobscout-sandbox/mcp.sqlite3"))
    parser.add_argument("--transport", choices=("stdio", "streamable-http", "sse"), default="stdio")
    args = parser.parse_args()
    if args.transport != "stdio" and not os.getenv("JOBSCOUT_MCP_SHARED_TOKEN"):
        parser.error(f"--transport {args.transport} requires JOBSCOUT_MCP_SHARED_TOKEN")
    server = create_mcp_server(args.sandbox_db)
    server.run(transport=args.transport)
    return 0


if __name__ == "__main__":  # pragma: no cover - thin CLI wrapper
    raise SystemExit(main())
