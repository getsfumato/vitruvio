"""Delegated Basic/Bearer headers, wildcard hosts, and the opt-in public-registry guard."""

from __future__ import annotations

import base64
import logging
import socket
from typing import Any

import httpx
import pytest

from vitruvio.runtime.registry import delegated_bearer, delegated_scheme
from vitruvio.server import brain, query
from vitruvio.server.auth import parse_registry_authorization

GATEWAY = {"Authorization": "Bearer gateway"}
BASIC = "Basic " + base64.b64encode(b"robot:s3cret-value").decode()


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VITRUVIO_SERVER_INSECURE_LOCAL", raising=False)
    monkeypatch.delenv("VITRUVIO_SERVER_LOCAL_REGISTRY", raising=False)
    monkeypatch.delenv("VITRUVIO_SERVER_INSECURE", raising=False)
    monkeypatch.delenv("VITRUVIO_SERVER_ALLOW_DELEGATED_PUBLIC_REGISTRIES", raising=False)
    monkeypatch.setenv("VITRUVIO_SERVER_AUTH_TOKEN", "gateway")
    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", "v3q8RzUDyX7XuOeHQFO7rP0s0nELB2yGTvoy0A3bgAo=")
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "registry.example")


def _public_dns(monkeypatch: pytest.MonkeyPatch, address: str = "93.184.215.14") -> None:
    def resolve(host: str, port: int, **_kwargs: Any) -> list[Any]:
        return [(0, 0, 0, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Bearer tok_en", ("Bearer", "tok_en")),
        (BASIC, ("Basic", BASIC.split(" ", 1)[1])),
    ],
)
def test_bearer_and_basic_headers_are_accepted(raw: str, expected: tuple[str, str]) -> None:
    assert parse_registry_authorization(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "Bearer ",
        "Basic ",
        "Basic not-base64",
        "Basic " + base64.b64encode(b"nocolon").decode(),
        "Basic " + base64.b64encode(b":password").decode(),
        "Digest abc",
        "Bearer tok en",
        "bearer token",
    ],
)
def test_malformed_and_unsupported_headers_are_rejected(raw: str) -> None:
    assert parse_registry_authorization(raw) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["Bearer source-secret", BASIC])
async def test_source_and_output_headers_accept_bearer_and_basic(
    header: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    observed: dict[str, str] = {}

    def resolve_private(request: Any) -> Any:
        binding = delegated_bearer.get()
        assert binding
        observed["scheme"] = delegated_scheme.get()
        observed["secret"] = binding[1].reveal()
        raise brain.DestinationRefusedError("stop")

    monkeypatch.setattr(query.cache, "_resolve", resolve_private)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:
        response = await client.post(
            "/v1/brain/state",
            json={"brain": {"repository": "registry.example/alice/book", "tag": "v1"}},
            headers={**GATEWAY, "X-Registry-Authorization": header},
        )
    secret = header.split(" ", 1)[1]
    assert response.status_code == 403
    assert secret not in response.text
    assert secret not in caplog.text
    assert observed["secret"] == secret
    assert observed["scheme"] == header.split(" ", 1)[0]


@pytest.mark.asyncio
async def test_an_output_header_accepts_basic(monkeypatch: pytest.MonkeyPatch) -> None:
    import fakeredis.aioredis

    from vitruvio.server import ingest

    monkeypatch.setattr(ingest.app.state, "redis", fakeredis.aioredis.FakeRedis(decode_responses=True), raising=False)

    async def no_validate(*_args: Any, **_kwargs: Any) -> None:
        return None

    service = type("Service", (), {"session": type("Session", (), {"close": staticmethod(lambda: None)})()})()
    monkeypatch.setattr(ingest, "make_service", lambda *_args, **_kwargs: service)
    body = {
        "brain": {"repository": "registry.example/alice/book", "tag": "v1"},
        "output": {"repository": "registry.example/drafts/alice"},
        "config": {"actor": {"id": "writer@example.org"}},
        "assisted_by": [],
        "items": [
            {
                "kind": "document",
                "uri": "https://example.org/a",
                "origin": "test:new",
                "media_type": "text/markdown",
            }
        ],
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ingest.app), base_url="http://test") as client:
        response = await client.post(
            "/v1/ingestions",
            json=body,
            headers={
                **GATEWAY,
                "X-Registry-Authorization": BASIC,
                "X-Registry-Output-Authorization": BASIC,
            },
        )
    assert response.status_code == 202, response.text
    assert "s3cret-value" not in response.text
    job_id = response.json()["data"]["job_id"]
    stored = await ingest.app.state.redis.hgetall(f"{ingest.JOB_PREFIX}{job_id}")
    from vitruvio.server.job_secrets import reveal

    assert stored["registry_scheme"] == "Basic"
    assert stored["output_scheme"] == "Basic"
    assert reveal(stored["registry_bearer"]) == BASIC.split(" ", 1)[1]
    assert reveal(stored["output_bearer"]) == BASIC.split(" ", 1)[1]
    assert BASIC.split(" ", 1)[1] not in stored["registry_bearer"]


