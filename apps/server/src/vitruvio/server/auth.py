"""Gateway authentication and registry secrets scoped to one request or job."""

from __future__ import annotations

import os
import secrets
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from vitruvio.kernel import Secret
from vitruvio.runtime.registry import delegated_bearer, normalize_reference

HEADER = "X-Registry-Authorization"
credential: ContextVar[Secret | None] = ContextVar("registry_header", default=None)


def insecure_local() -> bool:
    return os.environ.get("VITRUVIO_SERVER_INSECURE_LOCAL") == "1"


def validate_auth() -> None:
    token = os.environ.get("VITRUVIO_SERVER_AUTH_TOKEN", "")
    if not token.strip() and not insecure_local():
        raise RuntimeError("Set VITRUVIO_SERVER_AUTH_TOKEN or explicitly opt into --insecure-local")


def install_auth(app: FastAPI) -> None:
    """Keep the gateway token separate from the delegated registry identity."""

    app.description = (
        "Hosted requests require Authorization: Bearer <gateway token> except for health probes. "
        "Registry operations also require a delegated X-Registry-Authorization bearer."
    )

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        expected = os.environ.get("VITRUVIO_SERVER_AUTH_TOKEN")
        if request.url.path in {"/health/live", "/health/ready"}:
            return await call_next(request)
        if not (expected or "").strip() and not insecure_local():
            return JSONResponse({"detail": "authentication unavailable"}, 503)
        if expected and not secrets.compare_digest(
            request.headers.get("authorization", "").encode(), f"Bearer {expected}".encode()
        ):
            return JSONResponse({"detail": "authentication required"}, 401, headers={"WWW-Authenticate": "Bearer"})
        raw = request.headers.get(HEADER)
        if raw is not None and (
            not raw.startswith("Bearer ") or not raw[7:] or len(raw) > 8192 or any(c.isspace() for c in raw[7:])
        ):
            return JSONResponse({"detail": "invalid registry authorization"}, 400)
        scope = delegated_bearer.set(None)
        token = credential.set(Secret(raw[7:], HEADER) if raw else None)
        try:
            return await call_next(request)
        finally:
            credential.reset(token)
            delegated_bearer.reset(scope)


REGISTRY_HEADER_DOC: dict[str, Any] = {
    "responses": {
        "401": {"description": "Missing or invalid gateway bearer"},
        "403": {"description": "Missing delegation or refused destination"},
    },
    "parameters": [
        {
            "name": HEADER,
            "in": "header",
            "required": False,
            "description": "Bearer token required for hosted registry access. Optional only in insecure local mode.",
            "schema": {"type": "string", "format": "password", "writeOnly": True},
        }
    ],
}


def bind_repository(repository: str, secret: Secret | None) -> None:
    """Bind once at the HTTP or job boundary, before creating worker threads."""
    from vitruvio.server.brain import DestinationRefusedError, local_registry, require_approved_registry

    if secret is None and not insecure_local():
        raise DestinationRefusedError("a delegated registry credential is required")
    if secret:
        if local_registry() is not None:
            raise DestinationRefusedError("registry credentials cannot target a filesystem")
        require_approved_registry(repository)
        delegated_bearer.set((normalize_reference(repository)[1], secret))
