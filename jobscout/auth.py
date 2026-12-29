"""Request authentication for the HTTP API.

Two modes, both off by default, so an unconfigured API rejects every protected request:

- ``JOBSCOUT_API_TOKENS``: JSON object that maps each bearer token to its owner and role.
- ``JOBSCOUT_LOCAL_NO_AUTH=1``: no credentials, for loopback use on one machine only.

Owner and role never come from request headers or bodies.
"""
from __future__ import annotations

import hmac
import json
import os
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

ROLES = {"viewer", "operator", "approver"}
LOCAL_OWNER = "local"
LOCAL_ROLE = "local-operator-approver"
MIN_TOKEN_CHARS = 32
LOOPBACK_CLIENTS = {"127.0.0.1", "::1"}
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def bearer_matches(authorization: str | None, expected: str | None) -> bool:
    """Constant-time bearer check. A missing expected token never matches."""
    scheme, _, supplied = (authorization or "").partition(" ")
    if not expected or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(supplied.strip().encode(), expected.encode())


def _principal(owner: str, role: str) -> dict[str, str]:
    return {"owner": owner, "role": role, "actor": f"{owner}:{role}"}


def _load_tokens(raw: str) -> dict[str, dict[str, str]]:
    try:
        tokens = json.loads(raw)
        valid = isinstance(tokens, dict) and bool(tokens) and all(
            len(token) >= MIN_TOKEN_CHARS
            and isinstance(entry["owner"], str) and entry["owner"].strip()
            and entry["role"] in ROLES
            for token, entry in tokens.items()
        )
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        # Do not echo the value: it contains credentials.
        raise HTTPException(503, "JOBSCOUT_API_TOKENS is not valid")
    return tokens


def _is_local_request(request: Request) -> bool:
    """Loopback peer and Host, and not sent by another site through the user's browser."""
    host = request.headers.get("host", "")
    try:
        hostname = urlsplit(f"//{host}").hostname
    except ValueError:
        return False
    if not request.client or request.client.host not in LOOPBACK_CLIENTS or hostname not in LOOPBACK_HOSTS:
        return False
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{host}":
        return False
    return request.headers.get("sec-fetch-site", "none") in {"none", "same-origin"}


def current_principal(request: Request) -> dict[str, str]:
    raw_tokens = os.getenv("JOBSCOUT_API_TOKENS")
    if raw_tokens is not None:
        authorization = request.headers.get("authorization")
        for token, entry in _load_tokens(raw_tokens).items():
            if bearer_matches(authorization, token):
                return _principal(entry["owner"], entry["role"])
        raise HTTPException(401, "a valid bearer token is required", {"WWW-Authenticate": "Bearer"})
    if os.getenv("JOBSCOUT_LOCAL_NO_AUTH") == "1":
        if not _is_local_request(request):
            raise HTTPException(403, "local mode accepts only same-origin loopback requests")
        return _principal(LOCAL_OWNER, LOCAL_ROLE)
    raise HTTPException(
        401, "set JOBSCOUT_API_TOKENS, or JOBSCOUT_LOCAL_NO_AUTH=1 for loopback use",
        {"WWW-Authenticate": "Bearer"},
    )
