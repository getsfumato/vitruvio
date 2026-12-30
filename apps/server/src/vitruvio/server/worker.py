"""A Redis Streams worker; each delivery owns a disposable local OCI layout and a fenced lease on its job.

Two things a worker can get wrong are guarded structurally rather than by convention:

* **A stale attempt writing over a live one.** A worker that stops heartbeating for longer than the lease -- paused,
  partitioned, swapped out -- loses the job, and another worker takes it. The first may still be running. Every
  state change, the publication included, is conditioned on a per-attempt token that Redis compares in the same
  transaction, so the stale attempt's writes are refused server-side rather than by its own belief about ownership.
* **Calling a publication failed because the response was lost.** ``push`` can land and then raise. The prepared
  artifact identity is recorded before the push, and a failure after that point checks the registry before the job
  is finalized; an answer it cannot get leaves the job recoverable rather than terminal.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import os
import shutil
import signal
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import redis
from redis.exceptions import ExecAbortError, OutOfMemoryError, ResponseError, WatchError

from vitruvio.kernel import ExitCode, VitruvioError
from vitruvio.server.brain import InstalledBrain, install, local_registry, make_service, resolve_remote
from vitruvio.server.ingest import JOB_PREFIX, QUEUE_SHARE, RESULT_TTL, STREAM
from vitruvio.server.models import BrainRef, IngestionRequest
from vitruvio.server.processing import _sign_governed, process_job

GROUP = "vitruvio-ingest-workers"
LEASE_PREFIX = "vitruvio:ingest:lease:"
LEASE_TTL_MS = 120_000
"""How long a job stays owned without a heartbeat; also how idle a delivery must be before another worker claims it."""
HEARTBEAT_SECONDS = 10
POLL_SECONDS = 5
"""How long an idle worker waits for a job before it looks for abandoned ones."""
REDIS_TIMEOUT_SECONDS = 30
"""Must exceed :data:`POLL_SECONDS`, or an idle worker takes its own wait for a dead connection."""
FULL_WAIT_SECONDS = 5
STOP_SECONDS = 3
FULL = (OutOfMemoryError, ExecAbortError)
"""How a full Redis refuses a write: at the command, or at the end of the transaction that holds it."""
FINISHED = "vitruvio:ingest:finished"
"""The jobs that ended, by time, so that the oldest reports are the first to be shortened."""
LISTED = "vitruvio:ingest:finished:complete"
"""Set once every finished job is either in :data:`FINISHED` or already short."""
LISTED_SECONDS = 60 * 60
"""How long :data:`LISTED` is believed. Workers of an earlier release may still finish jobs, during a rolling upgrade or
after a rollback, and those are in no list."""
REPORT_SHARE = 0.5
"""Above this share of the memory of Redis, finished jobs keep only a summary. It is below the share ``ingest`` stops at,
so that reports alone never refuse a job."""
DEAD_CONSUMER_MS = 60 * 60 * 1000
"""How long a consumer that holds nothing may be silent before its name is removed from the group."""
EXIT_IDLE = 3
"""``worker --once`` found nothing to run."""
EXIT_PENDING = 4
"""``worker --once`` ran a job that is not finished, so its delivery stays queued for a later worker."""
TERMINAL = frozenset({"completed", "partial", "failed"})
logger = logging.getLogger(__name__)


class OwnershipLostError(VitruvioError):
    """This attempt's lease lapsed or passed to another worker, so it must stop writing."""

    code = "INGEST_OWNERSHIP_LOST"
    exit_code = ExitCode.BUSY
    retryable = True
    http_status = 409


class PublicationMismatchError(VitruvioError):
    """The job's output tag names an artifact other than the one this job prepared."""

    code = "INGEST_OUTPUT_MISMATCH"
    exit_code = ExitCode.DIVERGED
    http_status = 409


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _failure(error: Exception) -> dict[str, Any]:
    if not isinstance(error, VitruvioError):
        logger.exception("unexpected ingest job error", exc_info=error)
        return {"code": "INTERNAL", "message": "internal processing error", "hint": None, "retryable": False}
    return {
        "code": error.code,
        "message": error.message,
        "hint": error.hint,
        "retryable": error.retryable,
    }


def _summary(field: str, value: str) -> str:
    """A stored report without what each item produced. Its outcome, its errors and the published output stay."""
    if field not in {"result", "prepared"} and not field.startswith("item:"):
        return value
    report = json.loads(value)
    for item in report.get("items", [report]):
        if item.pop("data", None) is not None:
            item["data_dropped"] = True
    return json.dumps(report)


