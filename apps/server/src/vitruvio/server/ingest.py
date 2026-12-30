"""HTTP submission and observation of Redis-backed ingest jobs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import redis.asyncio as redis
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from redis.exceptions import OutOfMemoryError, RedisError, ResponseError, WatchError

from vitruvio.kernel import ConfigError, ExitCode, UsageError, VitruvioError
from vitruvio.server.auth import (
    INGESTION_HEADER_DOC,
    bind_repository_async,
    credential,
    credential_scheme,
    output_credential,
    output_credential_scheme,
    require_output_async,
    validate_auth,
)
from vitruvio.server.brain import make_service, require_approved_proposers
from vitruvio.server.models import IngestionRequest
from vitruvio.server.response import envelope, failure, install_errors

logger = logging.getLogger(__name__)

STREAM = "vitruvio:ingest:jobs"
JOB_PREFIX = "vitruvio:ingest:job:"
IDEMPOTENCY_PREFIX = "vitruvio:ingest:idem:"
RESULT_TTL = 7 * 24 * 60 * 60
EXPIRED = "CREDENTIAL_EXPIRED"
"""The failure of a job whose delegated token ran out, which a repeated submission with a fresh one undoes."""
QUEUE_SHARE = 0.75
"""How much of the memory Redis is allowed may be in use when a job is accepted. The rest is for the workers."""


class IdempotencyKeyReusedError(VitruvioError):
    code = "IDEMPOTENCY_KEY_REUSED"
    exit_code = ExitCode.USAGE
    http_status = 409


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    validate_auth()
    from vitruvio.server.job_secrets import validate_job_credential_key

    validate_job_credential_key()
    client = redis.from_url(
        os.environ.get("VITRUVIO_SERVER_REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
    )
    app.state.redis = client
    try:
        yield
    finally:
        await client.aclose()


app = FastAPI(title="Vitruvio Ingest API", version="1", lifespan=lifespan)
install_errors(app)


@app.exception_handler(RedisError)
async def queue_unavailable(request: Request, error: RedisError) -> JSONResponse:
    """Redis is down, or full: with ``noeviction`` it refuses a job rather than forget another one."""
    logger.warning("the job queue refused a request: %s", error)
    return failure(
        request.url.path,
        503,
        "QUEUE_UNAVAILABLE",
        type(error).__name__,
        "the job queue is unavailable",
        hint=None,
        retryable=True,
    )


@app.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
async def ready() -> dict[str, str]:
    await app.state.redis.ping()
    return {"status": "ok"}


@app.post("/v1/ingestions", status_code=202, openapi_extra=INGESTION_HEADER_DOC)
async def submit(
    request: IngestionRequest,
    idempotency_key: Annotated[
        str | None,
        Header(description="Names this submission. Repeating it with the same body returns the job it created."),
    ] = None,
) -> dict[str, Any]:
    if idempotency_key is not None and not (0 < len(idempotency_key) <= 255 and idempotency_key.isprintable()):
        raise UsageError("Idempotency-Key must be 1 to 255 printable characters")
    if request.config.actor is None:
        raise ConfigError("ingestion requires a declared actor in config.actor")
    secret = credential.get()
    await bind_repository_async(request.brain.repository, secret)
    await require_output_async(request.brain.repository, request.output.repository if request.output else None)
    # Older workers reject unknown fields, even when their value is null.
    absent: dict[str, Any] = {}
    if request.brain.expected_manifest_digest is None:
        absent["brain"] = {"expected_manifest_digest"}
    if request.output is None:
        absent["output"] = True
    if request.publish == "signed":
        absent["publish"] = True
    payload = request.model_dump_json(exclude=absent)
    ceiling = int(os.environ.get("VITRUVIO_SERVER_MAX_JOB_BYTES", str(8 * 1024 * 1024)))
    if len(payload.encode("utf-8")) > ceiling:
        raise HTTPException(status_code=413, detail=f"job request exceeds the {ceiling} byte limit")

    def validate_config() -> None:
        require_approved_proposers(request.items)
        with tempfile.TemporaryDirectory(prefix="vitruvio-validate-") as work:
            service = make_service(Path(work), request.brain, request.config, assisted_by=request.assisted_by)
            service.session.close()

    await asyncio.to_thread(validate_config)

    size = len(payload.encode("utf-8"))
    app.state.submitting += size
    try:
        job_id, status = await _enqueue(app.state.redis, request, payload, idempotency_key)
    finally:
        app.state.submitting -= size
    return envelope("ingest.submit", {"job_id": job_id, "status": status, "status_url": f"/v1/ingestions/{job_id}"})


async def _require_room(client: Any) -> None:
    """
    Refuse a job that would leave the workers without memory.

    A full Redis with ``noeviction`` refuses every write. The workers need a few to finish a job, and finishing jobs is
    what frees memory, so a queue allowed to fill Redis could never drain.
    """
    try:
        memory = await client.info("memory")
    except ResponseError:
        return  # Not every managed Redis allows it.
    limit = int(memory.get("maxmemory", 0))
    # Submissions that arrive together all read the same figure, so each counts the others too.
    if limit and int(memory["used_memory"]) + app.state.submitting > limit * QUEUE_SHARE:
        raise OutOfMemoryError("the job queue is full")


def _held_credentials() -> dict[str, str]:
    """The delegated secrets a queued job must keep until it finishes. Schemes travel with them."""
    held: dict[str, str] = {}
    if secret := credential.get():
        held["registry_bearer"] = secret.reveal()
        held["registry_scheme"] = credential_scheme.get()
    if secret := output_credential.get():
        held["output_bearer"] = secret.reveal()
        held["output_scheme"] = output_credential_scheme.get()
    return held


async def _enqueue(
    client: Any, request: IngestionRequest, payload: str, idempotency_key: str | None
) -> tuple[str, str]:
    """
    Create the job, or find the one an earlier attempt at this submission created.

    The key and the job are written in one transaction. Written apart, a crash between them would leave either a job
    nobody can find again or a key naming a job that never existed.

    Returns:
        tuple[str, str]: The job and its status.
    """
    # Defaults are left out, so a field added by an upgrade does not make a retry look like a different request.
    fingerprint = hashlib.sha256(
        json.dumps(request.model_dump(mode="json", exclude_defaults=True), sort_keys=True).encode()
    ).hexdigest()
    from vitruvio.server.job_secrets import seal_fields

    bearer = seal_fields(_held_credentials())
    # Hashed because the caller chooses it, and nothing needs to read it back.
    claim = IDEMPOTENCY_PREFIX + hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    async with client.pipeline(transaction=True) as pipe:
        while True:
            try:
                if claim is not None:
                    await pipe.watch(claim)
                    if held := await pipe.get(claim):
                        job_id, _, earlier = held.partition(":")
                        if earlier != fingerprint:
                            raise IdempotencyKeyReusedError("this Idempotency-Key was used for a different request")
                        key = f"{JOB_PREFIX}{job_id}"
                        await pipe.watch(key)
                        status, error = await pipe.hmget(key, "status", "error")
                        if status in {"queued", "running"} and bearer:
                            # The first token is short-lived and may expire before a worker, or its next attempt, needs it.
                            pipe.multi()
                            pipe.hset(key, mapping=bearer)
                            await pipe.execute()
                        elif status == "failed" and bearer and json.loads(error or "{}").get("code") == EXPIRED:
                            # Nothing was wrong with the job, and a new one would repeat what this one may have published.
                            await _require_room(client)
                            now = datetime.now(UTC).isoformat()
                            fresh = {"status": "queued", "updated_at": now, "request": payload, **bearer}
                            pipe.multi()
                            pipe.hdel(key, "error", "attempts")
                            pipe.hset(key, mapping=fresh)
                            pipe.expire(key, RESULT_TTL)
                            pipe.expire(claim, RESULT_TTL)
                            pipe.xadd(STREAM, {"job_id": job_id})
                            await pipe.execute()
                            status = "queued"
                        if status is not None:
                            return job_id, status
                await _require_room(client)
                job_id = uuid.uuid4().hex
                key = f"{JOB_PREFIX}{job_id}"
                now = datetime.now(UTC).isoformat()
                pipe.multi()
                pipe.hset(
                    key,
                    mapping={
                        "id": job_id,
                        "status": "queued",
                        "created_at": now,
                        "updated_at": now,
                        "request": payload,
                        **bearer,
                    },
                )
                pipe.expire(key, RESULT_TTL)
                pipe.xadd(STREAM, {"job_id": job_id})
                if claim is not None:
                    pipe.set(claim, f"{job_id}:{fingerprint}", ex=RESULT_TTL)
                await pipe.execute()
                return job_id, "queued"
            except WatchError:
                continue


@app.get("/v1/ingestions/{job_id}")
async def status(job_id: str) -> dict[str, Any]:
    values: dict[str, str] = await app.state.redis.hgetall(f"{JOB_PREFIX}{job_id}")
    if not values:
        raise HTTPException(status_code=404, detail="job not found")
    result = json.loads(values["result"]) if "result" in values else None
    items = [json.loads(value) for key, value in values.items() if key.startswith("item:")]
    items.sort(key=lambda item: item["index"])
    if result is not None:
        # An earlier release stored the items inside the result.
        items = result.setdefault("items", items)
    data: dict[str, Any] = {
        "job_id": job_id,
        "status": values["status"],
        "created_at": values["created_at"],
        "updated_at": values["updated_at"],
        "items": items,
    }
    if "pages_sent" in values:
        data["pages_sent"] = int(values["pages_sent"])
    if result is not None:
        data["result"] = result
    if "error" in values:
        data["error"] = json.loads(values["error"])
    return envelope("ingest.status", data)


app.state.submitting = 0
"""Bytes of the jobs this process is storing right now."""
