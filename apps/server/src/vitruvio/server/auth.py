"""Gateway authentication and registry secrets scoped to one request or job."""

from __future__ import annotations

import os
import secrets
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from vitruvio.kernel import Secret, UsageError
from vitruvio.runtime.registry import delegated_bearer, normalize_reference

HEADER = "X-Registry-Authorization"
OUTPUT_HEADER = "X-Registry-Output-Authorization"
credential: ContextVar[Secret | None] = ContextVar("registry_header", default=None)
output_credential: ContextVar[Secret | None] = ContextVar("registry_output_header", default=None)
"""What an ingestion publishes with. Separate from :data:`credential`, which only ever has to read the source."""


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
        presented: dict[str, Secret | None] = {}
        for header in (HEADER, OUTPUT_HEADER):
            raw = request.headers.get(header)
            if raw is not None and (
                not raw.startswith("Bearer ") or not raw[7:] or len(raw) > 8192 or any(c.isspace() for c in raw[7:])
            ):
                return JSONResponse({"detail": "invalid registry authorization"}, 400)
            presented[header] = Secret(raw[7:], header) if raw else None
        scope = delegated_bearer.set(None)
        token = credential.set(presented[HEADER])
        output = output_credential.set(presented[OUTPUT_HEADER])
        try:
            return await call_next(request)
        finally:
            output_credential.reset(output)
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


INGESTION_HEADER_DOC: dict[str, Any] = {
    **REGISTRY_HEADER_DOC,
    "parameters": [
        *REGISTRY_HEADER_DOC["parameters"],
        {
            "name": OUTPUT_HEADER,
            "in": "header",
            "required": False,
            "description": "Bearer token that may pull from and push to output.repository. Required with a delegated source.",
            "schema": {"type": "string", "format": "password", "writeOnly": True},
        },
    ],
}


def require_output(source: str, output: str | None) -> None:
    """
    Refuse a delegated job that could not publish, before any of its work is done.

    A delegated job never writes to its source: a token that could would let a worker move the source's own tags.
    So the destination has to be another repository, with a token of its own.
    """
    from vitruvio.server.brain import DestinationRefusedError, require_approved_registry

    if output is not None:
        require_approved_registry(output, field="output.repository")
    if credential.get() is None:
        if output_credential.get() is not None:
            raise UsageError(f"{OUTPUT_HEADER} needs {HEADER} as well")
        return
    if output is None or output_credential.get() is None:
        raise DestinationRefusedError(
            "a delegated ingestion needs output.repository and a credential to publish there",
            hint=f"send the credential in {OUTPUT_HEADER}",
        )
    if normalize_reference(output)[1].lower() == normalize_reference(source)[1].lower():
        raise DestinationRefusedError("output.repository must differ from the source repository")


@contextmanager
def publishing(repository: str) -> Iterator[None]:
    """Use the output credential, when there is one, for the registry calls made inside."""
    secret = output_credential.get()
    if secret is None:
        yield
        return
    scope = delegated_bearer.set((normalize_reference(repository)[1], secret))
    try:
        yield
    finally:
        delegated_bearer.reset(scope)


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