@pytest.mark.asyncio
async def test_an_invalid_registry_header_is_rejected_without_echoing_it(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    leaked = "super-secret-token-value"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:
        response = await client.post(
            "/v1/brain/state",
            json={"brain": {"repository": "registry.example/alice/book", "tag": "v1"}},
            headers={**GATEWAY, "X-Registry-Authorization": f"Digest {leaked}"},
        )
    assert response.status_code == 400
    assert leaked not in response.text
    assert leaked not in caplog.text


def test_exact_hosts_still_match_without_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "GHCR.io, registry.example:5000")
    brain.require_approved_registry("ghcr.io/team/brain")
    brain.require_approved_registry("registry.example:5000/team/brain")


@pytest.mark.parametrize(
    ("host", "pattern", "matches"),
    [
        ("123.dkr.ecr.us-east-1.amazonaws.com", "*.dkr.ecr.*.amazonaws.com", True),
        ("123.dkr.ecr.us-east-1.amazonaws.com", "*.dkr.ecr.us-west-2.amazonaws.com", False),
        ("team.ghcr.io", "*.ghcr.io", True),
        ("ghcr.io", "*.ghcr.io", False),
        ("a.b.ghcr.io", "*.ghcr.io", False),
        ("evil-ghcr.io", "*.ghcr.io", False),
        ("harbor.example:5000", "*.example:5000", True),
        ("harbor.example:5000", "*.example", False),
    ],
)
def test_wildcard_patterns_match_only_the_intended_hosts(host: str, pattern: str, matches: bool) -> None:
    assert brain.host_matches_pattern(host, pattern) is matches


def test_a_wildcard_host_is_refused_when_it_resolves_privately(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "*.harbor.example")
    _public_dns(monkeypatch, "10.0.0.8")
    with pytest.raises(brain.DestinationRefusedError, match="public address") as caught:
        brain.require_approved_registry("team.harbor.example/org/brain")
    assert "10.0.0.8" not in str(caught.value)


def test_a_wildcard_host_requires_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "*.harbor.example")
    monkeypatch.setenv("VITRUVIO_SERVER_INSECURE", "1")
    _public_dns(monkeypatch)
    with pytest.raises(brain.DestinationRefusedError, match="HTTPS"):
        brain.require_approved_registry("team.harbor.example/org/brain")


def test_delegated_public_registries_are_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.kernel import Secret
    from vitruvio.server.auth import credential

    _public_dns(monkeypatch)
    token = credential.set(Secret("caller", "test"))
    try:
        with pytest.raises(brain.DestinationRefusedError):
            brain.require_approved_registry("harbor.customer.example/org/brain")
    finally:
        credential.reset(token)


def test_delegated_public_registries_need_a_request_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOW_DELEGATED_PUBLIC_REGISTRIES", "1")
    _public_dns(monkeypatch)
    with pytest.raises(brain.DestinationRefusedError):
        brain.require_approved_registry("harbor.customer.example/org/brain")


