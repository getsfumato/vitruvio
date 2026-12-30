"""Stateless HTTP reads over caller-selected OCI brains."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from anyio import CancelScope
from fastapi import FastAPI

from vitruvio.kernel import ConfigError, ExitCode, VitruvioError
from vitruvio.runtime.ops.remote import RemoteArtifact
from vitruvio.server.auth import REGISTRY_HEADER_DOC, bind_repository_async, credential, validate_auth
from vitruvio.server.brain import (
    InstalledBrain,
    explain_with_model,
    install,
    make_service,
    portable_config,
    resolve_remote,
    search_with_model,
    select_query_model,
)
from vitruvio.server.models import BrainRequest, ResolveRequest, SearchRequest
from vitruvio.server.response import envelope, install_errors

T = TypeVar("T")
GIB = 1024**3
_REGISTRY = ThreadPoolExecutor(max_workers=8, thread_name_prefix="registry")


def _registry_call(fn: Callable[[], T]) -> asyncio.Future[T]:
    # Executor submission must propagate the per-request delegated bearer.
    return asyncio.get_running_loop().run_in_executor(_REGISTRY, copy_context().run, fn)


async def _read(fn: Callable[[], T]) -> T:
    # During shutdown all tasks can be cancelled together. Hold the underlying
    # executor future directly so a task cannot report completion ahead of its thread.
    work = asyncio.get_running_loop().run_in_executor(None, copy_context().run, fn)
    return await _finish_before_release(work)


async def _finish_before_release(work: asyncio.Future[T]) -> T:
    """A cancelled client must not remove a directory while a thread still uses it."""
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # AnyIO cancellation is level-triggered. Shield the drain from the
        # cancelled scope while still tolerating explicit asyncio task.cancel().
        with CancelScope(shield=True):
            while not work.done():
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
        if not work.cancelled():
            work.exception()
        raise


class InstallInterruptedError(VitruvioError):
    """The request that was installing a brain went away before the install finished; the others waited on it."""

    code = "INSTALL_INTERRUPTED"
    exit_code = ExitCode.BUSY
    retryable = True
    http_status = 503


@dataclass(slots=True)
class CacheEntry:
    key: str
    ready: asyncio.Future[InstalledBrain]
    directory: tempfile.TemporaryDirectory[str] | None = None
    users: int = 0
    size: int = 0
    """Bytes of its layout on disk, measured once it is installed. Reads do not add to it."""
    signatures: list[str] = field(default_factory=list)
    """The manifest's referrers when the entry was installed; a governed head is refreshed when they change."""

    def dispose(self) -> None:
        if self.ready.done() and not self.ready.cancelled() and self.ready.exception() is None:
            self.installed.service.session.close()
        if self.directory is not None:
            self.directory.cleanup()

    @property
    def installed(self) -> InstalledBrain:
        return self.ready.result()


