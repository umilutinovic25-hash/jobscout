"""Typed offline OpenAPI surface for the sandbox mutation contract.

The worker may use :class:`LocalSandbox` directly for a network-free demo. This
app exposes the same contract for a later separate-process deployment without
changing the durable idempotency rules. Dispatch requires the bearer token in
``JOBSCOUT_SANDBOX_TOKEN``. The approval itself is checked by the worker, so give
the token only to the worker side.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from ..auth import bearer_matches
from .sandbox import LocalSandbox, SandboxConflict, SandboxOutcomeUnknown, SandboxPolicyError


class SandboxDispatchRequest(BaseModel):
    action_id: str = Field(min_length=1, max_length=300)
    idempotency_key: str = Field(min_length=1, max_length=500)
    target_identity: Literal["local-review"]
    payload: dict[str, Any]


class SandboxDispatchResponse(BaseModel):
    status: Literal["succeeded"]
    case_id: str
    provider_ref: str
    action_id: str
    idempotency_key: str


def create_app(path: str | Path) -> FastAPI:
    sandbox: LocalSandbox | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal sandbox
        sandbox = LocalSandbox(path)
        try:
            yield
        finally:
            if sandbox is not None:
                sandbox.close()

    app = FastAPI(
        title="JobScout Offline Sandbox",
        version="sandbox-1",
        lifespan=lifespan,
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/dispatch", response_model=SandboxDispatchResponse)
    def dispatch(
        request: SandboxDispatchRequest, authorization: str | None = Header(None),
    ) -> dict[str, Any]:
        if not bearer_matches(authorization, os.getenv("JOBSCOUT_SANDBOX_TOKEN")):
            raise HTTPException(401, "a valid sandbox token is required", {"WWW-Authenticate": "Bearer"})
        if sandbox is None:
            raise HTTPException(503, "sandbox is not ready")
        try:
            return sandbox.dispatch(
                action_id=request.action_id,
                idempotency_key=request.idempotency_key,
                target_identity=request.target_identity,
                payload=request.payload,
            )
        except SandboxPolicyError as exc:
            raise HTTPException(403, str(exc)) from exc
        except SandboxConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except SandboxOutcomeUnknown as exc:
            raise HTTPException(504, str(exc)) from exc

    return app


_default_data_dir = Path(os.getenv("JOBSCOUT_SANDBOX_DATA_DIR", ".jobscout-sandbox"))
app = create_app(_default_data_dir / "sandbox.sqlite3")