def test_a_delegated_public_registry_is_accepted_with_a_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.kernel import Secret
    from vitruvio.runtime.registry_guard import host_is_guarded
    from vitruvio.server.auth import credential

    monkeypatch.setenv("VITRUVIO_SERVER_ALLOW_DELEGATED_PUBLIC_REGISTRIES", "1")
    monkeypatch.setenv("VITRUVIO_REGISTRY_USERNAME", "ambient")
    monkeypatch.setenv("VITRUVIO_REGISTRY_TOKEN", "ambient-secret")
    _public_dns(monkeypatch)
    token = credential.set(Secret("caller", "test"))
    try:
        brain.require_approved_registry("harbor.customer.example/org/brain")
        assert host_is_guarded("harbor.customer.example")
    finally:
        credential.reset(token)


@pytest.mark.parametrize(
    "url",
    [
        "http://harbor.example/token",
        "https://127.0.0.1/token",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/token",
    ],
)
def test_unsafe_realms_and_redirects_are_refused(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.runtime.registry_guard import RegistryDestinationError, require_public_https_url

    _public_dns(monkeypatch, "10.1.2.3")
    with pytest.raises(RegistryDestinationError):
        require_public_https_url(url)


def test_a_basic_credential_that_looks_like_a_jwt_is_not_treated_as_expired() -> None:
    from vitruvio.server import worker

    expired = "a.eyJleHAiOjB9.b"
    assert worker._delegation_expired({"registry_bearer": expired, "registry_scheme": "Bearer"})
    assert not worker._delegation_expired({"registry_bearer": expired, "registry_scheme": "Basic"})


def test_a_basic_job_keeps_its_scheme_across_a_retry_and_drops_secrets_when_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fakeredis

    from vitruvio.kernel import SourceError
    from vitruvio.server import ingest, worker
    from vitruvio.server.job_secrets import reveal, seal

    client = fakeredis.FakeRedis(decode_responses=True)
    request = {
        "brain": {"repository": "registry.example/alice/book", "tag": "v1"},
        "output": {"repository": "registry.example/drafts/alice"},
        "config": {"actor": {"id": "writer@example.org"}},
        "assisted_by": [],
        "items": [
            {
                "kind": "document",
                "uri": "https://example.org/a",
                "origin": "test:new",
                "media_type": "text/markdown",
            }
        ],
    }
    key = f"{ingest.JOB_PREFIX}basic-job"
    client.hset(
        key,
        mapping={
            "id": "basic-job",
            "status": "queued",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "request": __import__("json").dumps(request),
            "registry_bearer": seal(base64.b64encode(b"source:secret").decode()),
            "registry_scheme": "Basic",
            "output_bearer": seal(base64.b64encode(b"output:secret").decode()),
            "output_scheme": "Basic",
        },
    )
    client.xadd(ingest.STREAM, {"job_id": "basic-job"})
    consumer = worker.Worker(client)
    attempts = {"n": 0}
    source_secret = base64.b64encode(b"source:secret").decode()
    output_secret = base64.b64encode(b"output:secret").decode()
    client.hset(key, mapping={"registry_bearer": seal(source_secret), "output_bearer": seal(output_secret)})

    async def flaky(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        from vitruvio.runtime.registry import delegated_bearer, delegated_scheme
        from vitruvio.server.auth import output_credential_scheme, publishing

        attempts["n"] += 1
        binding = delegated_bearer.get()
        assert binding is not None
        assert delegated_scheme.get() == "Basic"
        assert binding[1].reveal() == source_secret
        with publishing("registry.example/drafts/alice"):
            published = delegated_bearer.get()
            assert published is not None
            assert delegated_scheme.get() == "Basic"
            assert output_credential_scheme.get() == "Basic"
            assert published[1].reveal() == output_secret
        if attempts["n"] == 1:
            raise SourceError("the registry is unreachable")
        return {"status": "completed", "items": []}

    monkeypatch.setattr(worker, "process_job", flaky)
    batches: Any = client.xreadgroup(worker.GROUP, consumer.name, {ingest.STREAM: ">"})
    message_id, fields = batches[0][1][0]
    consumer._deliver(message_id, fields)
    held = client.hgetall(key)
    assert held["status"] == "running"
    assert held["registry_scheme"] == "Basic"
    assert held["output_scheme"] == "Basic"
    stored = held["registry_bearer"]
    assert isinstance(stored, str)
    assert reveal(stored) == base64.b64encode(b"source:secret").decode()

    pending = client.xpending_range(ingest.STREAM, worker.GROUP, "-", "+", 1)[0]["message_id"]
    retry = client.xrange(ingest.STREAM, pending, pending)
    assert retry
    assert retry[0][1] is not None
    # The first delivery stays pending after a retryable failure; claim it again as the same worker would later.
    consumer._deliver(str(retry[0][0]), {str(name): str(value) for name, value in retry[0][1].items()})
    finished = client.hgetall(key)
    assert finished["status"] == "completed"
    assert not {"registry_bearer", "output_bearer", "registry_scheme", "output_scheme"} & set(finished)


def test_hosted_ingest_refuses_to_start_without_a_dedicated_job_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.server.job_secrets import validate_job_credential_key

    monkeypatch.delenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", raising=False)
    monkeypatch.setenv("VITRUVIO_SERVER_AUTH_TOKEN", "gateway")
    with pytest.raises(RuntimeError, match="JOB_CREDENTIAL_KEY"):
        validate_job_credential_key()


def test_a_weak_job_credential_key_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.server.job_secrets import validate_job_credential_key

    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", "short")
    with pytest.raises(RuntimeError, match="Fernet key"):
        validate_job_credential_key()


def test_a_previous_job_key_still_decrypts_during_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.server.job_secrets import reveal, seal

    old = "v3q8RzUDyX7XuOeHQFO7rP0s0nELB2yGTvoy0A3bgAo="
    new = "MqR8wTMjBqx3qLDytIOXrV9nDyNHOTFz5pXjFvkzOhM="
    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", old)
    sealed = seal("robot-secret")
    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", new)
    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY_PREVIOUS", old)
    assert reveal(sealed) == "robot-secret"


def test_compose_gives_ingest_and_worker_the_same_job_credential_key() -> None:
    from pathlib import Path

    text = Path(__file__).resolve().parents[1].joinpath("compose.yaml").read_text(encoding="utf-8")
    assert text.count("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY:") >= 2
    worker = text.split("worker:", 1)[1]
    assert "VITRUVIO_SERVER_JOB_CREDENTIAL_KEY:" in worker
    assert "VITRUVIO_SERVER_AUTH_TOKEN:" not in worker.split("environment:", 1)[1].split("command:", 1)[0]
    shared = text.split("x-env:", 1)[1].split("x-server:", 1)[0]
    assert "VITRUVIO_SERVER_ALLOW_DELEGATED_PUBLIC_REGISTRIES:" in shared
    assert "environment: { <<: *env, SSH_AUTH_SOCK:" not in worker
    assert "SSH_AUTH_SOCK: /ssh-agent" in worker


def test_an_undecryptable_job_fails_without_crashing_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    import fakeredis

    from vitruvio.server import ingest, worker
    from vitruvio.server.job_secrets import seal

    client = fakeredis.FakeRedis(decode_responses=True)
    key = f"{ingest.JOB_PREFIX}bad-key"
    client.hset(
        key,
        mapping={
            "id": "bad-key",
            "status": "queued",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "request": "{}",
            "registry_bearer": seal("secret"),
            "registry_scheme": "Bearer",
        },
    )
    client.xadd(ingest.STREAM, {"job_id": "bad-key"})
    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", "MqR8wTMjBqx3qLDytIOXrV9nDyNHOTFz5pXjFvkzOhM=")
    consumer = worker.Worker(client)
    batches: Any = client.xreadgroup(worker.GROUP, consumer.name, {ingest.STREAM: ">"})
    message_id, fields = batches[0][1][0]
    assert consumer._deliver(message_id, fields)
    finished = client.hgetall(key)
    assert finished["status"] == "failed"
    assert "secret" not in finished.get("error", "")
    assert "registry_bearer" not in finished