class QueryCache:
    """
    A bounded, disposable cache keyed by remote manifest and exact request configuration.

    The lock covers bookkeeping only. Resolution and installation happen outside it, in worker threads, because the
    registry client blocks: a lock held across one brain's download would stall every request for the brains that
    are already cached. Two requests that miss on the same key share one installation through the entry's future.
    """

    def __init__(self, capacity: int = 4, *, max_bytes: int = 2 * GIB, max_installs: int = 2) -> None:
        if max_installs < 1:
            raise ValueError("max_installs must be positive")
        self.max_bytes = max_bytes
        self._install_slots = asyncio.Semaphore(max_installs)
        self.capacity = capacity
        self._entries: dict[str, CacheEntry] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _resolve(request: BrainRequest) -> RemoteArtifact:
        return resolve_remote(request.brain)

    @staticmethod
    def _key(request: BrainRequest, digest: str) -> str:
        identity = json.dumps(
            {"repository": request.brain.repository, "digest": digest, "config": portable_config(request.config)},
            sort_keys=True,
            separators=(",", ":"),
        )
        # In-flight failures have different retry semantics for callers following a mutable tag.
        if request.brain.expected_manifest_digest is not None:
            identity += "\0pinned"
        return hashlib.sha256(identity.encode()).hexdigest()

    async def acquire(self, request: BrainRequest) -> CacheEntry:
        await bind_repository_async(request.brain.repository, credential.get())
        # On every call: it detects a moved tag, and it is what authorizes this caller to read cached bytes.
        remote = await _registry_call(lambda: self._resolve(request))
        key = self._key(request, remote.digest)
        retry_shared_failure = credential.get() is not None
        while True:
            async with self._lock:
                entry = self._entries.get(key)
                installing = entry is None
                if entry is None:
                    entry = CacheEntry(
                        key,
                        asyncio.get_running_loop().create_future(),
                    )
                    self._entries[key] = entry
                else:
                    # Most recently used last, which is the order eviction walks.
                    self._entries[key] = self._entries.pop(key)
                entry.users += 1
            if installing:
                await self._install(entry, request, remote)
                return entry
            try:
                # Shielded: a waiter that is cancelled must not cancel the future the installer still has to fill.
                installed = await asyncio.shield(entry.ready)
            except BaseException as error:
                await self.release(entry)
                # The installer may have used a different, now expired credential.
                # Retry only once, using this request's independently resolved manifest.
                if (
                    retry_shared_failure
                    and isinstance(error, VitruvioError)
                    and error.code in {"CREDENTIAL_MISSING", "REGISTRY_FAILED"}
                ):
                    retry_shared_failure = False
                    continue
                raise
            try:
                if not installed.governed or await _registry_call(remote.signatures) == entry.signatures:
                    return entry
                # A new signature retires the old entry even when the manifest is unchanged.
                async with self._lock:
                    if self._entries.get(key) is entry:
                        del self._entries[key]
            except BaseException:
                # use() only takes ownership after acquire returns successfully.
                await self.release(entry)
                raise
            await self.release(entry)

    async def _install(self, entry: CacheEntry, request: BrainRequest, remote: RemoteArtifact) -> None:
        def populate() -> tuple[list[str], InstalledBrain]:
            # List before pull so a new signature always forces a subsequent refresh.
            signatures = remote.signatures()
            entry.directory = tempfile.TemporaryDirectory(prefix="vitruvio-query-")
            root = Path(entry.directory.name)
            service = make_service(root, request.brain, request.config)
            try:
                installed = install(service, request.brain, remote.digest)
                select_query_model(installed, root, request.brain, request.config)
                entry.size = sum(path.lstat().st_size for path in root.rglob("*") if path.is_file())
                return signatures, installed
            except BaseException:
                service.session.close()
                raise

        cancelled = None
        try:
            async with self._install_slots:
                work = _registry_call(populate)
                try:
                    signatures, installed = await _finish_before_release(work)
                except asyncio.CancelledError as error:
                    if work.cancelled() or work.exception() is not None:
                        raise
                    # The pull succeeded. Publish it to surviving callers before
                    # propagating cancellation to the original caller alone.
                    signatures, installed = work.result()
                    cancelled = error
        except BaseException as error:
            async with self._lock:
                if self._entries.get(entry.key) is entry:
                    del self._entries[entry.key]
            failure = (
                InstallInterruptedError("the brain installation was interrupted")
                if isinstance(error, asyncio.CancelledError)
                else error
            )
            entry.ready.set_exception(failure)
            await self.release(entry)
            raise
        entry.signatures = signatures
        entry.ready.set_result(installed)
        if cancelled is not None:
            with CancelScope(shield=True):
                async with self._lock:
                    if entry.users == 1 and self._entries.get(entry.key) is entry:
                        del self._entries[entry.key]
                await self.release(entry)
            raise cancelled
        async with self._lock:
            self._evict()

    async def release(self, entry: CacheEntry) -> None:
        async with self._lock:
            entry.users -= 1
            if entry.users == 0 and self._entries.get(entry.key) is not entry:
                # Retired or failed: nothing can find it again, so the last user disposes of it.
                entry.dispose()
            self._evict()

    def _evict(self) -> None:
        """Drop the least recently used brains until both limits hold, but never the newest one
        installed for its size: a brain larger than the byte limit would otherwise be pulled again for every request."""
        resident = sum(entry.directory is not None for entry in self._entries.values())
        held = sum(entry.size for entry in self._entries.values())
        newest = next((key for key, entry in reversed(self._entries.items()) if entry.ready.done()), None)
        for key, entry in list(self._entries.items()):
            if resident <= self.capacity and (held <= self.max_bytes or key == newest):
                break
            if entry.users == 0 and entry.ready.done():
                self._entries.pop(key)
                resident -= 1
                held -= entry.size
                entry.dispose()

    @asynccontextmanager
    async def use(self, request: BrainRequest) -> AsyncIterator[InstalledBrain]:
        entry = await self.acquire(request)
        try:
            yield entry.installed
        finally:
            await self.release(entry)

    def close(self) -> None:
        for entry in self._entries.values():
            if not entry.users:
                entry.dispose()
        self._entries.clear()


def _limit(variable: str, default: int) -> int:
    raw = os.environ.get(variable, "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
        raise ConfigError(f"{variable} must be a positive whole number, not {raw!r}")
    return int(raw)


cache = QueryCache(
    _limit("VITRUVIO_SERVER_QUERY_CACHE_ENTRIES", 4),
    max_bytes=_limit("VITRUVIO_SERVER_QUERY_CACHE_BYTES", 2 * GIB),
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    validate_auth()
    try:
        yield
    finally:
        cache.close()


app = FastAPI(title="Vitruvio Query API", version="1.1", lifespan=lifespan)
install_errors(app)


@app.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
def ready() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/search", openapi_extra=REGISTRY_HEADER_DOC)
async def search(request: SearchRequest) -> dict[str, Any]:
    async with cache.use(request) as installed:
        args = request.search_args()
        args.update({f"include_{name}": True for name in request.include})
        data, warnings = await _read(lambda: search_with_model(installed, args))
        return envelope("query.search", {**installed.metadata(), **data}, warnings)


@app.post("/v1/explain", openapi_extra=REGISTRY_HEADER_DOC)
async def explain(request: SearchRequest) -> dict[str, Any]:
    async with cache.use(request) as installed:
        args = request.search_args()
        args.pop("diagnostics")
        data, warnings = await _read(lambda: explain_with_model(installed, args))
        return envelope("query.explain", {**installed.metadata(), **data}, warnings)


@app.post("/v1/brain/state", openapi_extra=REGISTRY_HEADER_DOC)
async def state(request: BrainRequest) -> dict[str, Any]:
    async with cache.use(request) as installed:
        data = await _read(installed.service.state)
        return envelope("brain.state", {**installed.metadata(), "state": data}, installed.warnings)


@app.post("/v1/blocks/resolve", openapi_extra=REGISTRY_HEADER_DOC)
async def resolve_block(request: ResolveRequest) -> dict[str, Any]:
    async with cache.use(request) as installed:
        data = await _read(lambda: installed.service.resolve(request.block_id))
        return envelope("inspect.resolve", {**installed.metadata(), "block": data}, installed.warnings)