def _without_items(result: dict[str, Any]) -> str:
    """The reports of the items are stored once, each in its own field, so that a job never holds two copies of them."""
    return json.dumps({name: value for name, value in result.items() if name != "items"})


def _attempt_count(value: str) -> int:
    count = int(value)
    if count < 0:
        raise ValueError("invalid attempt count")
    return count


def _expired(raw: str) -> bool:
    """An unverified JWT can only shorten a job's life. The registry still authorizes every request."""
    try:
        _, payload, _ = raw.split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "==="))
        expiry = claims.get("exp") if isinstance(claims, dict) else None
        return isinstance(expiry, (int, float)) and expiry <= time.time()
    except (ValueError, RecursionError):
        return False  # Opaque credential.


def _delegation_expired(values: dict[str, str]) -> bool:
    """
    Whether a token this attempt still needs has expired.

    Once an artifact is prepared, it may already be published, and only the destination can tell. So an expired source
    token does not stop the job until the destination has answered that the output is not there.
    """
    source, output = values.get("registry_bearer", ""), values.get("output_bearer", "")
    source_expired = values.get("registry_scheme", "Bearer") != "Basic" and _expired(source)
    output_expired = values.get("output_scheme", "Bearer") != "Basic" and _expired(output)
    if output and "prepared" in values:
        return output_expired
    return source_expired or output_expired


class Lease:
    """
    One attempt's ownership of a job, fenced by a token every state change is conditioned on.

    Redis holds the token under a TTL. ``WATCH``/``MULTI`` rather than a Lua script, so the same code runs against
    fakeredis in the tests; the comparison and the write are one transaction either way.
    """

    def __init__(self, client: redis.Redis, job_id: str) -> None:
        self.client = client
        self.key = f"{LEASE_PREFIX}{job_id}"
        self.token = uuid.uuid4().hex
        self.lost = threading.Event()

    def acquire(self) -> bool:
        return bool(self.client.set(self.key, self.token, nx=True, px=LEASE_TTL_MS))

    def guarded(self, *commands: Callable[[Any], Any]) -> bool:
        """Run commands atomically, only while this attempt still holds the lease. False when it does not."""
        with self.client.pipeline(transaction=True) as pipe:
            while True:
                try:
                    pipe.watch(self.key)
                    if pipe.get(self.key) != self.token:
                        pipe.unwatch()
                        self.lost.set()
                        return False
                    pipe.multi()
                    for command in commands:
                        command(pipe)
                    pipe.execute()
                    return True
                except WatchError:
                    continue

    def renew(self) -> bool:
        return self.guarded(lambda pipe: pipe.pexpire(self.key, LEASE_TTL_MS))

    def release(self) -> None:
        self.guarded(lambda pipe: pipe.delete(self.key))


