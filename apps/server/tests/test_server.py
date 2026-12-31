"""The HTTP adapters round-trip through the real OCI layout registry."""

from __future__ import annotations

import asyncio
import gzip
import json
import socket
import threading
import time
import tracemalloc
import zlib
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import fakeredis
import fakeredis.aioredis
import httpx
import pytest

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import ConfigError, Secret, SourceError, UsageError, VitruvioError, resolve
from vitruvio.runtime import BrainService
from vitruvio.runtime.ops.remote import RemoteArtifact
from vitruvio.server import brain, ingest, processing, query, worker
from vitruvio.server.auth import credential, output_credential
from vitruvio.server.models import BrainConfig, BrainRef, BrainRequest, IngestionRequest, SearchRequest

ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")


@pytest.fixture(autouse=True)
def local_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_INSECURE_LOCAL", "1")
    monkeypatch.delenv("VITRUVIO_SERVER_AUTH_TOKEN", raising=False)


@pytest.fixture
def published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, str, BrainService]]:
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(registry))
    source = BrainService(resolve(brain=tmp_path / "source", actor_id="source@example.org", require_layout=False))
    source.init(write_config=False)
    source.register(
        Evidence.from_bytes(b"# Original\nFirst section.\n", origin="test:original", media_type="text/markdown")
    )
    reference = "example/brain"
    source.push(reference, tag="v1", local=registry)
    yield registry, reference, source
    query.cache.close()


class Party:
    """A deterministic test key implementing the signing seam."""

    def __init__(self, seed: int = 0x42) -> None:
        from boltzmann.authenticity import SshPublicKey

        self._private = ed25519.Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
        line = self._private.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
        self.public_key = SshPublicKey.parse(line.decode("ascii"))

    def sign_blob(self, data: bytes) -> bytes:
        from boltzmann.authenticity import rfc4253_signature

        return rfc4253_signature("ssh-ed25519", self._private.sign(data))


class Agent:
    """Stands in for the SSH agent: signs through the seam `--sign-with` reaches, and lists what it holds."""

    def __init__(self, *parties: Party) -> None:
        self.parties = {party.public_key.fingerprint: party for party in parties}

    def __call__(self, key: str) -> Party:
        return self.parties[key]

    def identities(self) -> list[Any]:
        return [party.public_key for party in self.parties.values()]


@pytest.fixture
def governed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, str, BrainService, Party]]:
    """A governed brain whose signed head is published; the source stays open for signing and republishing."""
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(registry))
    party = Party()
    agent = Agent(party)
    monkeypatch.setattr("boltzmann.authenticity.AgentSigner", agent)
    monkeypatch.setattr("vitruvio.runtime.ops.authenticity.AgentSigner", agent)
    source = BrainService(resolve(brain=tmp_path / "source", actor_id="source@example.org", require_layout=False))
    source.init(governed=True, sign_with=[party.public_key.fingerprint], write_config=False)
    source.register(
        Evidence.from_bytes(b"# Original\nFirst section.\n", origin="test:original", media_type="text/markdown")
    )
    yield registry, "example/governed", source, party
    query.cache.close()


def _consumer(tmp_path: Path, name: str) -> BrainService:
    consumer = BrainService(resolve(brain=tmp_path / name, actor_id="reader@example.org", require_layout=False))
    consumer.init(write_config=False)
    return consumer


def _document_request(reference: str, *, actor: str = "writer@example.org", **extra: Any) -> IngestionRequest:
    return IngestionRequest.model_validate(
        {
            "brain": {"repository": reference, "tag": "v1"},
            "config": {"actor": {"id": actor}},
            "assisted_by": [],
            "items": [
                {
                    "kind": "document",
                    "uri": "https://example.org/document.md",
                    "origin": "test:new",
                    "media_type": "text/markdown",
                }
            ],
            **extra,
        }
    )


def _queue(client: Any, request: IngestionRequest, job_id: str) -> tuple[str, str, dict[str, str]]:
    """Queue one job the way the ingest API does, and read its delivery the way a worker does."""
    key = f"{ingest.JOB_PREFIX}{job_id}"
    now = datetime.now(UTC).isoformat()
    client.hset(
        key,
        mapping={
            "id": job_id,
            "status": "queued",
            "created_at": now,
            "updated_at": now,
            "request": request.model_dump_json(),
        },
    )
    client.xadd(ingest.STREAM, {"job_id": job_id})
    consumer = worker.Worker(client)
    batches: Any = client.xreadgroup(worker.GROUP, consumer.name, {ingest.STREAM: ">"})
    message_id, fields = batches[0][1][0]
    return key, message_id, fields


