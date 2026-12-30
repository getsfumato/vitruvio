"""A delegated job reads its source with one token and publishes with another, against a registry that enforces both."""

from __future__ import annotations

import hashlib
import json
import random
import re
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import fakeredis
import fakeredis.aioredis
import httpx
import pytest

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import SourceError, resolve
from vitruvio.runtime import BrainService
from vitruvio.server import ingest, processing, worker

GATEWAY = {"Authorization": "Bearer gateway"}


class Registry(ThreadingHTTPServer):
    """An OCI registry with per-repository, per-action bearer grants, and an anonymous token anybody can have."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server_address[1]}"
        self.grants: dict[str, set[tuple[str, str]]] = {}
        self.blobs: dict[tuple[str, str], bytes] = {}
        self.manifests: dict[tuple[str, str], bytes] = {}
        self.uploads: dict[str, bytes] = {}
        self.failing: list[str] = []
        """The methods to refuse once with a 503, when an upload uses them."""
        self.writes: list[tuple[str, str]] = []
        """Every accepted write, as (repository, token)."""


class Handler(BaseHTTPRequestHandler):
    server: Registry
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: Any) -> None:
        pass

    def _reply(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self) -> None:  # noqa: PLR0911 -- one return per answer a registry gives
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = urlsplit(self.path)
        if url.path == "/token":
            return self._reply(200, b'{"token": "anonymous"}')
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        match = re.fullmatch(r"/v2/(.+)/(manifests|blobs|referrers)/(.*)", url.path)
        repository = match[1] if match else ""
        action = "pull" if self.command in {"GET", "HEAD"} else "push"
        if (repository, action) not in self.server.grants.get(token, set()):
            realm = f'Bearer realm="http://{self.server.host}/token",service="r",scope="repository:{repository}:pull"'
            return self._reply(401, Www_Authenticate=realm)
        assert match
        if self.command in self.server.failing:
            self.server.failing.remove(self.command)
            return self._reply(503)
        if action == "push":
            self.server.writes.append((repository, token))
        kind, name = match[2], match[3]
        if kind == "referrers":
            index = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": []}
            return self._reply(200, json.dumps(index).encode())
        if kind == "manifests":
            if action == "push":
                digest = "sha256:" + hashlib.sha256(body).hexdigest()
                self.server.manifests[repository, name] = self.server.manifests[repository, digest] = body
                return self._reply(201, Docker_Content_Digest=digest)
            found = self.server.manifests.get((repository, name))
            return self._reply(200, found) if found else self._reply(404)
        if name.startswith("uploads/"):
            session = name.removeprefix("uploads/") or str(len(self.server.uploads))
            self.server.uploads[session] = self.server.uploads.get(session, b"") + body
            if self.command == "PUT":
                digest = parse_qs(url.query)["digest"][0]
                self.server.blobs[repository, digest] = self.server.uploads.pop(session)
                return self._reply(201, Docker_Content_Digest=digest)
            size = len(self.server.uploads[session])
            return self._reply(202, Location=f"/v2/{repository}/blobs/uploads/{session}", Range=f"0-{max(0, size - 1)}")
        blob = self.server.blobs.get((repository, name))
        return self._reply(200, blob) if blob is not None else self._reply(404)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = _handle  # noqa: N815


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Registry]:
    """The registry, holding a source brain, in front of a server configured the way a hosted one is."""
    server = Registry()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.grants = {
        "owner": {("alice/book", "pull"), ("alice/book", "push")},
        "reader": {("alice/book", "pull")},
        "drafter": {("drafts/alice", "pull"), ("drafts/alice", "push")},
    }
    for name in ("VITRUVIO_SERVER_INSECURE_LOCAL", "VITRUVIO_SERVER_LOCAL_REGISTRY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VITRUVIO_SERVER_AUTH_TOKEN", "gateway")
    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", "v3q8RzUDyX7XuOeHQFO7rP0s0nELB2yGTvoy0A3bgAo=")
    monkeypatch.setenv("VITRUVIO_SERVER_INSECURE", "1")
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", server.host)

    from vitruvio.kernel import Secret
    from vitruvio.runtime.registry import delegated_bearer

    source = BrainService(resolve(brain=tmp_path / "source", actor_id="source@example.org", require_layout=False))
    source.init(write_config=False)
    source.register(Evidence.from_bytes(b"# Original\nFirst.\n", origin="test:original", media_type="text/markdown"))
    scope = delegated_bearer.set((f"{server.host}/alice/book", Secret("owner", "test")))
    try:
        source.push(f"{server.host}/alice/book", tag="v1", insecure=True)
    finally:
        delegated_bearer.reset(scope)
    server.writes.clear()

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)
    yield server
    server.shutdown()
    server.server_close()


def _body(registry: Registry, output: str | None) -> dict[str, Any]:
    item = {"kind": "document", "uri": "https://example.org/a", "origin": "test:new", "media_type": "text/markdown"}
    return {
        "brain": {"repository": f"{registry.host}/alice/book", "tag": "v1"},
        "config": {"actor": {"id": "writer@example.org"}},
        "assisted_by": [],
        "items": [item],
        **({"output": {"repository": f"{registry.host}/{output}"}} if output else {}),
    }


async def _submit(
    registry: Registry, monkeypatch: pytest.MonkeyPatch, *, output: str | None, token: str | None
) -> tuple[httpx.Response, Any]:
    server = fakeredis.FakeServer()
    client = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr(ingest.app.state, "redis", client, raising=False)
    headers = {**GATEWAY, "X-Registry-Authorization": "Bearer reader"}
    if token:
        headers["X-Registry-Output-Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ingest.app), base_url="http://test") as api:
        response = await api.post("/v1/ingestions", json=_body(registry, output), headers=headers)
    await client.aclose()
    return response, fakeredis.FakeRedis(server=server, decode_responses=True)


def _work(client: Any) -> dict[str, str]:
    """Deliver the only job once, on a fresh thread so no context leaks in, and return its state."""
    consumer = worker.Worker(client)
    batches = client.xreadgroup(worker.GROUP, consumer.name, {ingest.STREAM: ">"})
    if batches:
        message = batches[0][1][0]
    else:
        pending = client.xpending_range(ingest.STREAM, worker.GROUP, "-", "+", 1)[0]["message_id"]
        message = client.xrange(ingest.STREAM, pending, pending)[0]
    thread = threading.Thread(target=consumer._deliver, args=message)
    thread.start()
    thread.join()
    state: dict[str, str] = client.hgetall(f"{ingest.JOB_PREFIX}{message[1]['job_id']}")
    return state


async def test_the_output_token_publishes_and_the_source_is_never_written(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = dict(registry.manifests)
    response, client = await _submit(registry, monkeypatch, output="drafts/alice", token="drafter")
    assert response.status_code == 202, response.text
    state = _work(client)
    assert state["status"] == "completed", state
    output = json.loads(state["result"])["output"]
    assert output["repository"] == f"{registry.host}/drafts/alice"
    assert output["tag"] == f"ingest-{state['id']}"
    assert ("drafts/alice", output["tag"]) in registry.manifests
    assert set(registry.writes) == {("drafts/alice", "drafter")}
    assert {key: registry.manifests[key] for key in before} == before
    assert not {"registry_bearer", "output_bearer"} & set(state)
    assert not any(secret in json.dumps(state) for secret in ("reader", "drafter"))


@pytest.mark.parametrize(
    ("output", "token"),
    [(None, None), ("drafts/alice", None), (None, "drafter"), ("alice/book", "drafter"), ("ALICE/book", "drafter")],
)
async def test_a_delegated_job_that_could_not_publish_is_refused_when_submitted(
    output: str | None, token: str | None, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    response, client = await _submit(registry, monkeypatch, output=output, token=token)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "DESTINATION_REFUSED"
    assert client.keys("*") == []


async def test_recovery_uses_the_output_token_even_after_the_source_one_expired(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The push landed and its answer was lost, with the registry then out of reach: a later worker settles it."""
    response, client = await _submit(registry, monkeypatch, output="drafts/alice", token="drafter")
    assert response.status_code == 202
    push, find = BrainService.push, worker.resolve_remote

    def lost(self: BrainService, *args: Any, **kwargs: Any) -> Any:
        push(self, *args, **kwargs)
        raise SourceError("the answer was lost")

    def unreachable(*_args: Any) -> Any:
        raise SourceError("the registry is unreachable")

    monkeypatch.setattr(BrainService, "push", lost)
    monkeypatch.setattr(worker, "resolve_remote", unreachable)
    state = _work(client)
    from vitruvio.server.job_secrets import reveal

    assert state["status"] == "running"
    assert state["output_bearer"] != "drafter"
    assert reveal(state["output_bearer"]) == "drafter"

    monkeypatch.setattr(BrainService, "push", push)
    monkeypatch.setattr(worker, "resolve_remote", find)
    client.hset(f"{ingest.JOB_PREFIX}{state['id']}", "registry_bearer", "a.eyJleHAiOjB9.b")
    assert _work(client)["status"] == "completed"