class Worker:
    def __init__(self, client: redis.Redis) -> None:
        self.max_attempts = int(os.environ.get("VITRUVIO_WORKER_MAX_ATTEMPTS", "3"))
        if self.max_attempts < 1:
            raise ValueError("VITRUVIO_WORKER_MAX_ATTEMPTS must be positive")
        self.client = client
        self.name = f"worker-{uuid.uuid4().hex[:12]}"
        self.lease: Lease | None = None
        """The job this process is running, if any."""
        try:
            # Creating a group needs memory even when it exists, and a full Redis must not stop a worker from starting.
            if any(group["name"] == GROUP for group in cast(Any, self.client.xinfo_groups(STREAM))):
                return
        except ResponseError:
            pass  # No stream yet.
        try:
            self.client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise

    def _write(self, key: str, lease: Lease, **fields: str) -> None:
        fields["updated_at"] = _now()
        if not lease.guarded(
            lambda pipe: pipe.hset(key, mapping=cast(Any, fields)),
            lambda pipe: pipe.expire(key, RESULT_TTL),
        ):
            raise OwnershipLostError("this attempt no longer owns the job")

    def _finish(self, key: str, lease: Lease, **fields: str) -> None:
        """
        Record a terminal state and, in the same transaction, discard what the job no longer needs.

        What a failed job prepared may still have to be recovered, so it stays.
        """
        fields["updated_at"] = _now()
        spent = ["request", "registry_bearer", "output_bearer", "registry_scheme", "output_scheme"]
        if "result" in fields:
            spent += ["prepared", "prepared_digest"]
        now = time.time()
        if not lease.guarded(
            lambda pipe: pipe.hset(key, mapping=cast(Any, fields)),
            lambda pipe: pipe.hdel(key, *spent),
            lambda pipe: pipe.expire(key, RESULT_TTL),
            lambda pipe: pipe.zadd(FINISHED, {key: now}),
            lambda pipe: pipe.zremrangebyscore(FINISHED, 0, now - RESULT_TTL),
        ):
            raise OwnershipLostError("this attempt no longer owns the job")

    def _above(self, share: float) -> bool:
        try:
            memory = cast(Any, self.client.info("memory"))
        except ResponseError:
            return False  # Not every managed Redis allows it.
        limit = int(memory.get("maxmemory", 0))
        return bool(limit) and int(memory["used_memory"]) > limit * share

    def make_room(self) -> None:
        """Shorten finished reports, oldest first, while Redis is above :data:`REPORT_SHARE` of its memory."""
        while self._above(REPORT_SHARE):
            oldest = cast(Any, self.client.zrange(FINISHED, 0, 0))
            if oldest:
                if self._shorten(oldest[0]):
                    self.client.zrem(FINISHED, oldest[0])
            else:
                if not self.client.exists(LISTED):
                    self._shorten_unlisted()
                return

    def _shorten_unlisted(self) -> None:
        """Shorten the jobs that an earlier release finished, which it did not add to :data:`FINISHED`."""
        ended = []
        for key in self.client.scan_iter(f"{JOB_PREFIX}*", count=500):
            status, updated = cast(Any, self.client.hmget(key, "status", "updated_at"))
            if status in TERMINAL:
                ended.append((updated or "", key))
        # Twice, because a full Redis takes the shorter values only after the copies of enough jobs are gone.
        for _, key in sorted(ended) + sorted(ended):
            if not self._above(REPORT_SHARE):
                return
            self._shorten(key)
        # Every job that this release ends from now on is listed, so no other worker reads them all again for a while.
        with contextlib.suppress(*FULL):
            self.client.set(LISTED, 1, ex=LISTED_SECONDS)

    def _shorten(self, key: str) -> bool:
        """
        Drop what the items of a finished job produced. False when the job changed meanwhile.

        A full Redis refuses even a smaller value but never a removal, so what can only be removed goes first.
        """
        with self.client.pipeline(transaction=True) as pipe:
            try:
                pipe.watch(key)
                values = cast(dict[str, str], pipe.hgetall(key))
                # A failed job may have been submitted again since.
                if values.get("status") not in TERMINAL:
                    return True
                shorter = {name: text for name, value in values.items() if (text := _summary(name, value)) != value}
                items = [name for name in values if name.startswith("item:")]
                copies = ["prepared", "prepared_digest"] if "result" in values else []
                if "items" in json.loads(values.get("result", "{}")):
                    copies += items
                if copies:
                    pipe.multi()
                    pipe.hdel(key, *copies)
                    pipe.execute()
                    pipe.watch(key)
                shorter = {name: text for name, text in shorter.items() if name not in copies}
                if shorter:
                    pipe.multi()
                    pipe.hset(key, mapping=cast(Any, shorter))
                    pipe.execute()
            except WatchError:
                return False
            except FULL:
                pipe.reset()
                if items:
                    self.client.hdel(key, *items)
        return True

    @staticmethod
    def _verify_output(request: IngestionRequest, target: BrainRef, expected: str, work: Path) -> InstalledBrain:
        probe = make_service(work, target, request.config, assisted_by=request.assisted_by)
        return install(probe, target, expected)

    def _recovered(self, values: dict[str, str], request: IngestionRequest) -> dict[str, Any] | None:
        """:meth:`_recover`, with the credential of the repository it reads and completes."""
        from vitruvio.server.auth import publishing

        with publishing(request.output_repository):
            return asyncio.run(self._recover(values, request))

    async def _recover(self, values: dict[str, str], request: IngestionRequest) -> dict[str, Any] | None:
        """
        What an interrupted publication actually left in the registry, verified rather than assumed.

        ``None`` when the output tag is absent, which means the push never landed. Otherwise the tag must name the
        prepared manifest, the artifact must verify, and a governed head must be authorized: ``push`` uploads the
        manifest before the signature referrers, so a worker that died in between left a head a consumer sees as
        unsigned. That case is completed here, with the keys the request named, and then verified from the registry
        again before it is reported as published. A draft is complete without signatures, so it is only verified.
        """
        result: dict[str, Any] = json.loads(values["prepared"])
        output = result["output"]
        target = BrainRef(repository=output["repository"], tag=output["tag"])
        expected = values["prepared_digest"]
        with tempfile.TemporaryDirectory(prefix="vitruvio-recover-") as work:
            config = request.config
            if request.publish == "draft" and config.authenticity.get("unsigned") == "refuse":
                # That asks for a signed source. The draft is this job's own output, and is checked by its digest.
                config = config.model_copy(update={"authenticity": {**config.authenticity, "unsigned": "warn"}})
            probe = make_service(Path(work), target, config, assisted_by=request.assisted_by)
            try:
                remote = await asyncio.to_thread(resolve_remote, target)
            except VitruvioError as error:
                if error.code == "REFERENCE_NOT_FOUND":
                    return None
                raise
            if remote.digest != expected:
                raise PublicationMismatchError("the job output tag names a different artifact than this job prepared")
            installed = await asyncio.to_thread(install, probe, target, expected)
            completable = installed.governed and request.publish != "draft"
            if completable and installed.authenticity.get("state") != "authorized":
                _sign_governed(probe, request.sign_with, result)
                await asyncio.to_thread(probe.push, target.repository, tag=target.tag, local=local_registry())
                with tempfile.TemporaryDirectory(prefix="vitruvio-recover-verify-") as check:
                    installed = await asyncio.to_thread(self._verify_output, request, target, expected, Path(check))
                if installed.authenticity.get("state") != "authorized":
                    raise VitruvioError(
                        "the published output is not authorized even after its signatures were completed"
                    )
        if installed.governed:
            result["attribution"] = installed.attribution
        result["warnings"] = [
            *result.get("warnings", []),
            *[w for w in installed.warnings if w not in result.get("warnings", [])],
        ]
        result["status"] = "partial" if result["failed"] else "completed"
        return result

    def _stop(self, key: str, lease: Lease, code: str) -> bool:
        message = (
            "delegation expired; submit a newly authorized request"
            if code == "CREDENTIAL_EXPIRED"
            else "attempt limit reached; verify any prepared output before resubmitting"
        )
        error = {"code": code, "message": message, "retryable": False, "hint": None}
        self._finish(key, lease, status="failed", error=json.dumps(error))
        return True

    def _run_job(self, job_id: str, lease: Lease) -> bool:
        """Drive one job to a terminal state. True when the delivery can be acknowledged."""
        key = f"{JOB_PREFIX}{job_id}"
        values = cast(dict[str, str], self.client.hgetall(key))
        if not values or values["status"] in TERMINAL:
            return True
        from vitruvio.server.job_secrets import JobCredentialError, reveal_fields

        try:
            values = reveal_fields(values)
            attempts = _attempt_count(values.get("attempts", "0"))
            request = IngestionRequest.model_validate_json(values["request"])
        except Exception as error:
            # The request survives until a terminal state is recorded, so this is a hash somebody edited by hand.
            # It must not wedge the stream. An unreadable credential is the same outcome: fail the job, do not crash.
            failure = (
                {
                    "code": "CREDENTIAL_UNREADABLE",
                    "message": "the stored registry credential could not be read",
                    "retryable": False,
                    "hint": None,
                }
                if isinstance(error, JobCredentialError)
                else _failure(error)
            )
            self._finish(key, lease, status="failed", error=json.dumps(failure))
            return True

        from vitruvio.kernel import Secret
        from vitruvio.runtime.registry import delegated_bearer, delegated_scheme
        from vitruvio.runtime.registry_guard import guarded_registry_hosts
        from vitruvio.server.auth import bind_repository, credential_scheme, output_credential, output_credential_scheme

        scope = delegated_bearer.set(None)
        scheme_scope = delegated_scheme.set("Bearer")
        guarded = guarded_registry_hosts.set(frozenset())
        expired = _delegation_expired(values)
        raw, output = values.get("registry_bearer"), values.get("output_bearer")
        output_scope = output_credential.set(Secret(output, "job") if output else None)
        output_scheme_scope = output_credential_scheme.set(values.get("output_scheme", "Bearer"))
        source_scheme_scope = credential_scheme.set(values.get("registry_scheme", "Bearer"))
        try:
            if expired:
                return self._stop(key, lease, "CREDENTIAL_EXPIRED")
            if attempts >= self.max_attempts:
                return self._stop(key, lease, "RETRIES_EXHAUSTED")
            self._write(key, lease, attempts=str(attempts + 1))
            bind_repository(request.brain.repository, Secret(raw, "job") if raw else None)
            return self._execute(job_id, lease, key, values, request)
        except OwnershipLostError:
            raise
        except FULL:
            # Nothing is wrong with the job, so this attempt does not count. It runs again once there is room.
            lease.guarded(lambda pipe: pipe.hdel(key, "attempts"))
            raise
        except VitruvioError as error:
            self._finish(key, lease, status="failed", error=json.dumps(_failure(error)))
            return True
        finally:
            credential_scheme.reset(source_scheme_scope)
            output_credential_scheme.reset(output_scheme_scope)
            output_credential.reset(output_scope)
            guarded_registry_hosts.reset(guarded)
            delegated_scheme.reset(scheme_scope)
            delegated_bearer.reset(scope)

    def _execute(self, job_id: str, lease: Lease, key: str, values: dict[str, str], request: IngestionRequest) -> bool:
        def prepared(result: dict[str, Any], digest: str) -> None:
            self._write(key, lease, prepared=_without_items(result), prepared_digest=digest)

        def progress(index: int, result: dict[str, Any]) -> None:
            field, report = f"item:{index}", json.dumps(result)
            self.make_room()
            if self._above(QUEUE_SHARE):
                report = _summary(field, report)
            self._write(key, lease, **{field: report})

        try:
            self._write(key, lease, status="running", attempt=lease.token, worker=self.name)
            recovered = self._recovered(values, request) if "prepared" in values else None
            if (
                recovered is None
                and values.get("registry_scheme", "Bearer") != "Basic"
                and _expired(values.get("registry_bearer", ""))
            ):
                return self._stop(key, lease, "CREDENTIAL_EXPIRED")
            # Kept with the job: another attempt goes on counting, and a job that fails still says what it cost.
            result = recovered or asyncio.run(
                process_job(
                    request,
                    job_id,
                    prepared,
                    progress,
                    sent=int(values.get("pages_sent", "0")),
                    spending=lambda total: self._write(key, lease, pages_sent=str(total)),
                )
            )
            self._finish(key, lease, status=result["status"], result=_without_items(result))
            return True
        except OwnershipLostError:
            logger.warning(
                "job %s: attempt %s lost its lease; its state belongs to the current owner", job_id, lease.token
            )
            return False
        except FULL:
            raise
        except Exception as error:
            return self._fail(key, lease, request, error, values)

    def _fail(  # noqa: PLR0911
        self, key: str, lease: Lease, request: IngestionRequest, error: Exception, used: dict[str, str]
    ) -> bool:
        """
        Finalize a failed attempt -- unless its push may have landed, in which case the registry decides.

        Returns False, leaving the job ``running`` with its request and prepared record intact, when the registry
        cannot answer: the delivery stays pending and the check runs again on the next claim. A job whose ``used`` token
        ran out fails at once, even if a repeated submission left a fresh one: waiting for the next claim would spend that one
        too, and submitting again starts the job right away.
        """
        from vitruvio.server.job_secrets import JobCredentialError, reveal_fields

        try:
            latest = reveal_fields(cast(dict[str, str], self.client.hgetall(key)))
        except JobCredentialError:
            latest = cast(dict[str, str], self.client.hgetall(key))
            for name in ("registry_bearer", "output_bearer"):
                latest.pop(name, None)
        latest.update(
            {
                name: used[name]
                for name in ("registry_bearer", "output_bearer", "registry_scheme", "output_scheme")
                if name in used
            }
        )

        def retry() -> bool:
            if _delegation_expired(latest):
                return self._stop(key, lease, "CREDENTIAL_EXPIRED")
            if int(latest.get("attempts", "0")) >= self.max_attempts:
                return self._stop(key, lease, "RETRIES_EXHAUSTED")
            return False

        if _delegation_expired(latest):
            return self._stop(key, lease, "CREDENTIAL_EXPIRED")
        if "prepared" in latest:
            try:
                recovered = self._recovered(latest, request)
            except VitruvioError as check:
                if check.retryable or _delegation_expired(latest):
                    return retry()
                error = check
            except Exception:
                return retry()
            else:
                if recovered is not None:
                    self._finish(key, lease, status=recovered["status"], result=_without_items(recovered))
                    return True
                if latest.get("registry_scheme", "Bearer") != "Basic" and _expired(latest.get("registry_bearer", "")):
                    return self._stop(key, lease, "CREDENTIAL_EXPIRED")
        if isinstance(error, VitruvioError) and error.retryable:
            return retry()
        try:
            self._finish(key, lease, status="failed", error=json.dumps(_failure(error)))
        except OwnershipLostError:
            logger.warning("job %s: attempt %s lost its lease while failing; not recorded", key, lease.token)
            return False
        return True

    def _heartbeat(self, message_id: str, lease: Lease, done: threading.Event) -> None:
        while not done.wait(HEARTBEAT_SECONDS):
            try:
                if not lease.renew():
                    logger.warning("job lease %s lapsed; this attempt stops renewing it", lease.key)
                    return
                # Keep the delivery visibly active, but only while this attempt still owns the job: claiming it
                # back unconditionally is how a stale worker used to steal a delivery from its replacement.
                self.client.xclaim(STREAM, GROUP, self.name, min_idle_time=0, message_ids=[message_id], justid=True)
            except redis.RedisError as error:
                logger.warning("job heartbeat failed: %s", error)

    def _deliver(self, message_id: str, fields: dict[str, str]) -> bool:
        """Run one delivery. True when it was acknowledged, False when it stays pending."""
        job_id = fields["job_id"]
        lease = Lease(self.client, job_id)
        if not lease.acquire():
            # Held by a live attempt. Left pending rather than acknowledged: once that attempt finishes, the next
            # claim finds the job terminal and acknowledges it.
            logger.info("job %s is held by another attempt; its delivery stays pending", job_id)
            return False
        done = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(message_id, lease, done), daemon=True)
        beat.start()
        self.lease = lease
        try:
            try:
                terminal = self._run_job(job_id, lease)
            except OwnershipLostError:
                return False
            if not terminal:
                return False
            if not lease.guarded(
                lambda pipe: pipe.xack(STREAM, GROUP, message_id),
                lambda pipe: pipe.xdel(STREAM, message_id),
            ):
                logger.warning("job %s: finished after its lease lapsed; the delivery is left to its owner", job_id)
                return False
            return True
        finally:
            done.set()
            beat.join(timeout=2)
            lease.release()
            self.lease = None

    def _claim_abandoned(self, cursor: str) -> tuple[str, list[tuple[str, dict[str, str]]]]:
        """
        Take over one delivery whose worker stopped heartbeating, scanning onward from where the last scan ended.

        ``XAUTOCLAIM`` examines a bounded window of the pending list per call and returns where to continue; a
        scan that restarted at ``0-0`` every time could never get past entries kept active by healthy workers to an
        abandoned one behind them. The cursor comes back as ``0-0`` once the end is reached, which restarts it.
        """
        claimed = cast(
            Any,
            self.client.xautoclaim(STREAM, GROUP, self.name, min_idle_time=LEASE_TTL_MS, start_id=cursor, count=1),
        )
        return str(claimed[0]), list(claimed[1])

    def _retire(self, name: str) -> None:
        """
        Remove a consumer that will not come back, unless it holds a delivery.

        Deleting a consumer discards its pending deliveries, and a discarded delivery is a job nobody ever runs. Redis
        offers no way to check and delete in one step, because ``WATCH`` does not notice a delivery. So this is only for
        a consumer that cannot receive one meanwhile: this thread's own, or one that has been silent for long.
        """
        consumers = cast(Any, self.client.xinfo_consumers(STREAM, GROUP))
        if any(consumer["name"] == name and not consumer["pending"] for consumer in consumers):
            self.client.xgroup_delconsumer(STREAM, GROUP, name)

    def sweep(self) -> None:
        """Retire the consumers of workers that died. A live one is never idle this long: it polls every 5 seconds."""
        for consumer in cast(Any, self.client.xinfo_consumers(STREAM, GROUP)):
            if consumer["name"] != self.name and not consumer["pending"] and consumer["idle"] > DEAD_CONSUMER_MS:
                self._retire(consumer["name"])

    def run_forever(self) -> None:
        try:
            self._consume()
        finally:
            self._retire(self.name)

    def _consume(self) -> None:
        cursor, swept = "0-0", -math.inf
        while True:
            if time.monotonic() - swept >= DEAD_CONSUMER_MS / 1000:
                self.sweep()
                swept = time.monotonic()
            self.make_room()
            cursor, deliveries = self._claim_abandoned(cursor)
            if not deliveries:
                batches = cast(
                    Any, self.client.xreadgroup(GROUP, self.name, {STREAM: ">"}, count=1, block=POLL_SECONDS * 1000)
                )
                deliveries = batches[0][1] if batches else []
            for message_id, fields in deliveries:
                try:
                    self._deliver(message_id, fields)
                except FULL:
                    # The delivery stays pending. Leaving would only start this again at once.
                    logger.warning("Redis is full: job %s waits for another attempt", fields["job_id"])
                    time.sleep(FULL_WAIT_SECONDS)

    def leave(self) -> None:
        """
        Give up the running job, so that another worker can claim it, without waiting for what it is doing.

        Its state is fenced by the lease, so nothing it still does can be recorded. The name stays in the group for
        :meth:`sweep`, because the main thread may be receiving a delivery under it right now.
        """
        if self.lease is not None:
            self.lease.release()

    def run_once(self) -> int:
        """
        Handle at most one delivery, for a deployment that gives each job its own container.

        Returns:
            int: 0 when a delivery was finished, :data:`EXIT_PENDING` when it was left for a later worker, and
            :data:`EXIT_IDLE` when there was none.
        """
        self.sweep()
        self.make_room()
        while delivery := self._next_delivery():
            message_id, fields = delivery
            status = self.client.hget(f"{JOB_PREFIX}{fields['job_id']}", "status")
            try:
                finished = self._deliver(message_id, fields)
            except FULL:
                logger.warning("Redis is full: job %s waits for another attempt", fields["job_id"])
                finished = False
            self.make_room()
            if not finished:
                return EXIT_PENDING
            if status is not None and status not in TERMINAL:
                self._retire(self.name)
                return 0
            # Only the acknowledgement was missing: an earlier worker had finished this job, or its record expired.
            # The caller asked for a job, so take the next one.
        self._retire(self.name)
        return EXIT_IDLE

    def _next_delivery(self) -> tuple[str, dict[str, str]] | None:
        """One delivery, abandoned ones first, or ``None`` when the queue is empty."""
        cursor = "0-0"
        while True:
            cursor, deliveries = self._claim_abandoned(cursor)
            if deliveries:
                return deliveries[0]
            if cursor == "0-0":
                break
        batches = cast(Any, self.client.xreadgroup(GROUP, self.name, {STREAM: ">"}, count=1))
        return batches[0][1][0] if batches else None