@pytest.mark.asyncio
async def test_query_loads_caller_selected_oci(published: tuple[Path, str, BrainService]) -> None:
    _, reference, _ = published
    request = SearchRequest.model_validate(
        {"brain": {"repository": reference, "tag": "v1"}, "text": "Original", "limit": 5}
    )
    result = await query.search(request)
    assert result["ok"] is True
    assert result["data"]["manifest_digest"].startswith("sha256:")
    assert result["data"]["evidence"]["matches"]
    assert result["data"]["embedding"]["semantic"] is False
    assert any("Semantic ranking" in message for message in result["warnings"])
    assert (await query.search(request))["data"]["manifest_digest"] == result["data"]["manifest_digest"]

    transport = httpx.ASGITransport(app=query.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/v1/search", json=request.model_dump())
    assert response.status_code == 200
    assert response.json()["data"]["evidence"]["matches"]


@pytest.mark.asyncio
async def test_query_refreshes_a_moved_tag(published: tuple[Path, str, BrainService], tmp_path: Path) -> None:
    registry, reference, _ = published
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Second"})
    first = await query.search(request)

    updater = BrainService(resolve(brain=tmp_path / "updater", actor_id="updater@example.org", require_layout=False))
    updater.init(write_config=False)
    await updater.pull_async(reference, tag="v1", local=registry)
    updater.register(
        Evidence.from_bytes(b"# Second\nAnother section.\n", origin="test:second", media_type="text/markdown")
    )
    await updater.push_async(reference, tag="v1", local=registry)

    second = await query.search(request)
    assert second["data"]["manifest_digest"] != first["data"]["manifest_digest"]
    assert second["data"]["evidence"]["matches"]


@pytest.mark.asyncio
async def test_a_registry_outside_the_allowlist_is_refused_before_any_credential_is_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VITRUVIO_SERVER_LOCAL_REGISTRY", raising=False)
    request = SearchRequest.model_validate({"brain": {"repository": "ghcr.io/team/brain", "tag": "v1"}, "text": "x"})
    with pytest.raises(brain.DestinationRefusedError):
        brain.make_service(tmp_path / "unlisted", request.brain, request.config)

    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "GHCR.io, registry.example:5000")
    brain.make_service(tmp_path / "listed", request.brain, request.config)
    # Docker Hub's shorthand is judged by the host it actually goes to.
    with pytest.raises(brain.DestinationRefusedError):
        brain.make_service(tmp_path / "hub", BrainRef(repository="team/brain", tag="v1"), request.config)
    with pytest.raises(UsageError):
        brain.make_service(tmp_path / "tagged", BrainRef(repository="ghcr.io/team/brain:v1", tag="v1"), request.config)

    transport = httpx.ASGITransport(app=query.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        refused = await client.post("/v1/search", json={"brain": {"repository": "evil.example/x/y", "tag": "v1"}})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "DESTINATION_REFUSED"


def test_an_embedding_endpoint_outside_the_allowlist_is_refused(
    published: tuple[Path, str, BrainService], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reference, _ = published
    ref = BrainRef(repository=reference, tag="v1")

    def config(base_url: str | None) -> BrainConfig:
        spec: dict[str, Any] = {"provider": "openai", "model": "text-embedding-3-small"}
        if base_url is not None:
            spec["base_url"] = base_url
        return BrainConfig.model_validate({"embedding": {"text": spec}})

    with pytest.raises(brain.DestinationRefusedError):
        brain.make_service(tmp_path / "redirected", ref, config("https://attacker.example/v1"))
    # No endpoint named means the provider's own, which is where the server's key for it belongs.
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS", "openai:text-embedding-3-small")
    brain.make_service(tmp_path / "default", ref, config(None))

    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_EMBEDDING_URLS", "https://Gateway.example/v1/")
    brain.make_service(tmp_path / "listed", ref, config("https://gateway.example/v1"))
    with pytest.raises(brain.DestinationRefusedError):
        brain.make_service(tmp_path / "sibling", ref, config("https://gateway.example/v2"))
    with pytest.raises(UsageError):
        brain.make_service(tmp_path / "userinfo", ref, config("https://user:secret@gateway.example/v1"))


@pytest.mark.asyncio
async def test_nullable_configuration_is_accepted_and_malformed_configuration_is_the_callers_error(
    published: tuple[Path, str, BrainService], tmp_path: Path
) -> None:
    _, reference, _ = published
    ref = BrainRef(repository=reference, tag="v1")
    service = brain.make_service(
        tmp_path / "nullable", ref, BrainConfig.model_validate({"actor": {"id": "writer@example.org", "name": None}})
    )
    assert service.config.project.actor.id == "writer@example.org"
    assert service.config.project.actor.name is None

    with pytest.raises(ConfigError):
        brain.make_service(
            tmp_path / "unknown", ref, BrainConfig.model_validate({"actor": {"id": "w@x.org", "bogus": 1}})
        )
    with pytest.raises(ConfigError):
        brain.make_service(
            tmp_path / "null-item", ref, BrainConfig.model_validate({"policy": {"redactable_media_types": [None]}})
        )

    transport = httpx.ASGITransport(app=query.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/search",
            json={"brain": {"repository": reference, "tag": "v1"}, "config": {"actor": {"id": "w@x.org", "bogus": 1}}},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "CONFIG_INVALID"


@pytest.mark.parametrize("pinned", [True, False])
def test_install_refuses_an_artifact_other_than_the_resolved_manifest(
    pinned: bool, published: tuple[Path, str, BrainService], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tag moves A -> B -> A around the pull: B is what arrived, and A is what a second resolve would bless."""
    registry, reference, source = published
    ref = BrainRef(repository=reference, tag="v1")
    config = BrainConfig()
    resolved = brain.resolve_remote(ref)

    updater = BrainService(resolve(brain=tmp_path / "updater", actor_id="updater@example.org", require_layout=False))
    updater.init(write_config=False)
    updater.pull(reference, tag="v1", local=registry)
    updater.register(Evidence.from_bytes(b"# B\nMoved.\n", origin="test:b", media_type="text/markdown"))
    updater.push(reference, tag="v1", local=registry)

    real = BrainService.pull

    def pull_then_restore(self: BrainService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        pulled = real(self, *args, **kwargs)
        source.push(reference, tag="v1", local=registry, force=True)
        return pulled

    monkeypatch.setattr(BrainService, "pull", pull_then_restore)
    if pinned:
        ref.expected_manifest_digest = resolved.digest
    with pytest.raises(brain.TagMovedError) as caught:
        brain.install(brain.make_service(tmp_path / "install", ref, config), ref, resolved.digest)
    assert caught.value.code == ("MANIFEST_CHANGED" if pinned else "OCI_TAG_MOVED")
    assert caught.value.retryable is not pinned


@pytest.mark.asyncio
async def test_registry_io_does_not_stall_the_event_loop(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    from boltzmann.distribution.local import LocalLayoutRegistry

    _, reference, _ = published
    real = LocalLayoutRegistry.resolve

    async def blocking(self: Any, reference: str, tag: str) -> Any:
        time.sleep(0.25)  # The SDK's transport blocks behind its async signature; this makes that visible.
        return await real(self, reference, tag)

    monkeypatch.setattr(LocalLayoutRegistry, "resolve", blocking)
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})
    ticks: list[float] = []

    async def ticker() -> None:
        while len(ticks) < 20:
            await asyncio.sleep(0.01)
            ticks.append(time.perf_counter())

    _, result = await asyncio.gather(ticker(), query.search(request))
    assert result["data"]["evidence"]["matches"]
    assert max(b - a for a, b in pairwise(ticks)) < 0.15


@pytest.mark.asyncio
async def test_a_slow_install_does_not_hold_up_a_brain_already_cached(
    published: tuple[Path, str, BrainService], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, reference, _ = published
    other = BrainService(resolve(brain=tmp_path / "other", actor_id="other@example.org", require_layout=False))
    other.init(write_config=False)
    other.register(Evidence.from_bytes(b"# Other\nElsewhere.\n", origin="test:other", media_type="text/markdown"))
    other.push("example/other", tag="v1", local=registry)

    cached = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})
    await query.search(cached)

    gate = threading.Event()
    real = query.install

    def slow(service: BrainService, ref: BrainRef, digest: str) -> brain.InstalledBrain:
        if ref.repository == "example/other":
            assert gate.wait(10)
        return real(service, ref, digest)

    monkeypatch.setattr(query, "install", slow)
    slow_request = SearchRequest.model_validate(
        {"brain": {"repository": "example/other", "tag": "v1"}, "text": "Other"}
    )
    slow_task = asyncio.create_task(query.search(slow_request))
    await asyncio.sleep(0.1)
    hit = await asyncio.wait_for(query.search(cached), timeout=5)
    assert hit["data"]["evidence"]["matches"]
    assert not slow_task.done()
    gate.set()
    assert (await slow_task)["data"]["evidence"]["matches"]


@pytest.mark.asyncio
async def test_a_cached_governed_head_sees_signatures_published_after_it(
    governed: tuple[Path, str, BrainService, Party],
) -> None:
    registry, reference, source, party = governed
    source.push(reference, tag="v1", local=registry)  # The head is unsigned: the register happened after genesis.
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})
    first = await query.search(request)
    assert first["data"]["authenticity"]["state"] == "unsigned"
    assert any("unsigned" in warning for warning in first["warnings"])

    source.auth_sign(party.public_key.fingerprint)
    source.push(reference, tag="v1", local=registry)  # Same manifest; the signature travels as a referrer.

    second = await query.search(request)
    assert second["data"]["manifest_digest"] == first["data"]["manifest_digest"]
    assert second["data"]["authenticity"]["state"] == "authorized"
    assert second["data"]["attribution"]["fully_vouched"] is True
    assert (await query.search(request))["data"]["authenticity"]["state"] == "authorized"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        ("mixed.pdf", "application/pdf", "Quarterly report", [2]),
        (
            "plan.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "They went up in spring",
            [1],
        ),
    ],
)
async def test_a_document_job_publishes_its_text_and_names_what_it_could_not_read(
    published: tuple[Path, str, BrainService],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: tuple[str, str, str, list[int]],
) -> None:
    name, media_type, query, unread = case
    registry, reference, _ = published
    content = (Path(__file__).parents[3] / "tests" / "fixtures" / "documents" / name).read_bytes()

    async def document(_uri: str, _limit: int) -> bytes:
        return content

    monkeypatch.setattr(processing, "read_document", document)
    item = {"kind": "document", "uri": "https://example.org/a", "origin": "test:file", "media_type": media_type}
    result = await processing.process_job(
        _document_request(reference, items=[item]), "documentjob", lambda *_: None, lambda *_: None
    )
    assert result["status"] == "completed", result["items"]
    assert [entry["number"] for entry in result["items"][0]["data"]["document"]["unread"]] == unread

    consumer = _consumer(tmp_path, "document-consumer")
    consumer.pull(reference, tag="ingest-documentjob", local=registry)
    assert consumer.search(query)["matches"]


@pytest.mark.asyncio
async def test_ingest_job_publishes_a_new_tag(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry, reference, _ = published

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)
    request = _document_request(reference)
    prepared: list[tuple[dict[str, Any], str]] = []
    progress: list[dict[str, Any]] = []
    result = await processing.process_job(
        request,
        "testjob",
        lambda value, digest: prepared.append((json.loads(json.dumps(value)), digest)),
        lambda _index, item: progress.append(item),
    )
    assert result["status"] == "completed"
    assert result["output"]["tag"] == "ingest-testjob"
    assert prepared[0][1] == result["output"]["digest"]
    assert progress[0]["ok"] is True

    recovery = worker.Worker(fakeredis.FakeRedis(decode_responses=True))
    recovered = await recovery._recover(
        {"prepared": json.dumps(prepared[0][0]), "prepared_digest": prepared[0][1]}, request
    )
    assert recovered is not None
    assert recovered["status"] == "completed"

    consumer = _consumer(tmp_path, "consumer")
    consumer.pull(reference, tag="ingest-testjob", local=registry)
    assert consumer.verify()["verified"] is True
    assert consumer.search("New knowledge")["matches"]


@pytest.mark.asyncio
async def test_ingest_continues_after_a_rejected_item(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reference, _ = published

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# Good\nAccepted despite an earlier failure.\n"

    monkeypatch.setattr(processing, "read_document", document)
    request = IngestionRequest.model_validate(
        {
            "brain": {"repository": reference, "tag": "v1"},
            "config": {"actor": {"id": "writer@example.org"}},
            "assisted_by": [],
            "items": [
                {"kind": "candidates", "task": {}, "candidates": {}},
                {
                    "kind": "document",
                    "uri": "https://example.org/good.md",
                    "origin": "test:good",
                    "media_type": "text/markdown",
                },
            ],
        }
    )
    result = await processing.process_job(request, "partialjob", lambda _result, _digest: None, lambda _i, _r: None)
    assert result["status"] == "partial"
    assert result["failed"] == 1
    assert result["succeeded"] == 1
    assert result["output"]["tag"] == "ingest-partialjob"


@pytest.mark.asyncio
async def test_recovery_completes_a_governed_publication_interrupted_before_its_signatures(
    governed: tuple[Path, str, BrainService, Party], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``push`` uploads the manifest, then the signature referrers. A worker that dies in between leaves a head a
    consumer sees as unsigned, and recovery used to report it as fully vouched because the manifest matched."""
    from boltzmann.distribution.local import LocalLayoutRegistry

    registry, reference, source, party = governed
    source.auth_sign(party.public_key.fingerprint)
    source.push(reference, tag="v1", local=registry)

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)
    # The governing key vouches for its own subject, so the writer is the subject the trust root names.
    request = _document_request(reference, actor="source@example.org", sign_with=[party.public_key.fingerprint])

    dying = True
    real = LocalLayoutRegistry.push_referrer

    async def interrupted(self: Any, *args: Any, **kwargs: Any) -> Any:
        if dying:
            raise OSError("the worker died after the manifest was written")
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(LocalLayoutRegistry, "push_referrer", interrupted)
    prepared: list[tuple[dict[str, Any], str]] = []
    with pytest.raises(VitruvioError):
        await processing.process_job(
            request,
            "sigjob",
            lambda value, digest: prepared.append((json.loads(json.dumps(value)), digest)),
            lambda _i, _r: None,
        )
    assert prepared, "the artifact identity is recorded before the push"
    before = _consumer(tmp_path, "before")
    before.pull(reference, tag="ingest-sigjob", local=registry)
    assert before.auth_status()["state"] == "unsigned"

    dying = False
    values = {"prepared": json.dumps(prepared[0][0]), "prepared_digest": prepared[0][1]}
    recovered = await worker.Worker(fakeredis.FakeRedis(decode_responses=True))._recover(values, request)
    assert recovered is not None
    assert recovered["status"] == "completed"
    assert recovered["attribution"]["fully_vouched"] is True
    assert not any("unsigned" in warning for warning in recovered["warnings"])

    after = _consumer(tmp_path, "after")
    after.pull(reference, tag="ingest-sigjob", local=registry)
    assert after.auth_status()["state"] == "authorized"
    assert after.auth_attribution()["verified"] == recovered["attribution"]["verified"]
    assert after.auth_attribution()["fully_vouched"] is True


@pytest.mark.asyncio
async def test_recovery_refuses_a_governed_publication_it_cannot_complete(
    governed: tuple[Path, str, BrainService, Party], monkeypatch: pytest.MonkeyPatch
) -> None:
    from boltzmann.distribution.local import LocalLayoutRegistry

    registry, reference, source, party = governed
    source.auth_sign(party.public_key.fingerprint)
    source.push(reference, tag="v1", local=registry)

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)
    # The governing key vouches for its own subject, so the writer is the subject the trust root names.
    request = _document_request(reference, actor="source@example.org", sign_with=[party.public_key.fingerprint])

    async def interrupted(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise OSError("the registry never takes the referrer")

    monkeypatch.setattr(LocalLayoutRegistry, "push_referrer", interrupted)
    prepared: list[tuple[dict[str, Any], str]] = []
    with pytest.raises(VitruvioError):
        await processing.process_job(
            request,
            "stuckjob",
            lambda value, digest: prepared.append((json.loads(json.dumps(value)), digest)),
            lambda _i, _r: None,
        )
    values = {"prepared": json.dumps(prepared[0][0]), "prepared_digest": prepared[0][1]}
    with pytest.raises(VitruvioError):
        await worker.Worker(fakeredis.FakeRedis(decode_responses=True))._recover(values, request)


@pytest.mark.asyncio
async def test_a_push_that_landed_before_its_failure_surfaced_is_recovered_rather_than_failed(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry, reference, _ = published

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)
    real = BrainService.push

    def lost_response(self: BrainService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        real(self, *args, **kwargs)
        raise SourceError("the registry's answer was lost")

    monkeypatch.setattr(BrainService, "push", lost_response)
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message_id, fields = _queue(client, _document_request(reference), "lostjob")
    consumer = worker.Worker(client)
    await asyncio.to_thread(consumer._deliver, message_id, fields)

    values = client.hgetall(key)
    assert values["status"] == "completed"
    assert "request" not in values
    assert json.loads(values["result"])["output"]["tag"] == "ingest-lostjob"
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 0
    reader = _consumer(tmp_path, "reader")
    reader.pull(reference, tag="ingest-lostjob", local=registry)
    assert reader.search("New knowledge")["matches"]


@pytest.mark.asyncio
async def test_a_push_whose_outcome_cannot_be_checked_leaves_the_job_recoverable(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reference, _ = published

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)
    real = BrainService.push

    def lost_response(self: BrainService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        real(self, *args, **kwargs)
        raise SourceError("the registry's answer was lost")

    monkeypatch.setattr(BrainService, "push", lost_response)

    def unreachable(*_args: Any, **_kwargs: Any) -> Any:
        raise SourceError("the registry is unreachable")

    monkeypatch.setattr(worker, "resolve_remote", unreachable)
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message_id, fields = _queue(client, _document_request(reference), "uncertainjob")
    consumer = worker.Worker(client)
    await asyncio.to_thread(consumer._deliver, message_id, fields)

    values = client.hgetall(key)
    assert values["status"] == "running"
    assert "request" in values
    assert "prepared" in values
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1
    assert client.get(f"{worker.LEASE_PREFIX}uncertainjob") is None
    assert values["attempts"] == "1"
    for _ in range(2):
        await asyncio.to_thread(consumer._deliver, message_id, fields)
    final = client.hgetall(key)
    assert final["status"] == "failed"
    assert final["attempts"] == "3"
    assert json.loads(final["error"])["code"] == "RETRIES_EXHAUSTED"
    assert "request" not in final
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 0


def test_an_interrupted_attempt_keeps_the_request_for_the_next_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "docker.io")
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message_id, fields = _queue(client, _document_request("example/brain"), "interrupted")
    consumer = worker.Worker(client)

    async def interrupted(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "process_job", interrupted)
    with pytest.raises(KeyboardInterrupt):
        consumer._deliver(message_id, fields)
    values = client.hgetall(key)
    assert values["status"] == "running"
    assert "request" in values
    assert client.get(f"{worker.LEASE_PREFIX}interrupted") is None, "the lease is released with the attempt"
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1

    async def finished(_request: IngestionRequest, job_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"job_id": job_id, "status": "completed", "items": [], "output": None}

    monkeypatch.setattr(worker, "process_job", finished)
    consumer._deliver(message_id, fields)
    values = client.hgetall(key)
    assert values["status"] == "completed"
    assert "request" not in values
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 0


def test_a_stale_attempt_cannot_write_over_its_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "docker.io")
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message_id, fields = _queue(client, _document_request("example/brain"), "fenced")
    consumer = worker.Worker(client)

    stale = worker.Lease(client, "fenced")
    assert stale.acquire()
    client.delete(stale.key)  # Its heartbeats stopped and the lease expired.
    fresh = worker.Lease(client, "fenced")
    assert fresh.acquire()

    with pytest.raises(worker.OwnershipLostError):
        consumer._finish(key, stale, status="failed")
    assert client.hget(key, "status") == "queued"
    assert stale.renew() is False
    assert stale.lost.is_set()
    assert stale.guarded(lambda pipe: pipe.xack(ingest.STREAM, worker.GROUP, message_id)) is False
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1

    # A delivery for a job another attempt holds is left pending and untouched.
    consumer._deliver(message_id, fields)
    assert client.hget(key, "status") == "queued"
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1

    consumer._finish(key, fresh, status="completed", result="{}")
    assert client.hget(key, "status") == "completed"
    fresh.release()
    assert client.get(fresh.key) is None


def test_abandoned_deliveries_are_scanned_from_the_returned_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    consumer = worker.Worker(client)
    ids = [client.xadd(ingest.STREAM, {"job_id": str(index)}) for index in range(12)]
    client.xreadgroup(worker.GROUP, "dead-worker", {ingest.STREAM: ">"}, count=12)
    monkeypatch.setattr(worker, "LEASE_TTL_MS", 0)

    cursor = "0-0"
    claimed: list[str] = []
    for _ in ids:
        cursor, deliveries = consumer._claim_abandoned(cursor)
        claimed.extend(message_id for message_id, _ in deliveries)
    # A scan that restarted at 0-0 each time would have claimed the first entry twelve times over.
    assert claimed == ids


@pytest.mark.asyncio
async def test_redis_job_submission_and_worker_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "docker.io")
    server = fakeredis.FakeServer()
    sync_client = fakeredis.FakeRedis(server=server, decode_responses=True)
    async_client = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    ingest.app.state.redis = async_client

    async def fake_process(
        _request: IngestionRequest,
        job_id: str,
        _prepared: Any,
        progress: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        progress(0, {"index": 0, "kind": "candidates", "ok": True, "changed": False})
        return {"job_id": job_id, "status": "completed", "items": [], "output": None}

    monkeypatch.setattr(worker, "process_job", fake_process)
    body = {
        "brain": {"repository": "example/brain", "tag": "v1"},
        "config": {"actor": {"id": "writer@example.org"}},
        "assisted_by": [],
        "items": [{"kind": "candidates", "task": {}, "candidates": {}}],
    }
    transport = httpx.ASGITransport(app=ingest.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        submitted = await client.post("/v1/ingestions", json=body)
        assert submitted.status_code == 202
        job_id = submitted.json()["data"]["job_id"]
        queued = await async_client.hget(f"{ingest.JOB_PREFIX}{job_id}", "request")
        assert queued is not None
        assert json.loads(queued)["brain"] == body["brain"]
        waiting = await client.get(f"/v1/ingestions/{job_id}")
        assert waiting.json()["data"]["status"] == "queued"

        consumer = worker.Worker(sync_client)
        batches: Any = sync_client.xreadgroup(worker.GROUP, consumer.name, {ingest.STREAM: ">"})
        deliveries: Any = batches[0][1]
        await asyncio.to_thread(consumer._deliver, *deliveries[0])

        finished = await client.get(f"/v1/ingestions/{job_id}")
        assert finished.json()["data"]["status"] == "completed"
        assert finished.json()["data"]["items"][0]["ok"] is True
        assert sync_client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 0
    await async_client.aclose()


def test_governed_publish_requires_an_explicit_authorized_ssh_key() -> None:
    class SignerService:
        def __init__(self) -> None:
            self.signed: list[str] = []
            self.authorized = False

        def auth_keys(self) -> dict[str, Any]:
            return {"keys": [{"fingerprint": "SHA256:good"}]}

        def auth_trust_root(self) -> dict[str, Any]:
            return {"keys": [{"fingerprint": "SHA256:good", "active": True}]}

        def auth_sign(self, fingerprint: str) -> None:
            self.signed.append(fingerprint)

        def auth_status(self) -> dict[str, str]:
            return {"state": "authorized" if self.authorized else "unsigned"}

        def auth_attribution(self) -> dict[str, bool]:
            return {"complete": True, "fully_vouched": True}

    service = SignerService()
    result: dict[str, Any] = {"warnings": []}
    with pytest.raises(ConfigError):
        processing._sign_governed(service, [], result)  # type: ignore[arg-type]
    with pytest.raises(ConfigError):
        processing._sign_governed(service, ["SHA256:other"], result)  # type: ignore[arg-type]
    assert service.signed == []
    with pytest.raises(VitruvioError):
        processing._sign_governed(service, ["SHA256:good"], result)  # type: ignore[arg-type]
    service.authorized = True
    processing._sign_governed(service, ["SHA256:good"], result)  # type: ignore[arg-type]
    assert result["attribution"]["fully_vouched"] is True


# --- the vitruvio-server command ---


def test_the_command_serves_query_and_ingest_through_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    """The role picks the app; host and port come from the flags, else the environment, else loopback and 8080."""
    from vitruvio.server import main as command

    calls: list[tuple[str, str, int]] = []
    monkeypatch.setattr("uvicorn.run", lambda target, *, host, port: calls.append((target, host, port)))
    monkeypatch.delenv("VITRUVIO_SERVER_HOST", raising=False)
    monkeypatch.delenv("VITRUVIO_SERVER_PORT", raising=False)

    command.main(["query"])
    command.main(["ingest", "--port", "8081"])
    monkeypatch.setenv("VITRUVIO_SERVER_HOST", "0.0.0.0")
    monkeypatch.setenv("VITRUVIO_SERVER_PORT", "9000")
    command.main(["query"])
    command.main(["query", "--host", "10.0.0.1"])

    assert calls == [
        ("vitruvio.server.query:app", "127.0.0.1", 8080),
        ("vitruvio.server.ingest:app", "127.0.0.1", 8081),
        ("vitruvio.server.query:app", "0.0.0.0", 9000),
        ("vitruvio.server.query:app", "10.0.0.1", 9000),
    ]


def test_the_command_runs_the_worker_without_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker is a loop, not an ASGI app: the command calls it directly and never starts a server."""
    from vitruvio.server import main as command

    ran: list[str] = []
    monkeypatch.setattr(worker, "main", lambda: ran.append("worker"))
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: pytest.fail("the worker is not served by uvicorn"))

    command.main(["worker"])

    assert ran == ["worker"]


def test_the_command_refuses_a_word_that_is_not_a_role() -> None:
    """`docker run IMAGE python` reaches this: the entrypoint is the command, so a stray word is a usage error, not
    a shell. The release workflow passes `--entrypoint` for that reason."""
    from vitruvio.server import main as command

    with pytest.raises(SystemExit) as refused:
        command.main(["python"])
    assert refused.value.code == 2


@pytest.mark.parametrize("app", [query.app, ingest.app])
async def test_gateway_authorization(app, monkeypatch):
    monkeypatch.setenv("VITRUVIO_SERVER_AUTH_TOKEN", "internal")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/openapi.json")).status_code == 401
        doc = (await client.get("/openapi.json", headers={"Authorization": "Bearer internal"})).json()
        for path, operations in doc["paths"].items():
            if "post" in operations:
                assert any(
                    p["name"] == "X-Registry-Authorization" and p["schema"]["writeOnly"]
                    for p in operations["post"]["parameters"]
                )


async def test_delegation_is_request_scoped(monkeypatch):
    from vitruvio.runtime.registry import delegated_bearer

    monkeypatch.delenv("VITRUVIO_SERVER_LOCAL_REGISTRY", raising=False)
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "registry.example")
    observed = {}

    def resolve_private(request):
        brain.require_approved_registry(request.brain.repository)
        binding = delegated_bearer.get()
        assert binding
        repo, secret = binding
        assert repo == request.brain.repository
        observed[secret.reveal()] = query.QueryCache._key(request, "digest")
        raise brain.DestinationRefusedError("test stop")

    monkeypatch.setattr(query.cache, "_resolve", resolve_private)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:

        async def attempt(repo, token):
            response = await client.post(
                "/v1/brain/state",
                json={"brain": {"repository": repo, "tag": "v1"}},
                headers={"X-Registry-Authorization": "Bearer " + token},
            )
            assert response.status_code == 403
            assert token not in response.text

        await asyncio.gather(
            attempt("registry.example/alice/a", "alice-secret"),
            attempt("registry.example/bob/b", "bob-secret"),
            attempt("registry.example/alice/a", "another-secret"),
            attempt("blocked.example/bob/b", "blocked-secret"),
        )
    assert observed["alice-secret"] == observed["another-secret"]
    assert observed["alice-secret"] != observed["bob-secret"]
    assert "blocked-secret" not in observed
    assert delegated_bearer.get() is None


@pytest.mark.parametrize(
    ("listed", "ocr", "allowed"),
    [
        ((None, None), {}, False),
        (("openrouter:other/model", None), {}, False),
        (("openai:some/model", None), {}, False),
        (("ollama:a:7b, openrouter:some/model", None), {}, True),
        (("ollama:a:7b", None), {"provider": "ollama", "model": "a:7b"}, True),
        (("ollama:a", None), {"provider": "ollama", "model": "a", "base_url": "http://elsewhere:1/v1"}, False),
        (
            ("ollama:a", "http://Elsewhere:1/v1/"),
            {"provider": "ollama", "model": "a", "base_url": "http://elsewhere:1/v1"},
            True,
        ),
        ((None, None), {"enabled": False}, True),
    ],
)
def test_only_an_approved_model_spends_the_operators_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listed: tuple[str | None, str | None],
    ocr: dict[str, Any],
    allowed: bool,
) -> None:
    from vitruvio.server.models import BrainConfig

    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(tmp_path / "registry"))
    for name, value in zip(("MODELS", "URLS"), listed, strict=True):
        monkeypatch.delenv(f"VITRUVIO_SERVER_ALLOWED_OCR_{name}", raising=False)
        if value is not None:
            monkeypatch.setenv(f"VITRUVIO_SERVER_ALLOWED_OCR_{name}", value)
    spec = {"enabled": True, "provider": "openrouter", "model": "some/model", **ocr}
    config = BrainConfig.model_validate({"ingest": {"ocr": spec}})
    target = BrainRef(repository="org/brain", tag="latest")
    if allowed:
        brain.make_service(tmp_path / "work", target, config)
        return
    with pytest.raises(brain.DestinationRefusedError) as refused:
        brain.make_service(tmp_path / "work", target, config)
    assert refused.value.http_status == 403


PAID = {"provider": "openrouter", "model": "some/model", "dims": 8}


@pytest.mark.parametrize(
    ("listed", "spec", "allowed"),
    [
        (None, PAID, False),
        ("openrouter:some/model", PAID, True),
        ("openrouter:some/model", {**PAID, "options": {"provider": {"sort": "price"}}}, True),
        ("openrouter:some/model-2, openai:some/model", PAID, False),
        ("openrouter:some/model", {**PAID, "runtime_model": "other/model"}, False),
        ("openrouter:some/model", {**PAID, "options": {"model": "other/model"}}, False),
        ("openrouter:some/model", {**PAID, "options": {"models": ["other/model"]}}, False),
        (None, {"provider": "hashing", "model": "bow"}, True),
        (None, {"provider": "ollama", "model": "some-model", "dims": 8}, True),
    ],
)
def test_only_an_approved_model_embeds_with_the_operators_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: str | None, spec: dict[str, Any], allowed: bool
) -> None:
    from contextlib import nullcontext

    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(tmp_path / "registry"))
    monkeypatch.delenv("VITRUVIO_SERVER_EMBEDDING_PROFILES", raising=False)
    monkeypatch.delenv("VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS", raising=False)
    if listed is not None:
        monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS", listed)
    config = BrainConfig.model_validate({"embedding": {"text": spec}})
    with nullcontext() if allowed else pytest.raises(brain.DestinationRefusedError):
        brain.make_service(tmp_path / "work", BrainRef(repository="org/brain", tag="latest"), config)


def test_a_table_the_operator_wrote_needs_no_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(tmp_path / "registry"))
    monkeypatch.delenv("VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS", raising=False)
    monkeypatch.setenv("VITRUVIO_SERVER_EMBEDDING_PROFILES", json.dumps({"known": {"text": PAID}}))
    target = BrainRef(repository="org/brain", tag="latest")
    brain.make_service(tmp_path / "same", target, BrainConfig(embedding={"text": PAID}))
    with pytest.raises(brain.DestinationRefusedError):
        brain.make_service(tmp_path / "other", target, BrainConfig(embedding={"text": {**PAID, "model": "other"}}))


@pytest.mark.parametrize("profiles", ["{", '{"known": {"text": {"provider": "openai"}}}', '{"known": 1}', "[]"])
def test_a_broken_profile_does_not_reach_a_listed_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles: str
) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(tmp_path / "registry"))
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS", "openrouter:some/model")
    monkeypatch.setenv("VITRUVIO_SERVER_EMBEDDING_PROFILES", profiles)
    target = BrainRef(repository="org/brain", tag="latest")
    brain.make_service(tmp_path / "listed", target, BrainConfig(embedding={"text": PAID}))
    with pytest.raises(ConfigError, match="EMBEDDING_PROFILES"):
        brain.make_service(tmp_path / "other", target, BrainConfig(embedding={"text": {**PAID, "model": "other"}}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "proposer", "allowed"),
    [
        (None, "structure", True),
        (None, "openai:some-model", False),
        ("openai:some-model", "openai:some-model", True),
        ("openai:some-model", "openai:some-model-2", False),
        ("openai:some-model", "anthropic:some-model", False),
        ("openai:some-model", "openai", False),
        ("openai", "openai", False),
        (None, "nonsense", True),
    ],
)
async def test_only_an_approved_model_proposes(
    published: tuple[Path, str, BrainService],
    monkeypatch: pytest.MonkeyPatch,
    listed: str | None,
    proposer: str,
    allowed: bool,
) -> None:
    monkeypatch.delenv("VITRUVIO_SERVER_ALLOWED_PROPOSER_MODELS", raising=False)
    if listed is not None:
        monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_PROPOSER_MODELS", listed)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(ingest.app.state, "redis", redis, raising=False)
    monkeypatch.setattr(ingest.app.state, "submitting", 0, raising=False)
    items = [
        {"kind": "document", "uri": "https://example.org/a", "origin": "a", "media_type": "text/plain", **extra}
        for extra in ({}, {"proposer": proposer})
    ]
    body = {
        "brain": {"repository": published[1], "tag": "v1"},
        "config": {"actor": {"id": "writer@example.org"}},
        "assisted_by": [],
        "items": items,
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ingest.app), base_url="http://test") as client:
        response = await client.post("/v1/ingestions", json=body)
    if allowed:
        assert response.status_code == 202
        return
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "DESTINATION_REFUSED"
    assert await redis.keys("*") == []

    fetched: list[str] = []
    monkeypatch.setattr(processing, "read_document", lambda uri, _limit: fetched.append(uri))
    with pytest.raises(brain.DestinationRefusedError):
        await processing.process_job(
            IngestionRequest.model_validate(body), "unapproved", lambda *_: None, lambda *_: None
        )
    assert fetched == []


DOCUMENTS = Path(__file__).parents[3] / "tests" / "fixtures" / "documents"


@pytest.fixture
def reading(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An approved model that answers every page, unless told otherwise, and the requests it got."""
    from vitruvio.ingest import ocr

    provider: dict[str, Any] = {"status": 200, "calls": 0}
    answer = {"choices": [{"finish_reason": "stop", "message": {"content": "what the scan says"}}]}

    def respond(_request: httpx.Request) -> httpx.Response:
        provider["calls"] += 1
        return httpx.Response(provider["status"], json=answer)

    build = ocr.OcrReader.__init__
    monkeypatch.setattr(
        ocr.OcrReader, "__init__", lambda self, spec: build(self, spec, transport=httpx.MockTransport(respond))
    )

    async def document(uri: str, _limit: int) -> bytes:
        name = uri.rpartition("/")[2]
        return b"%PDF-1.7 damaged" if name == "damaged.pdf" else (DOCUMENTS / name).read_bytes()

    monkeypatch.setattr(processing, "read_document", document)
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_OCR_MODELS", "ollama:reader")
    return provider


def _scans(reference: str, *names: str, max_pages: int, **extra: Any) -> IngestionRequest:
    spec = {"enabled": True, "provider": "ollama", "model": "reader", "max_pages": max_pages}
    items = [
        {"kind": "document", "uri": f"https://example.org/{name}", "origin": name, "media_type": "application/pdf"}
        for name in names
    ]
    return IngestionRequest.model_validate(
        {
            "brain": {"repository": reference, "tag": "v1"},
            "config": {"actor": {"id": "writer@example.org"}, "ingest": {"ocr": spec}},
            "assisted_by": [],
            "items": items,
            **extra,
        }
    )


@pytest.mark.asyncio
async def test_a_job_shares_its_page_limit_and_reports_it_outside_the_items(
    published: tuple[Path, str, BrainService], reading: dict[str, Any]
) -> None:
    request = _scans(published[1], "scan.pdf", "damaged.pdf", "mixed.pdf", max_pages=1)
    result = await processing.process_job(request, "ocrjob", lambda _result, _digest: None, lambda _i, _r: None)
    assert result["status"] == "completed", "a file that cannot be read does not cost the others"
    last = result["items"][2]["data"]["document"]
    assert last["unread"] == [{"number": 2, "reason": "over-max-pages"}]
    assert result["pages"] == {"total": 4, "unread": 1, "sent": 1, "read": 1}
    assert json.loads(worker._without_items(result))["pages"]["sent"] == 1
    assert reading["calls"] == 1


@pytest.mark.asyncio
async def test_every_attempt_spends_from_the_same_pages(
    published: tuple[Path, str, BrainService], reading: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(*_args: Any, **_kwargs: Any) -> Any:
        raise SourceError("the registry is unreachable")

    monkeypatch.setattr(BrainService, "push", unreachable)
    monkeypatch.setattr(processing, "PUSH_WAITS", (0.0, 0.0))
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    key, message_id, fields = _queue(client, _scans(published[1], "scan.pdf", max_pages=2), "costly")
    consumer = worker.Worker(client)
    sent = []
    for _ in range(3):
        await asyncio.to_thread(consumer._deliver, message_id, fields)
        sent.append(client.hget(key, "pages_sent"))
    assert client.hget(key, "status") == "failed"
    assert sent == ["1", "2", "2"]
    assert reading["calls"] == 2, "the third attempt has nothing left to spend"
    shared = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr(ingest.app.state, "redis", shared, raising=False)
    told = (await ingest.status("costly"))["data"]
    assert (told["status"], told["pages_sent"], "result" in told) == ("failed", 2, False)


def test_the_compose_file_in_the_docs_is_the_real_one() -> None:
    root = Path(__file__).parents[3]
    assert (root / "apps/server/compose.yaml").read_text() in (root / "docs/server/docker.mdx").read_text()


@pytest.mark.asyncio
async def test_a_push_that_fails_once_does_not_cost_the_pages(
    published: tuple[Path, str, BrainService], reading: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    real, pushes = BrainService.push, []

    def flaky(self: BrainService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        pushes.append(1)
        if len(pushes) == 1:
            raise SourceError("the registry is unreachable")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(BrainService, "push", flaky)
    monkeypatch.setattr(processing, "PUSH_WAITS", (0.0,))
    request = _scans(published[1], "scan.pdf", max_pages=1)
    result = await processing.process_job(request, "flaky", lambda *_: None, lambda *_: None)
    assert result["status"] == "completed"
    assert result["pages"] == {"total": 1, "unread": 0, "sent": 1, "read": 1}
    assert (len(pushes), reading["calls"]) == (2, 1)


@pytest.mark.asyncio
async def test_pages_that_cannot_be_recorded_are_not_sent(
    published: tuple[Path, str, BrainService], reading: dict[str, Any]
) -> None:
    from redis.exceptions import OutOfMemoryError

    def full(_total: int) -> None:
        raise OutOfMemoryError("OOM")

    request = _scans(published[1], "scan.pdf", max_pages=2)
    with pytest.raises(OutOfMemoryError):
        await processing.process_job(request, "fulljob", lambda *_: None, lambda *_: None, spending=full)
    assert reading["calls"] == 0


@pytest.mark.asyncio
async def test_only_pages_the_provider_was_asked_for_count(
    published: tuple[Path, str, BrainService], reading: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.ingest import documents

    drawn = {number: b"page %d" % number for number in range(1, 9)}
    monkeypatch.setattr(documents, "pictures", lambda *_: drawn)
    reading["status"] = 402
    totals: list[int] = []
    request = _scans(published[1], "scan.pdf", max_pages=50)
    result = await processing.process_job(request, "nocredit", lambda *_: None, lambda *_: None, spending=totals.append)
    assert result["pages"]["sent"] == reading["calls"] == totals[-1] < 8
    assert totals[0] == 8, "counted before anything was sent"


@pytest.mark.asyncio
async def test_a_job_that_cannot_be_signed_pays_for_nothing(
    governed: tuple[Path, str, BrainService, Party], reading: dict[str, Any]
) -> None:
    registry, reference, source, party = governed
    source.auth_sign(party.public_key.fingerprint)
    source.push(reference, tag="v1", local=registry)
    request = _scans(reference, "scan.pdf", max_pages=2, sign_with=["SHA256:unknown"])
    with pytest.raises(ConfigError, match="not loaded and authorized"):
        await processing.process_job(request, "unsigned", lambda *_: None, lambda *_: None)
    assert reading["calls"] == 0


def test_model_profile_never_bypasses_endpoint_policy(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from vitruvio.server.models import BrainConfig

    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(tmp_path / "registry"))
    monkeypatch.delenv("VITRUVIO_SERVER_ALLOWED_EMBEDDING_URLS", raising=False)
    monkeypatch.setattr(brain, "declared_models", lambda _: ["known"])
    profile = {
        "text": {
            "provider": "openai-compatible",
            "model": "example",
            "dims": 8,
            "base_url": "https://blocked.example/v1",
        }
    }
    monkeypatch.setenv("VITRUVIO_SERVER_EMBEDDING_PROFILES", json.dumps({"known": profile}))
    target = BrainRef(repository="org/brain", tag="latest")
    installed = Mock(spec=brain.InstalledBrain, service=None)
    with pytest.raises(brain.DestinationRefusedError):
        brain.select_query_model(installed, tmp_path, target, BrainConfig())
    brain.select_query_model(installed, tmp_path, target, BrainConfig(embedding={"text": {"provider": "hashing"}}))
    assert installed.service is None


@pytest.mark.asyncio
async def test_manifest_precondition_on_cached_search(published: tuple[Path, str, BrainService]) -> None:
    _, reference, _ = published
    ref = {"repository": reference, "tag": "v1"}
    payload = {"brain": ref, "text": "Original"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:
        response = await client.post("/v1/search", json=payload)
        ref["expected_manifest_digest"] = response.json()["data"]["manifest_digest"]
        assert (await client.post("/v1/search", json=payload)).status_code == 200
        ref["expected_manifest_digest"] = "sha256:" + "0" * 64
        changed = await client.post("/v1/search", json=payload)
        assert changed.status_code == 409
        assert changed.json()["error"]["code"] == "MANIFEST_CHANGED"
        ref["expected_manifest_digest"] = "invalid"
        assert (await client.post("/v1/search", json=payload)).status_code == 422


@pytest.mark.asyncio
async def test_manifest_precondition_at_job_start(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, reference, source = published
    request = _document_request(reference)
    digest = brain.resolve_remote(request.brain).digest
    request.brain.expected_manifest_digest = digest
    server = fakeredis.FakeServer()
    queue = fakeredis.FakeRedis(server=server, decode_responses=True)
    async with fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as client:
        monkeypatch.setattr(ingest.app.state, "redis", client, raising=False)
        job_id = (await ingest.submit(request))["data"]["job_id"]
        key = f"{ingest.JOB_PREFIX}{job_id}"
        queued = await client.hget(key, "request")
        assert queued is not None
        assert json.loads(queued)["brain"]["expected_manifest_digest"] == digest

        source.register(Evidence.from_bytes(b"Moved", origin="test:moved", media_type="text/plain"))
        await source.push_async(reference, tag="v1", local=registry)
        assert (
            brain.resolve_remote(request.brain.model_copy(update={"expected_manifest_digest": None})).digest != digest
        )
        consumer = worker.Worker(queue)
        batches: Any = queue.xreadgroup(worker.GROUP, consumer.name, {ingest.STREAM: ">"})
        await asyncio.to_thread(consumer._deliver, *batches[0][1][0])
        record = await client.hgetall(key)
        assert record["status"] == "failed"
        error = json.loads(record["error"])
        assert error["code"] == "MANIFEST_CHANGED"
        assert error["retryable"] is False
        assert "prepared" not in record
        assert "result" not in record
        assert queue.xpending(ingest.STREAM, worker.GROUP)["pending"] == 0


@pytest.mark.parametrize("app", [query.app, ingest.app])
async def test_hosted_requires_credentials(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VITRUVIO_SERVER_INSECURE_LOCAL")
    with pytest.raises(RuntimeError, match="AUTH_TOKEN"):
        async with app.router.lifespan_context(app):
            pytest.fail("started without a token")
    monkeypatch.setenv("VITRUVIO_SERVER_AUTH_TOKEN", "gateway")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/v1/brain/state" if app is query.app else "/v1/ingestions"
        payload = (
            _document_request("example/brain").model_dump()
            if app is ingest.app
            else {"brain": {"repository": "example/brain", "tag": "v1"}}
        )
        assert (await client.post(url, json=payload)).status_code == 401
        response = await client.post(url, json=payload, headers={"Authorization": "Bearer gateway"})
        assert response.status_code == 403


async def test_cache_reauthorizes_before_reusing_install(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from vitruvio.server.auth import credential

    _, reference, _ = published
    original = query.cache._resolve
    install = Mock(wraps=query.install)
    monkeypatch.setattr(query, "install", install)

    # A local OCI registry provides the bytes. Simulate its per-token authorization at resolution.
    async def _bound(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(query, "bind_repository_async", _bound)
    observed = []

    def authorize(request: SearchRequest) -> RemoteArtifact:
        token = credential.get()
        assert token is not None
        observed.append(token.reveal())
        if token.reveal() == "denied":
            raise brain.DestinationRefusedError("denied")
        return original(request)

    monkeypatch.setattr(query.cache, "_resolve", authorize)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:
        for token, status in [("first", 200), ("renewed", 200), ("denied", 403)]:
            response = await client.post(
                "/v1/search",
                json={"brain": {"repository": reference, "tag": "v1"}, "text": "Original"},
                headers={"X-Registry-Authorization": f"Bearer {token}"},
            )
            assert response.status_code == status
    assert observed == ["first", "renewed", "denied"]
    assert install.call_count == 1


async def test_s3_requires_explicit_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.kernel import EvidenceRefusedError
    from vitruvio.server.documents import read_document

    monkeypatch.delenv("VITRUVIO_SERVER_ALLOWED_S3_PREFIXES", raising=False)
    with pytest.raises(EvidenceRefusedError):
        await read_document("s3://data/docs/a", 100)
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_S3_PREFIXES", "s3://data/docs/")
    for uri in ("s3://other/docs/a", "s3://data/docs-old/a", "s3://data/docs/../private"):
        with pytest.raises(EvidenceRefusedError):
            await read_document(uri, 100)


async def test_s3_approved_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from vitruvio.server.documents import read_document

    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_S3_PREFIXES", "s3://data/docs/")
    stream = Mock()
    stream.iter_chunks.return_value = [b"allowed"]
    client = Mock()
    client.get_object.return_value = {"Body": stream}
    monkeypatch.setattr("boto3.client", Mock(return_value=client))
    assert await read_document("s3://data/docs/a", 100) == b"allowed"
    client.get_object.assert_called_once_with(Bucket="data", Key="docs/a")
    stream.close.assert_called_once()


async def test_waiter_retries_after_installers_credential_expires(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.kernel import CredentialError, Secret
    from vitruvio.server.auth import credential

    _, reference, _ = published
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})

    async def _bound(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(query, "bind_repository_async", _bound)
    original = query.install
    started = threading.Event()
    release = threading.Event()
    attempts = []

    def install(service: BrainService, ref: BrainRef, digest: str) -> brain.InstalledBrain:
        token = credential.get()
        assert token is not None
        attempts.append(token.reveal())
        if token.reveal() == "old":
            started.set()
            assert release.wait(10)
            raise CredentialError("expired")
        return original(service, ref, digest)

    async def search(token: str) -> dict[str, Any]:
        scope = credential.set(Secret(token, "test"))
        try:
            return await query.search(request)
        finally:
            credential.reset(scope)

    monkeypatch.setattr(query, "install", install)
    first = asyncio.create_task(search("old"))
    assert await asyncio.to_thread(started.wait, 10)
    second = asyncio.create_task(search("fresh"))
    try:
        async with asyncio.timeout(10):
            while not any(entry.users == 2 for entry in query.cache._entries.values()):
                await asyncio.sleep(0.01)
    finally:
        release.set()
    with pytest.raises(CredentialError):
        await first
    assert (await second)["ok"]
    assert attempts == ["old", "fresh"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_governed_revalidation_releases_entry(
    governed: tuple[Path, str, BrainService, Party], monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    registry, reference, source, _ = governed
    source.push(reference, tag="v1", local=registry)
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})
    cache = query.QueryCache()
    async with cache.use(request):
        pass
    entry = next(iter(cache._entries.values()))
    started = threading.Event()
    finish = threading.Event()

    def interrupted(_remote: RemoteArtifact) -> list[str]:
        started.set()
        if cancel:
            assert finish.wait(10)
        raise TimeoutError

    monkeypatch.setattr(RemoteArtifact, "signatures", interrupted)
    task = asyncio.create_task(cache.acquire(request))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
    finally:
        finish.set()
    assert entry.users == 0
    cache.capacity = 0
    cache._evict()
    assert not cache._entries
    assert entry.directory is not None
    assert not Path(entry.directory.name).exists()


async def test_cancelled_install_keeps_directory_and_slot_until_pull_returns(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reference, _ = published
    cache = query.QueryCache(max_installs=1, capacity=0)
    entered = threading.Event()
    finish = threading.Event()
    original = query.install
    paths: list[Path] = []
    services: list[BrainService] = []

    def paused(service: BrainService, ref: BrainRef, digest: str) -> brain.InstalledBrain:
        paths.append(service.config.brain)
        services.append(service)
        if len(paths) == 1:
            entered.set()
            assert finish.wait(10)
            assert paths[0].exists()
        return original(service, ref, digest)

    monkeypatch.setattr(query, "install", paused)

    async def read(actor: str) -> None:
        request = SearchRequest.model_validate(
            {"brain": {"repository": reference, "tag": "v1"}, "config": {"actor": {"id": actor}}, "text": "Original"}
        )
        async with cache.use(request):
            pass

    first = asyncio.create_task(read("first@example.org"))
    assert await asyncio.to_thread(entered.wait, 10)
    second = asyncio.create_task(read("second@example.org"))
    try:
        async with asyncio.timeout(10):
            while len(cache._entries) < 2:
                await asyncio.sleep(0.01)
        first.cancel()
        await asyncio.sleep(0)
        assert cache._install_slots.locked()
        assert sum(entry.directory is not None for entry in cache._entries.values()) == 1
        assert len(paths) == 1
        assert paths[0].parent.exists()
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert len(paths) == 2
    assert all(not path.exists() for path in paths)
    assert all(not service.session._cache for service in services)
    assert not cache._entries


async def test_registry_executor_propagates_request_context() -> None:
    from vitruvio.kernel import Secret
    from vitruvio.server.auth import credential

    token = Secret("test", "test")
    scope = credential.set(token)
    try:
        assert await query._registry_call(credential.get) is token
        assert (await query._registry_call(lambda: threading.current_thread().name)).startswith("registry")
    finally:
        credential.reset(scope)


async def test_shutdown_waits_for_blocking_reader(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reference, _ = published
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})
    started = threading.Event()
    finish = threading.Event()

    def blocking(*_args: Any) -> tuple[dict[str, Any], list[str]]:
        started.set()
        assert finish.wait(10)
        return {}, []

    monkeypatch.setattr(query, "search_with_model", blocking)
    existing = asyncio.all_tasks()
    reader = asyncio.create_task(query.search(request))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        entry = next(iter(query.cache._entries.values()))
        assert entry.directory is not None
        root = Path(entry.directory.name)
        query.cache.close()
        for task in asyncio.all_tasks() - existing:
            task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert root.exists()
        assert entry.users == 1
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert not root.exists()


async def test_pending_slot_does_not_evict_warm_layout(published: tuple[Path, str, BrainService]) -> None:
    _, reference, _ = published
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})
    cache = query.QueryCache(capacity=1)
    try:
        async with cache.use(request) as warm:
            cache._entries["waiting"] = query.CacheEntry("waiting", asyncio.get_running_loop().create_future(), users=1)
        async with cache.use(request) as hit:
            assert hit is warm
    finally:
        cache.close()


async def test_cancelled_anyio_scope_drains_without_spinning(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    import anyio

    loop = asyncio.get_running_loop()
    work: asyncio.Future[None] = loop.create_future()
    shield = Mock(wraps=asyncio.shield)
    monkeypatch.setattr(asyncio, "shield", shield)
    with anyio.CancelScope() as scope:
        scope.cancel()
        loop.call_later(0.05, work.set_result, None)
        await query._finish_before_release(work)
        pytest.fail("cancellation was swallowed")
    assert scope.cancelled_caught
    assert work.done()
    assert not work.cancelled()
    assert shield.call_count <= 3


async def test_cancelled_installer_preserves_success_for_waiter(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reference, _ = published
    request = SearchRequest.model_validate({"brain": {"repository": reference, "tag": "v1"}, "text": "Original"})
    cache = query.QueryCache(capacity=0)
    entered = threading.Event()
    finish = threading.Event()
    original = query.install
    pulls = 0

    def paused(service: BrainService, ref: BrainRef, digest: str) -> brain.InstalledBrain:
        nonlocal pulls
        pulls += 1
        entered.set()
        assert finish.wait(10)
        return original(service, ref, digest)

    monkeypatch.setattr(query, "install", paused)
    owner = asyncio.create_task(cache.acquire(request))
    assert await asyncio.to_thread(entered.wait, 10)
    entry = next(iter(cache._entries.values()))
    waiter = asyncio.create_task(cache.acquire(request))
    try:
        async with asyncio.timeout(10):
            while entry.users != 2:
                await asyncio.sleep(0.01)
        owner.cancel()
        await asyncio.sleep(0)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert await waiter is entry
    assert entry.users == 1
    assert pulls == 1
    assert entry.directory is not None
    assert Path(entry.directory.name).exists()
    assert entry.installed.service.verify()["verified"]
    await cache.release(entry)
    assert not cache._entries
    assert not Path(entry.directory.name).exists()


@pytest.mark.parametrize(
    ("bearer", "attempts", "code"),
    [
        ("a.eyJleHAiOjB9.b", "0", "CREDENTIAL_EXPIRED"),
        ("opaque", "3", "RETRIES_EXHAUSTED"),
        ("opaque", "broken", "INTERNAL"),
    ],
)
def test_worker_terminal_guards(bearer: str, attempts: str, code: str) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message, fields = _queue(client, _document_request("example.org/team/brain"), "guarded")
    client.hset(key, mapping={"registry_bearer": bearer, "attempts": attempts})
    worker.Worker(client)._deliver(message, fields)
    values = client.hgetall(key)
    assert values["status"] == "failed"
    assert json.loads(values["error"])["code"] == code
    assert "registry_bearer" not in values
    assert "request" not in values
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 0


@pytest.mark.asyncio
async def test_a_silent_registry_does_not_starve_later_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """More stalled resolutions than registry threads: each must give its thread back, so the next caller is heard."""
    import socket

    monkeypatch.setenv("VITRUVIO_REGISTRY_TIMEOUT", "0.3")
    monkeypatch.setenv("VITRUVIO_SERVER_INSECURE", "1")
    with socket.create_server(("127.0.0.1", 0), backlog=64) as listener:
        host = f"127.0.0.1:{listener.getsockname()[1]}"
        monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", host)
        payload = {"brain": {"repository": f"{host}/team/brain", "tag": "v1"}, "text": "x"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:
            responses = await asyncio.wait_for(
                asyncio.gather(*[client.post("/v1/search", json=payload) for _ in range(20)]), timeout=15
            )
    assert {response.status_code for response in responses} == {502}
    assert all(response.json()["error"]["retryable"] for response in responses)
    assert await asyncio.wait_for(query._registry_call(lambda: "free"), timeout=1) == "free"


@pytest.fixture
def served(governed: tuple[Path, str, BrainService, Party]) -> Iterator[tuple[str, dict[str, Any]]]:
    """The governed brain, signed, behind a read-only HTTP registry whose answers a test can break by path."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    registry, reference, source, party = governed
    source.auth_sign(party.public_key.fingerprint)
    source.push(reference, tag="v1", local=registry)
    layout = registry / reference
    broken: dict[str, Any] = {"when": lambda _path: None, "seen": []}

    def blob(digest: str) -> Path:
        return layout / "blobs" / digest.replace(":", "/")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def reply(self, status: int, body: bytes = b"{}", media_type: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:
            broken["seen"].append(self.path)
            if (status := broken["when"](self.path)) is not None:
                return self.reply(status)
            manifests = json.loads((layout / "index.json").read_text())["manifests"]
            kind, name = self.path.partition("?")[0].split("/")[-2:]
            if kind == "manifests":
                tags = {
                    item.get("annotations", {}).get("org.opencontainers.image.ref.name"): item for item in manifests
                }
                digest = tags[name]["digest"] if name in tags else name
                body = blob(digest).read_bytes()
                return self.reply(200, body, json.loads(body)["mediaType"])
            if kind == "referrers":
                listed = [
                    {**item, "artifactType": json.loads(blob(item["digest"]).read_text()).get("artifactType")}
                    for item in manifests
                    if json.loads(blob(item["digest"]).read_text()).get("subject", {}).get("digest") == name
                ]
                return self.reply(200, json.dumps({"schemaVersion": 2, "manifests": listed}).encode())
            return self.reply(200, blob(name).read_bytes(), "application/octet-stream")

        do_HEAD = do_GET  # noqa: N815 -- the name http.server calls

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"127.0.0.1:{server.server_address[1]}/{reference}", broken
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["listing", "manifest", "record"])
async def test_a_signed_brain_is_never_cached_as_unsigned_because_a_lookup_failed(
    lookup: str,
    served: tuple[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK pulls on without the signatures it could not fetch, and the cache would keep that answer."""
    reference, broken = served
    monkeypatch.delenv("VITRUVIO_SERVER_LOCAL_REGISTRY")
    monkeypatch.setenv("VITRUVIO_SERVER_INSECURE", "true")
    monkeypatch.setenv(brain.ENV_ALLOWED_REGISTRIES, reference.partition("/")[0])
    monkeypatch.setattr("vitruvio.runtime.registry.REQUEST_ATTEMPTS", 1)
    remote = brain.resolve_remote(BrainRef(repository=reference, tag="v1"))
    signatures = remote.signatures()
    host, _, repository = reference.partition("/")
    documents = [
        httpx.get(f"http://{host}/v2/{repository}/manifests/{item}", trust_env=False).json() for item in signatures
    ]
    broken_digests = {
        "listing": [],
        "manifest": signatures,
        "record": [document["layers"][0]["digest"] for document in documents],
    }[lookup]

    listings: list[str] = []

    def fail(path: str) -> int | None:
        if "/referrers/" in path:
            listings.append(path)
            # The first listing is the server's own; the second one is the pull's.
            return 503 if lookup == "listing" and len(listings) == 2 else None
        return 503 if any(digest in path for digest in broken_digests) else None

    broken["when"] = fail
    request = BrainRequest(brain=BrainRef(repository=reference, tag="v1"))
    with pytest.raises(VitruvioError) as caught:
        await query.state(request)
    assert caught.value.code == "REGISTRY_FAILED"
    assert caught.value.retryable
    broken["when"] = lambda _path: None
    assert (await query.state(request))["data"]["authenticity"]["state"] == "authorized"


@pytest.mark.asyncio
async def test_a_dangling_signature_does_not_make_a_brain_impossible_to_query(
    served: tuple[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever can push can attach one, so only a failure of the registry itself may stop a pull."""
    reference, broken = served
    monkeypatch.delenv("VITRUVIO_SERVER_LOCAL_REGISTRY")
    monkeypatch.setenv("VITRUVIO_SERVER_INSECURE", "true")
    monkeypatch.setenv(brain.ENV_ALLOWED_REGISTRIES, reference.partition("/")[0])
    signatures = brain.resolve_remote(BrainRef(repository=reference, tag="v1")).signatures()
    broken["when"] = lambda path: 404 if any(item in path for item in signatures) else None
    answer = await query.state(BrainRequest(brain=BrainRef(repository=reference, tag="v1")))
    assert answer["data"]["authenticity"]["state"] == "unsigned"


def _resolver(monkeypatch: pytest.MonkeyPatch, *answers: list[str]) -> list[str]:
    """Script what a name resolves to on each lookup, and record the lookups."""
    from vitruvio.server import documents

    seen: list[str] = []

    async def getaddrinfo(_loop: Any, host: str, port: int, **_kwargs: Any) -> list[Any]:
        seen.append(host)
        return [(0, 0, 0, "", (address, port)) for address in answers[min(len(seen), len(answers)) - 1]]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    monkeypatch.delenv(documents.ENV_ALLOWED_HOSTS, raising=False)
    return seen


async def _chunks(data: bytes) -> Any:
    """A body that arrives, where plain bytes would be a response that was already read."""
    yield data


def _sent(monkeypatch: pytest.MonkeyPatch, *, unreachable: frozenset[str] = frozenset()) -> list[httpx.Request]:
    """Record what would reach the network."""
    requests: list[httpx.Request] = []

    async def send(_transport: Any, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host in unreachable:
            raise httpx.ConnectError("no route")
        return httpx.Response(200, content=_chunks(b"body"))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::7f00:1",
        "::ffff:0:a00:1",
        "::1",
        "::",
        "fc00::1",
        "fe80::1%eth0",
        "fec0::1",
        "ff02::1",
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::",
    ],
)
async def test_a_document_host_on_an_internal_address_is_never_contacted(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.kernel import EvidenceRefusedError
    from vitruvio.server.documents import read_document

    _resolver(monkeypatch, [address], ["93.184.215.14", address])
    requests = _sent(monkeypatch)
    for _ in range(2):  # Alone, then hidden behind a public one.
        with pytest.raises(EvidenceRefusedError, match="public address") as caught:
            await read_document("https://files.example.org/a", 100)
        assert address not in str(caught.value)
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "[::1]", "2130706433", "localhost"])
async def test_an_internal_address_written_in_the_uri_is_refused(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the real resolver, which is what decides that 2130706433 is the loopback."""
    from vitruvio.kernel import EvidenceRefusedError
    from vitruvio.server.documents import read_document

    requests = _sent(monkeypatch)
    with pytest.raises(EvidenceRefusedError):
        await read_document(f"https://{host}/a", 100)
    assert requests == []


@pytest.mark.asyncio
async def test_a_rebinding_name_is_resolved_once_and_the_checked_address_is_the_one_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitruvio.server.documents import read_document

    lookups = _resolver(monkeypatch, ["93.184.215.14"], ["127.0.0.1"])
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    requests = _sent(monkeypatch)
    assert await read_document("https://files.example.org:8443/a?sig=1", 100) == b"body"
    assert lookups == ["files.example.org"]
    (request,) = requests
    assert str(request.url) == "https://93.184.215.14:8443/a?sig=1"
    assert request.headers["host"] == "files.example.org:8443"
    assert request.extensions["sni_hostname"] == "files.example.org", "the certificate is still the name's"


@pytest.mark.asyncio
async def test_a_host_with_an_unreachable_address_falls_back_to_its_next_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """An IPv6 answer on a worker with no IPv6 route is the ordinary case."""
    from vitruvio.server.documents import read_document

    _resolver(monkeypatch, ["2606:2800:21f:cb07:6820:80da:af6b:8b2c", "93.184.215.14"])
    requests = _sent(monkeypatch, unreachable=frozenset({"2606:2800:21f:cb07:6820:80da:af6b:8b2c"}))
    assert await read_document("https://files.example.org/a", 100) == b"body"
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_only_listed_document_hosts_are_contacted_once_a_list_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.kernel import EvidenceRefusedError
    from vitruvio.server.documents import read_document

    lookups = _resolver(monkeypatch, ["93.184.215.14"])
    _sent(monkeypatch)
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_DOCUMENT_HOSTS", "Files.example.org, cdn.example.org")
    assert await read_document("https://files.EXAMPLE.org./a", 100) == b"body"
    for host in ("example.org", "evil-files.example.org", "files.example.org.evil.test"):
        with pytest.raises(EvidenceRefusedError, match="not approved"):
            await read_document(f"https://{host}/a", 100)
    assert len(lookups) == 1, "a refused host is not even looked up"


@pytest.mark.asyncio
async def test_an_internationalised_host_keeps_one_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver's own encoding turns this name into fass.example.org, which is somebody else."""
    from vitruvio.server.documents import read_document

    lookups = _resolver(monkeypatch, ["93.184.215.14"])
    _sent(monkeypatch)
    for listed in ("faß.example.org", "xn--fa-hia.example.org"):
        monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_DOCUMENT_HOSTS", listed)
        assert await read_document("https://faß.example.org/a", 100) == b"body"
        assert await read_document("https://xn--fa-hia.example.org/a", 100) == b"body"
    assert set(lookups) == {"xn--fa-hia.example.org"}


@pytest.mark.asyncio
async def test_a_missing_name_and_an_internal_one_answer_alike(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.server.documents import read_document

    async def missing(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    async def refusal() -> tuple[str, str]:
        with pytest.raises(VitruvioError) as refused:
            await read_document("https://billing.internal.example/a", 100)
        return str(refused.value.code), str(refused.value)

    _resolver(monkeypatch, ["10.0.0.7"])
    internal = await refusal()
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", missing)
    assert await refusal() == internal

    async def unavailable(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror(socket.EAI_AGAIN, "try again")

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", unavailable)
    with pytest.raises(SourceError) as failed:
        await read_document("https://billing.internal.example/a", 100)
    assert failed.value.retryable, "the resolver failed, not the document"


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["gzip", "gzip, gzip", "br"])
async def test_a_compressed_document_cannot_outgrow_the_limit(monkeypatch: pytest.MonkeyPatch, encoding: str) -> None:
    from vitruvio.kernel import EvidenceRefusedError
    from vitruvio.server.documents import read_document

    answer = {"body": gzip.compress(b"0" * 50_000_000)}
    if "," in encoding:
        answer["body"] = gzip.compress(answer["body"])

    async def send(_transport: Any, _request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-encoding": encoding}, content=_chunks(answer["body"]))

    _resolver(monkeypatch, ["93.184.215.14"])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    tracemalloc.start()
    try:
        with pytest.raises(EvidenceRefusedError):
            await read_document("https://files.example.org/a", 1000)
        assert tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


# Without the time that gzip records: every test process has to build the same cases.
GZIPPED = gzip.compress(b"small", mtime=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("encoding", "body", "outcome"),
    [
        ("gzip", GZIPPED, b"small"),
        ("gzip, identity", GZIPPED, b"small"),
        ("deflate", zlib.compress(b"small"), b"small"),
        ("aws-chunked", b"small", b"small"),
        ("gzip", GZIPPED + b"\0" * 10, "after the end"),
        ("gzip", GZIPPED[:-9], "ended early"),
        ("gzip", b"small", "download failed"),
    ],
)
async def test_a_compressed_document_is_whole_or_refused(
    monkeypatch: pytest.MonkeyPatch, encoding: str, body: bytes, outcome: bytes | str
) -> None:
    from vitruvio.server.documents import read_document

    async def send(_transport: Any, _request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-encoding": encoding}, content=_chunks(body))

    _resolver(monkeypatch, ["93.184.215.14"])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    if isinstance(outcome, bytes):
        assert await read_document("https://files.example.org/a", 5) == outcome
    else:
        with pytest.raises(VitruvioError, match=outcome):
            await read_document("https://files.example.org/a", 5)


@pytest.mark.asyncio
async def test_a_download_still_trusts_the_certificates_of_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vitruvio.server.documents import read_document

    _resolver(monkeypatch, ["93.184.215.14"])
    _sent(monkeypatch)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "absent.pem"))
    with pytest.raises(FileNotFoundError):
        await read_document("https://files.example.org/a", 100)


@pytest.mark.asyncio
async def test_a_download_that_never_ends_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.server import documents

    _resolver(monkeypatch, ["93.184.215.14"])

    async def drip(_transport: Any, _request: httpx.Request) -> httpx.Response:
        async def body() -> Any:
            while True:
                yield b"."
                await asyncio.sleep(0.01)

        return httpx.Response(200, content=body())

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", drip)
    monkeypatch.setattr(documents, "DOWNLOAD_SECONDS", 0.1)
    with pytest.raises(SourceError, match="download failed"):
        await documents.read_document("https://files.example.org/a", 10_000_000)


def test_every_item_of_a_job_is_checked(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reference, _ = published
    _sent(monkeypatch)
    _resolver(monkeypatch, ["93.184.215.14"], ["10.0.0.1"], ["93.184.215.14"])
    request = _document_request(reference)
    request.items = [request.items[0].model_copy(update={"origin": f"test:{index}"}) for index in range(3)]
    result = asyncio.run(processing.process_job(request, "mixed", lambda *_: None, lambda *_: None))
    assert [item["ok"] for item in result["items"]] == [True, False, True]


def test_once_runs_one_job_and_says_when_there_was_none(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.server.main import main

    _, reference, _ = published
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(worker.redis, "from_url", lambda *_args, **_kwargs: client)

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)

    def once() -> Any:
        with pytest.raises(SystemExit) as stopped:
            main(["worker", "--once"])
        return stopped.value.code

    assert once() == worker.EXIT_IDLE
    for job_id in ("first", "second"):
        key = f"{ingest.JOB_PREFIX}{job_id}"
        client.hset(key, mapping={"status": "queued", "request": _document_request(reference).model_dump_json()})
        client.xadd(ingest.STREAM, {"job_id": job_id})
    assert once() == 0
    assert [client.hget(f"{ingest.JOB_PREFIX}{job}", "status") for job in ("first", "second")] == [
        "completed",
        "queued",
    ]
    # A worker that died between finishing a job and acknowledging it leaves a delivery with nothing to do.
    client.hset(f"{ingest.JOB_PREFIX}settled", mapping={"status": "completed"})
    client.xadd(ingest.STREAM, {"job_id": "settled"})
    client.xadd(ingest.STREAM, {"job_id": "expired"})
    third: dict[Any, Any] = {"status": "queued", "request": _document_request(reference).model_dump_json()}
    client.hset(f"{ingest.JOB_PREFIX}third", mapping=third)
    client.xadd(ingest.STREAM, {"job_id": "third"})
    assert once() == 0
    assert client.hget(f"{ingest.JOB_PREFIX}second", "status") == "completed"
    assert once() == 0
    assert client.hget(f"{ingest.JOB_PREFIX}third", "status") == "completed", "the settled ones did not count"
    client.xadd(ingest.STREAM, {"job_id": "settled"})
    assert once() == worker.EXIT_IDLE

    client.hset(f"{ingest.JOB_PREFIX}fourth", mapping=third)
    client.xadd(ingest.STREAM, {"job_id": "fourth"})
    monkeypatch.setattr(worker.Worker, "_run_job", lambda *_: False)
    assert once() == worker.EXIT_PENDING
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1, "its delivery survives the process"
    assert len(client.xinfo_consumers(ingest.STREAM, worker.GROUP)) == 1, "finished one-shot workers leave no trace"


def _submission(reference: str = "example/brain", **changes: Any) -> dict[str, Any]:
    return {**_document_request(reference).model_dump(mode="json", exclude_defaults=True), **changes}


@pytest.mark.asyncio
async def test_a_retried_submission_returns_the_job_it_already_created(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(ingest.app.state, "redis", client, raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ingest.app), base_url="http://test") as api:

        async def submit(key: str | None, **changes: Any) -> httpx.Response:
            headers = {"Idempotency-Key": key} if key is not None else {}
            return await api.post("/v1/ingestions", json=_submission(**changes), headers=headers)

        together = await asyncio.gather(*[submit("one") for _ in range(8)])
        assert {response.status_code for response in together} == {202}
        (job_id,) = {response.json()["data"]["job_id"] for response in together}
        assert await client.xlen(ingest.STREAM) == 1
        assert 0 < await client.ttl((await client.keys(f"{ingest.IDEMPOTENCY_PREFIX}*"))[0]) <= ingest.RESULT_TTL

        await client.hset(f"{ingest.JOB_PREFIX}{job_id}", "status", "completed")
        assert (await submit("one")).json()["data"] == {
            "job_id": job_id,
            "status": "completed",
            "status_url": f"/v1/ingestions/{job_id}",
        }
        reused = await submit("one", items=_submission()["items"] * 2)
        assert reused.status_code == 409
        assert reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

        others = [await submit("two"), await submit(None), await submit(None)]
        assert len({job_id, *[response.json()["data"]["job_id"] for response in others]}) == 4
        assert (await submit("")).status_code == 400
        assert (await submit("x" * 256)).status_code == 400
    await client.aclose()


EXPIRED_TOKEN = "a.eyJleHAiOjB9.b"


async def _submit_again(client: Any, request: IngestionRequest, token: str) -> tuple[str, str]:
    credential.set(Secret(token, "test"))
    output_credential.set(Secret(f"{token}-output", "test"))
    job_id, status = await ingest._enqueue(client, request, request.model_dump_json(), "key")
    return f"{ingest.JOB_PREFIX}{job_id}", status


@pytest.mark.asyncio
async def test_a_retry_renews_the_delegation_until_the_job_finishes() -> None:
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    request = _document_request("example/brain")

    key, _ = await _submit_again(client, request, "first")
    from vitruvio.server.job_secrets import reveal

    assert await _submit_again(client, request, "second") == (key, "queued")
    stored = await client.hget(key, "registry_bearer")
    assert isinstance(stored, str)
    assert stored != "second"
    assert reveal(stored) == "second"
    await client.hset(key, "status", "running")
    assert await _submit_again(client, request, "third") == (key, "running")
    source, output = await client.hmget(key, "registry_bearer", "output_bearer")
    assert isinstance(source, str)
    assert isinstance(output, str)
    assert (reveal(source), reveal(output)) == ("third", "third-output")
    for error in ("{}", json.dumps({"code": "INTERNAL"})):
        await client.hset(key, mapping={"status": "failed", "error": error})
        await client.hdel(key, "registry_bearer")
        assert await _submit_again(client, request, "fourth") == (key, "failed")
        assert await client.hget(key, "registry_bearer") is None, "a finished job holds no secret"
    assert await client.xlen(ingest.STREAM) == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_a_job_that_finishes_during_a_retry_is_not_given_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from fakeredis.aioredis import FakeRedis

    client = FakeRedis(decode_responses=True)
    request = _document_request("example/brain")
    key, _ = await _submit_again(client, request, "first")
    pipeline = client.pipeline

    def finishing(**options: Any) -> Any:
        pipe = pipeline(**options)
        read = pipe.hmget

        async def finish_after_reading(*args: Any) -> Any:
            values = await read(*args)
            if await client.hget(key, "status") == "queued":
                await client.hset(key, "status", "completed")
                await client.hdel(key, "registry_bearer")
            return values

        monkeypatch.setattr(pipe, "hmget", finish_after_reading)
        return pipe

    monkeypatch.setattr(client, "pipeline", finishing)

    assert await _submit_again(client, request, "second") == (key, "completed")
    assert await client.hget(key, "registry_bearer") is None
    await client.aclose()


def test_a_job_whose_delegation_expired_runs_again_once_resubmitted(monkeypatch: pytest.MonkeyPatch) -> None:
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    request = _document_request("example.org/team/brain")

    def submit(token: str) -> tuple[str, str]:
        async def once() -> tuple[str, str]:
            async with fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as connection:
                return await _submit_again(connection, request, token)

        return asyncio.run(once())

    async def process(*_: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "completed"}

    monkeypatch.setattr(worker, "process_job", process)
    monkeypatch.setattr("vitruvio.server.auth.bind_repository", lambda *_: None)
    key, _ = submit(EXPIRED_TOKEN)
    consumer = worker.Worker(client)
    assert consumer.run_once() == 0
    assert json.loads(client.hget(key, "error") or "")["code"] == "CREDENTIAL_EXPIRED"
    client.hset(key, "attempts", consumer.max_attempts)

    assert submit("fresh") == (key, "queued")
    assert client.hget(key, "error") is None
    assert consumer.run_once() == 0
    assert client.hget(key, "status") == "completed"
    assert client.xlen(ingest.STREAM) == 0


def test_an_attempt_whose_token_ran_out_ends_as_one_that_can_be_submitted_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message, fields = _queue(client, _document_request("example.org/team/brain"), "renewed")
    client.hset(key, mapping={"registry_bearer": "short", "attempts": worker.Worker(client).max_attempts - 1})
    # The token is good when the attempt starts and spent when the registry refuses it.
    spent: list[str] = []
    monkeypatch.setattr("vitruvio.server.worker._expired", lambda raw: raw in spent)

    async def refused(*_: Any, **_kwargs: Any) -> dict[str, Any]:
        spent.append("short")
        client.hset(key, "registry_bearer", "fresh")
        raise VitruvioError("the registry refused the token")

    monkeypatch.setattr(worker, "process_job", refused)
    monkeypatch.setattr("vitruvio.server.auth.bind_repository", lambda *_: None)

    assert worker.Worker(client)._deliver(message, fields)
    assert json.loads(client.hget(key, "error") or "")["code"] == "CREDENTIAL_EXPIRED"


@pytest.fixture
def unsigned_draft(
    governed: tuple[Path, str, BrainService, Party], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, str, IngestionRequest]:
    """A published governed brain, and a server with no key, no agent and no way to use either."""
    registry, reference, source, party = governed
    source.auth_sign(party.public_key.fingerprint)
    source.push(reference, tag="v1", local=registry)
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a draft must not reach for a key")

    monkeypatch.setattr(BrainService, "auth_sign", refuse)
    monkeypatch.setattr("vitruvio.runtime.ops.authenticity.AgentSigner", refuse)

    async def document(_uri: str, _limit: int) -> bytes:
        return b"# New knowledge\nA distinct section.\n"

    monkeypatch.setattr(processing, "read_document", document)
    return registry, reference, _document_request(reference, actor="agent@example.org", publish="draft")


def test_a_draft_of_a_governed_brain_is_published_unsigned_and_can_be_pulled(
    unsigned_draft: tuple[Path, str, IngestionRequest], tmp_path: Path
) -> None:
    _, reference, request = unsigned_draft
    before = brain.resolve_remote(request.brain).digest
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message_id, fields = _queue(client, request, "draft")
    worker.Worker(client)._deliver(message_id, fields)
    state: dict[str, str] = client.hgetall(key)  # type: ignore[assignment]
    assert state["status"] == "completed", state
    result = json.loads(state["result"])
    assert result["authenticity"] == "unsigned"
    assert result["output"]["tag"] == "ingest-draft"
    assert brain.resolve_remote(request.brain).digest == before, "the source tag did not move"

    installed = brain.install(
        brain.make_service(tmp_path / "reader", BrainRef(repository=reference, tag="ingest-draft"), BrainConfig()),
        BrainRef(repository=reference, tag="ingest-draft"),
        result["output"]["digest"],
    )
    assert installed.authenticity["state"] == "unsigned"
    assert any("unsigned" in warning for warning in installed.warnings)


def test_a_copy_that_saw_the_signed_head_refuses_the_draft_and_a_new_one_takes_it(
    unsigned_draft: tuple[Path, str, IngestionRequest], tmp_path: Path
) -> None:
    registry, reference, request = unsigned_draft
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message_id, fields = _queue(client, request, "draft")
    worker.Worker(client)._deliver(message_id, fields)
    assert client.hget(key, "status") == "completed"

    def reader(name: str) -> BrainService:
        service = BrainService(resolve(brain=tmp_path / name, actor_id="reader@example.org", require_layout=False))
        service.init(write_config=False)
        return service

    held, fresh = reader("held"), reader("fresh")
    held.pull(reference, tag="v1", local=registry)
    with pytest.raises(VitruvioError, match="previously seen signed"):
        held.pull(reference, tag="ingest-draft", local=registry)
    assert fresh.pull(reference, tag="ingest-draft", local=registry)


@pytest.mark.parametrize("unsigned", ["warn", "refuse"])
def test_a_draft_whose_push_answer_was_lost_is_recovered_without_signing(
    unsigned: str, unsigned_draft: tuple[Path, str, IngestionRequest], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, request = unsigned_draft
    config = request.config.model_copy(update={"authenticity": {"unsigned": unsigned}})
    request = request.model_copy(update={"config": config})
    push = BrainService.push
    pushes: list[str] = []

    def lost(self: BrainService, *args: Any, **kwargs: Any) -> Any:
        pushes.append(kwargs["tag"])
        push(self, *args, **kwargs)
        raise SourceError("the answer was lost")

    monkeypatch.setattr(BrainService, "push", lost)
    client = fakeredis.FakeRedis(decode_responses=True)
    key, message_id, fields = _queue(client, request, "lost")
    worker.Worker(client)._deliver(message_id, fields)
    assert client.hget(key, "status") == "completed"
    assert pushes == ["ingest-lost"], "verified where it landed, not pushed again"
    assert json.loads(str(client.hget(key, "result")))["authenticity"] == "unsigned"


def test_signing_a_draft_is_refused_and_the_default_still_needs_a_key(
    unsigned_draft: tuple[Path, str, IngestionRequest],
) -> None:
    _, reference, request = unsigned_draft
    with pytest.raises(ValueError, match="never signed"):
        _document_request(reference, publish="draft", sign_with=["SHA256:x"])
    with pytest.raises(ConfigError, match="requires sign_with"):
        asyncio.run(
            processing.process_job(
                request.model_copy(update={"publish": "signed"}), "signed", lambda *_: None, lambda *_: None
            )
        )


def _resident(cache: query.QueryCache, name: str, size: int) -> query.CacheEntry:
    import tempfile
    from unittest.mock import Mock

    ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    ready.set_result(Mock())
    entry = query.CacheEntry(name, ready, tempfile.TemporaryDirectory(), size=size)
    cache._entries[name] = entry
    return entry


@pytest.mark.asyncio
async def test_the_cache_holds_its_byte_limit_and_still_keeps_a_brain_that_exceeds_it() -> None:
    cache = query.QueryCache(4, max_bytes=100)
    entries = {name: _resident(cache, name, size) for name, size in (("old", 60), ("used", 30), ("new", 30))}
    entries["used"].users = 1
    cache._evict()
    assert list(cache._entries) == ["used", "new"], "least recently used first, and only until it fits"
    huge = _resident(cache, "huge", 500)
    cache._evict()
    assert list(cache._entries) == ["used", "huge"], "a brain in use is never dropped"
    entries["used"].users = 0
    cache._evict()
    assert list(cache._entries) == ["huge"], "dropping it would only mean pulling it again for the next request"
    cache._entries["installing"] = query.CacheEntry("installing", asyncio.get_running_loop().create_future())
    cache._evict()
    assert "huge" in cache._entries, "a brain that is still installing may never arrive"
    assert huge.directory is not None
    assert Path(huge.directory.name).exists()
    cache.close()


@pytest.mark.asyncio
async def test_an_installed_brain_is_measured(published: tuple[Path, str, BrainService]) -> None:
    _, reference, _ = published
    cache = query.QueryCache()
    request = SearchRequest(brain=BrainRef(repository=reference, tag="v1"))
    async with cache.use(request):
        (entry,) = cache._entries.values()
        assert entry.directory is not None
        on_disk = sum(path.stat().st_size for path in Path(entry.directory.name).rglob("*") if path.is_file())
        assert entry.size == on_disk > 0
    cache.close()


@pytest.mark.parametrize("value", ["0", "-1", "2GiB"])
def test_a_cache_limit_that_is_not_a_number_is_refused(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_QUERY_CACHE_BYTES", value)
    with pytest.raises(ConfigError, match="positive whole number"):
        query._limit("VITRUVIO_SERVER_QUERY_CACHE_BYTES", 1)


@pytest.mark.asyncio
async def test_a_document_is_held_in_memory_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import tracemalloc

    from vitruvio.server.documents import read_document

    size = 32 * 1024 * 1024
    _resolver(monkeypatch, ["93.184.215.14"])

    async def respond(_transport: Any, _request: httpx.Request) -> httpx.Response:
        async def body() -> Any:
            for _ in range(size // 65536):
                yield bytes(65536)

        return httpx.Response(200, content=body())

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    tracemalloc.start()
    try:
        assert len(await read_document("https://files.example.org/a", size)) == size
        assert tracemalloc.get_traced_memory()[1] < size * 1.2
    finally:
        tracemalloc.stop()


@pytest.mark.asyncio
async def test_explain_reports_the_embedding_it_would_use(published: tuple[Path, str, BrainService]) -> None:
    _, reference, _ = published
    payload = {"brain": {"repository": reference, "tag": "v1"}, "text": "Original"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:
        explained = (await client.post("/v1/explain", json=payload)).json()
        searched = (await client.post("/v1/search", json=payload)).json()
    assert explained["data"]["embedding"] == searched["data"]["embedding"]
    assert explained["data"]["embedding"]["semantic"] is False
    assert any("Semantic ranking was not used" in warning for warning in explained["warnings"])


def test_only_consumers_that_hold_nothing_are_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    survivor = worker.Worker(client)
    for name in ("dead", "holding"):
        client.xgroup_createconsumer(ingest.STREAM, worker.GROUP, name)
    client.xadd(ingest.STREAM, {"job_id": "a"})
    client.xreadgroup(worker.GROUP, "holding", {ingest.STREAM: ">"})

    def names() -> set[str]:
        return {consumer["name"] for consumer in client.xinfo_consumers(ingest.STREAM, worker.GROUP)}

    survivor.sweep()
    assert {"dead", "holding"} <= names(), "neither has been silent for long"
    monkeypatch.setattr(worker, "DEAD_CONSUMER_MS", -1)
    survivor.sweep()
    assert "dead" not in names()
    assert "holding" in names()
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1


@pytest.mark.parametrize(
    ("work", "once", "code"),
    [("time.sleep(60)", False, 0), ("asyncio.run(asyncio.to_thread(busy))", False, 0), ("time.sleep(60)", True, 4)],
)
def test_a_terminated_worker_cleans_up_and_leaves_its_job_to_another(
    work: str, once: bool, code: int, tmp_path: Path
) -> None:
    """A real process and a real signal, against a Redis that speaks the protocol."""
    import signal
    import subprocess
    import sys

    from fakeredis import TcpFakeServer

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"redis://127.0.0.1:{server.server_address[1]}/0"
    script = (
        "import asyncio, pathlib, sys, tempfile, time\n"
        "from vitruvio.server import worker\n"
        "def busy():\n"
        "    for n in range(6000):\n"
        "        pathlib.Path(tempfile.gettempdir(), str(n)).touch(); time.sleep(0.01)\n"
        "def job(self, job_id, lease):\n"
        "    with tempfile.TemporaryDirectory():\n"
        f"        print('started', flush=True); {work}\n"
        "worker.Worker._run_job = job\n"
        "worker.Worker.make_room = lambda self: None\n"  # This server lacks INFO, and hangs up after an error.
        f"sys.exit(worker.main(once={once}))\n"
    )
    environment = {**__import__("os").environ, "VITRUVIO_SERVER_REDIS_URL": url, "TMPDIR": str(scratch)}
    client = worker.redis.from_url(url, decode_responses=True)
    client.xadd(ingest.STREAM, {"job_id": "a"})
    process = subprocess.Popen([sys.executable, "-c", script], env=environment, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == "started\n"
        assert list(scratch.iterdir())
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=8) == code
    finally:
        process.kill()
        process.wait()
        assert process.stdout is not None
        process.stdout.close()
    assert list(scratch.iterdir()) == []
    assert not client.exists(f"{worker.LEASE_PREFIX}a")
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1
    client.close()
    server.shutdown()
    server.server_close()


def test_a_worker_starts_and_waits_while_redis_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import OutOfMemoryError

    client = fakeredis.FakeRedis(decode_responses=True)
    worker.Worker(client)
    client.xadd(ingest.STREAM, {"job_id": "a"})

    def full(*_args: Any, **_options: Any) -> Any:
        raise OutOfMemoryError("command not allowed when used memory > 'maxmemory'")

    def waited(seconds: float) -> None:
        assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1
        raise KeyboardInterrupt

    monkeypatch.setattr(client, "xgroup_create", full)
    monkeypatch.setattr(worker.Lease, "acquire", full)
    monkeypatch.setattr(worker.time, "sleep", waited)
    with pytest.raises(KeyboardInterrupt):
        worker.Worker(client).run_forever()


@pytest.mark.parametrize(("used", "accepted"), [(700, True), (760, False)])
async def test_the_queue_leaves_the_workers_memory_to_finish(
    used: int, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.exceptions import OutOfMemoryError

    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    request = _document_request("example/brain")
    mib = 1024 * 1024

    async def info(_section: str) -> dict[str, int]:
        return {"used_memory": used * mib, "maxmemory": 1000 * mib}

    monkeypatch.setattr(client, "info", info)
    submit = ingest._enqueue(client, request, request.model_dump_json(), "key")
    if accepted:
        await submit
    else:
        with pytest.raises(OutOfMemoryError):
            await submit
    assert await client.exists(ingest.STREAM) == accepted
    await client.aclose()


def _reports(monkeypatch: pytest.MonkeyPatch, client: Any, limit: int) -> None:
    """Jobs whose request is small and whose report is large, on a Redis that has ``limit`` bytes for them."""

    async def job(request: Any, job_id: str, prepared: Any, progress: Any, **_kwargs: Any) -> dict[str, Any]:
        item = {"index": 0, "kind": "document", "ok": True, "data": {"blocks": "x" * 10_000}, "changed": True}
        result = {
            "job_id": job_id,
            "items": [item],
            "failed": 0,
            "output": {"digest": "sha256:1"},
            "status": "completed",
        }
        progress(0, item)
        prepared(result, "sha256:1")
        return result

    def info(_section: str) -> dict[str, int]:
        used = sum(len(v) for key in client.scan_iter(f"{ingest.JOB_PREFIX}*") for v in client.hgetall(key).values())
        return {"used_memory": used, "maxmemory": limit}

    monkeypatch.setattr(worker, "process_job", job)
    monkeypatch.setattr(client, "info", info)


async def test_old_reports_are_shortened_before_they_fill_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    api = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    _reports(monkeypatch, client, 100_000)
    request = _document_request("example/brain")
    jobs = []
    for _ in range(8):
        job_id, _status = await ingest._enqueue(api, request, request.model_dump_json(), None)
        jobs.append(job_id)
        assert await asyncio.to_thread(worker.Worker(client).run_once) == 0
    assert client.info("memory")["used_memory"] <= 50_000, "one copy of each report, and only the latest ones whole"
    monkeypatch.setattr(ingest.app.state, "redis", api, raising=False)
    oldest, newest = [(await ingest.status(job))["data"] for job in (jobs[0], jobs[-1])]
    assert oldest["status"] == "completed"
    assert oldest["result"]["output"] == {"digest": "sha256:1"}
    assert oldest["items"] == [{"index": 0, "kind": "document", "ok": True, "changed": True, "data_dropped": True}]
    assert newest["items"][0]["data"] == {"blocks": "x" * 10_000}
    await api.aclose()


def test_a_job_that_was_submitted_again_is_not_shortened() -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    key = f"{ingest.JOB_PREFIX}a"
    item = json.dumps({"index": 0, "ok": True, "data": {"blocks": 1}})
    for status, kept in (("queued", True), ("failed", False)):
        client.hset(key, mapping={"status": status, "item:0": item})
        worker.Worker(client)._shorten(key)
        assert ("data" in json.loads(str(client.hget(key, "item:0")))) is kept


def test_a_single_job_worker_says_its_job_is_unfinished_when_redis_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import OutOfMemoryError

    client = fakeredis.FakeRedis(decode_responses=True)
    request = _document_request("example/brain").model_dump_json()
    client.hset(f"{ingest.JOB_PREFIX}a", mapping={"status": "queued", "request": request})
    consumer = worker.Worker(client)
    client.xadd(ingest.STREAM, {"job_id": "a"})

    async def full(*_args: Any, **_kwargs: Any) -> Any:
        raise OutOfMemoryError("command not allowed when used memory > 'maxmemory'")

    monkeypatch.setattr(worker, "process_job", full)
    assert consumer.run_once() == worker.EXIT_PENDING
    assert client.hget(f"{ingest.JOB_PREFIX}a", "status") == "running", "a full Redis is not the job's failure"
    assert client.xpending(ingest.STREAM, worker.GROUP)["pending"] == 1


async def test_submissions_that_arrive_together_count_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import OutOfMemoryError

    client = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def info(_section: str) -> dict[str, int]:
        return {"used_memory": 700, "maxmemory": 1000}

    monkeypatch.setattr(client, "info", info)
    monkeypatch.setattr(ingest.app.state, "submitting", 40)
    await ingest._require_room(client)
    monkeypatch.setattr(ingest.app.state, "submitting", 80)
    with pytest.raises(OutOfMemoryError):
        await ingest._require_room(client)
    await client.aclose()


def test_a_running_job_stores_summaries_when_memory_is_short(monkeypatch: pytest.MonkeyPatch) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    key = f"{ingest.JOB_PREFIX}a"
    _reports(monkeypatch, client, 100_000)
    client.hset(key, mapping={"status": "queued", "request": _document_request("example/brain").model_dump_json()})
    monkeypatch.setattr(client, "info", lambda _section: {"used_memory": 80, "maxmemory": 100})
    consumer = worker.Worker(client)
    client.xadd(ingest.STREAM, {"job_id": "a"})
    assert consumer.run_once() == 0
    assert client.hget(key, "status") == "completed"
    assert json.loads(str(client.hget(key, "item:0")))["data_dropped"] is True
    assert "items" not in json.loads(str(client.hget(key, "result")))


@pytest.mark.parametrize("refusal", ["OutOfMemoryError", "ExecAbortError"])
def test_an_attempt_that_a_full_redis_ended_does_not_count(refusal: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    key = f"{ingest.JOB_PREFIX}a"
    client.hset(key, mapping={"status": "queued", "request": _document_request("example/brain").model_dump_json()})
    consumer = worker.Worker(client)
    client.xadd(ingest.STREAM, {"job_id": "a"})

    async def full(*_args: Any, **_kwargs: Any) -> Any:
        raise getattr(__import__("redis").exceptions, refusal)("OOM")

    monkeypatch.setattr(worker, "process_job", full)
    assert consumer.run_once() == worker.EXIT_PENDING
    assert client.hget(key, "status") == "running"
    assert not client.hexists(key, "attempts")


def test_the_reports_of_an_earlier_release_are_shortened_too(monkeypatch: pytest.MonkeyPatch) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    _reports(monkeypatch, client, 100_000)
    item = {"index": 0, "ok": True, "data": {"blocks": "x" * 10_000}}
    result = json.dumps({"items": [item], "failed": 0, "output": {"digest": "sha256:1"}})
    for number in range(4):
        fields: dict[Any, Any] = {"status": "completed", "updated_at": str(number), "item:0": json.dumps(item)}
        client.hset(f"{ingest.JOB_PREFIX}{number}", mapping={**fields, "prepared": result, "result": result})
    worker.Worker(client).make_room()
    assert client.info("memory")["used_memory"] <= 50_000
    for number in range(4):
        kept = json.loads(str(client.hget(f"{ingest.JOB_PREFIX}{number}", "result")))
        assert kept["output"] == {"digest": "sha256:1"}
        assert ("data" in kept["items"][0]) is (number == 3), "the newest keeps its report"


@pytest.mark.parametrize(("full", "scans"), [(False, 1), (True, 3)])
def test_only_one_worker_reads_every_finished_job(full: bool, scans: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from redis.exceptions import OutOfMemoryError

    client = fakeredis.FakeRedis(decode_responses=True)
    client.hset(f"{ingest.JOB_PREFIX}a", mapping={"status": "completed", "result": "{}"})
    monkeypatch.setattr(client, "info", lambda _section: {"used_memory": 80, "maxmemory": 100})
    scan = Mock(side_effect=client.scan_iter)
    monkeypatch.setattr(client, "scan_iter", scan)
    if full:
        monkeypatch.setattr(client, "set", Mock(side_effect=OutOfMemoryError("OOM")))
    for _ in range(3):
        worker.Worker(client).make_room()
    assert scan.call_count == scans, "and a full Redis never keeps one scanning"


def test_reports_an_earlier_release_leaves_later_are_found_within_the_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(client, "info", lambda _section: {"used_memory": 80, "maxmemory": 100})
    worker.Worker(client).make_room()
    assert 0 < client.ttl(worker.LISTED) <= 60 * 60

    # During a rolling upgrade a worker of the earlier release ends one more job, and does not list it.
    key = f"{ingest.JOB_PREFIX}a"
    item = json.dumps({"index": 0, "ok": True, "data": {"blocks": "x" * 100}})
    client.hset(key, mapping={"status": "completed", "result": "{}", "item:0": item})
    worker.Worker(client).make_room()
    assert client.hget(key, "item:0") == item

    client.pexpire(worker.LISTED, 1)
    time.sleep(0.01)
    worker.Worker(client).make_room()
    assert "blocks" not in str(client.hget(key, "item:0"))


def test_an_idle_worker_outlasts_its_own_wait() -> None:
    connection: Any = worker._connect().connection_pool.make_connection()
    timeout = connection.socket_timeout
    assert timeout is not None
    assert timeout > worker.POLL_SECONDS


def test_a_single_job_worker_retires_dead_consumers_too(monkeypatch: pytest.MonkeyPatch) -> None:
    client = fakeredis.FakeRedis(decode_responses=True)
    consumer = worker.Worker(client)
    client.xgroup_createconsumer(ingest.STREAM, worker.GROUP, "dead")
    monkeypatch.setattr(worker, "DEAD_CONSUMER_MS", -1)
    assert consumer.run_once() == worker.EXIT_IDLE
    assert client.xinfo_consumers(ingest.STREAM, worker.GROUP) == []


@pytest.mark.asyncio
async def test_a_full_queue_is_a_retryable_answer(
    published: tuple[Path, str, BrainService], monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.exceptions import OutOfMemoryError

    _, reference, _ = published

    async def full(*_args: Any, **_kwargs: Any) -> Any:
        raise OutOfMemoryError("command not allowed when used memory > 'maxmemory'")

    monkeypatch.setattr(ingest, "_enqueue", full)
    monkeypatch.setattr(ingest.app.state, "redis", None, raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ingest.app), base_url="http://test") as client:
        response = await client.post("/v1/ingestions", json=_submission(reference))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "QUEUE_UNAVAILABLE"
    assert response.json()["error"]["retryable"] is True


def test_a_search_request_from_an_older_client_asks_for_nothing_new() -> None:
    from vitruvio.server.models import SearchRequest

    brain = {"brain": {"repository": "example.org/team/brain", "tag": "v1"}}
    old = SearchRequest.model_validate({**brain, "text": "x", "include": ["media"]})
    assert (old.modalities, old.media_types, old.include) == (None, None, ["media"])
    for unknown in ({"include": ["people"]}, {"modalities": ["smell"]}, {"query_media": "sha256:0"}):
        with pytest.raises(ValueError, match=r"query_media|people|smell|Input should be|Extra"):
            SearchRequest.model_validate({**brain, **unknown})