@pytest.mark.parametrize("expires", ["before the second attempt", "during the second attempt"])
async def test_a_push_that_never_landed_needs_the_source_token_again(
    expires: str, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The output is prepared and not published, so the job has to read its source once more."""
    _, client = await _submit(registry, monkeypatch, output="drafts/alice", token="drafter")
    spent: list[str] = []
    monkeypatch.setattr(worker, "_expired", lambda raw: raw in spent)

    def refused(*_args: Any, **_options: Any) -> Any:
        if len(attempts) == 2:
            spent.append("reader")
        raise SourceError("the registry is unreachable")

    attempts = [1]
    monkeypatch.setattr(BrainService, "push", refused)
    assert _work(client)["status"] == "running"
    attempts.append(2)
    if expires.startswith("before"):
        spent.append("reader")
        monkeypatch.setattr(worker, "process_job", lambda *_: pytest.fail("the source cannot be read"))
    state = _work(client)
    assert (state["status"], json.loads(state["error"])["code"]) == ("failed", "CREDENTIAL_EXPIRED")


async def test_a_worker_does_not_publish_to_a_registry_it_was_not_told_to_trust(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = f"localhost:{registry.server_address[1]}"
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", f"{registry.host},{other}")
    body = _body(registry, "drafts/alice") | {"output": {"repository": f"{other}/drafts/alice"}}
    monkeypatch.setitem(globals(), "_body", lambda *_: body)
    response, client = await _submit(registry, monkeypatch, output="drafts/alice", token="drafter")
    assert response.status_code == 202
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", registry.host)
    assert json.loads(_work(client)["error"])["code"] == "DESTINATION_REFUSED"
    assert registry.writes == []


@pytest.mark.parametrize(
    "output", ["alice/./book", "drafts/x/../../alice/book", "drafts/%2e%2e/alice/book", "drafts//alice", "drafts/a:v1"]
)
async def test_a_malformed_output_repository_is_refused_by_name(
    output: str, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    response, client = await _submit(registry, monkeypatch, output=output, token="drafter")
    assert response.status_code == 400
    assert response.json()["error"]["message"].startswith("output.repository: ")
    assert client.keys("*") == []


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_an_upload_the_registry_refuses_for_a_moment_can_be_repeated(
    registry: Registry, tmp_path: Path, method: str
) -> None:
    from vitruvio.kernel import Secret, VitruvioError
    from vitruvio.runtime.registry import delegated_bearer

    brain = BrainService(resolve(brain=tmp_path / "other", actor_id="other@example.org", require_layout=False))
    brain.init(write_config=False)
    brain.register(
        Evidence.from_bytes(
            b"# Other\n" + random.Random(1).randbytes(3 << 20).hex().encode(),
            origin="test:other",
            media_type="text/markdown",
        )
    )
    target = f"{registry.host}/drafts/alice"
    scope = delegated_bearer.set((target, Secret("drafter", "test")))
    registry.failing = [method]
    try:
        with pytest.raises(VitruvioError) as caught:
            brain.push(target, tag="v1", insecure=True)
        assert caught.value.retryable
        assert registry.failing == []
        brain.push(target, tag="v1", insecure=True)
    finally:
        delegated_bearer.reset(scope)


def test_an_expired_output_token_stops_the_job_before_its_work() -> None:
    expired = "a.eyJleHAiOjB9.b"
    assert worker._delegation_expired({"registry_bearer": "opaque", "output_bearer": expired})
    assert worker._delegation_expired({"registry_bearer": expired, "output_bearer": "opaque"})
    assert not worker._delegation_expired({"registry_bearer": expired, "output_bearer": "opaque", "prepared": "{}"})
    assert worker._delegation_expired({"registry_bearer": "opaque", "output_bearer": expired, "prepared": "{}"})
    assert worker._delegation_expired({"registry_bearer": expired, "prepared": "{}"})