def _stop_at_once(worker: Worker, scratch: Path, code: int) -> None:
    """
    End the process within the seconds an orchestrator allows after ``SIGTERM``.

    Not by raising: a download or a push runs in a thread that cannot be interrupted, and Python waits for it on the way
    out.
    """
    leaving = threading.Thread(target=worker.leave, daemon=True)
    leaving.start()
    leaving.join(timeout=STOP_SECONDS)
    deadline = time.monotonic() + STOP_SECONDS
    while scratch.exists() and time.monotonic() < deadline:
        # The job may still be writing, and a directory that gains a file while it is removed stays.
        shutil.rmtree(scratch, ignore_errors=True)
    logging.shutdown()
    os._exit(code)


def _connect() -> redis.Redis:
    return redis.from_url(
        os.environ.get("VITRUVIO_SERVER_REDIS_URL", "redis://localhost:6379/0"),
        decode_responses=True,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
    )


def main(*, once: bool = False) -> int:
    from vitruvio.server.job_secrets import validate_job_credential_key

    validate_job_credential_key()
    worker = Worker(_connect())
    # One directory for everything this process writes, so that it can be removed without knowing what is in it.
    scratch = Path(tempfile.mkdtemp(prefix="vitruvio-worker-"))
    before, tempfile.tempdir = tempfile.tempdir, str(scratch)

    def terminate(_signal: int, _frame: Any) -> None:
        code = 0 if not once else EXIT_PENDING if worker.lease else EXIT_IDLE
        # In a thread, because the handler may have interrupted the client in the middle of a command.
        threading.Thread(target=_stop_at_once, args=(worker, scratch, code), daemon=True).start()

    signal.signal(signal.SIGTERM, terminate)
    try:
        if once:
            return worker.run_once()
        worker.run_forever()
        return 0
    finally:
        tempfile.tempdir = before
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
