"""Exercise the hosted HTTP boundary and actual cache with a scoped registry double."""

import asyncio
import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx

from vitruvio.runtime.registry import delegated_bearer
from vitruvio.server import brain, query


async def test_two_private_repositories(monkeypatch, caplog):  # noqa: PLR0915
    monkeypatch.delenv("VITRUVIO_SERVER_INSECURE_LOCAL", raising=False)
    monkeypatch.delenv("VITRUVIO_SERVER_LOCAL_REGISTRY", raising=False)
    monkeypatch.setenv("VITRUVIO_SERVER_AUTH_TOKEN", "gateway")
    monkeypatch.setenv("VITRUVIO_SERVER_JOB_CREDENTIAL_KEY", "v3q8RzUDyX7XuOeHQFO7rP0s0nELB2yGTvoy0A3bgAo=")
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "registry.example")
    caplog.set_level(logging.DEBUG)
    entered, resume = threading.Event(), threading.Event()
    cache = query.QueryCache()
    monkeypatch.setattr(query, "cache", cache)
    a, b = "registry.example/alice/book", "registry.example/bob/book"
    grants = {a: "alice-secret", b: "bob-secret"}
    c = "registry.example/carol/book"
    grants[c] = "carol-secret"
    secrets = (*grants.values(), "rotated-secret", "Bearer gateway")
    installs = []

    def authorize(repository):
        binding = delegated_bearer.get()
        assert binding
        assert binding[0] == repository
        if binding[1].reveal() != grants.get(repository):
            raise brain.DestinationRefusedError("private repository")

    def resolve(request):
        authorize(request.brain.repository)
        return SimpleNamespace(digest="sha256:" + "a" * 64, signatures=list)

    def install(service, ref, digest):
        if ref.repository == c:
            entered.set()
            assert resume.wait(10)
        authorize(ref.repository)
        installs.append(ref.repository)
        service.state.return_value = {"repository": ref.repository}
        return SimpleNamespace(service=service, governed=False, warnings=[], metadata=dict)

    monkeypatch.setattr(cache, "_resolve", resolve)
    monkeypatch.setattr(query, "make_service", Mock(side_effect=lambda *_: Mock()))
    monkeypatch.setattr(query, "install", install)
    monkeypatch.setattr(query, "select_query_model", Mock())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=query.app), base_url="http://test") as client:

            async def read(repository, token, status):
                response = await client.post(
                    "/v1/brain/state",
                    json={"brain": {"repository": repository, "tag": "v1"}},
                    headers={"Authorization": "Bearer gateway", "X-Registry-Authorization": "Bearer " + token},
                )
                assert response.status_code == status, response.text
                assert all(secret not in response.text for secret in secrets)
                if status == 200:
                    assert response.json()["data"]["state"]["repository"] == repository

            for _ in range(2):
                await asyncio.gather(
                    read(a, grants[a], 200), read(b, grants[b], 200), read(a, grants[b], 403), read(b, grants[a], 403)
                )
            grants[a] = "rotated-secret"
            await asyncio.gather(read(a, "alice-secret", 403), read(a, grants[a], 200))
            del grants[b]
            await read(b, "bob-secret", 403)
            inflight = asyncio.create_task(read(c, grants[c], 403))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                del grants[c]
            finally:
                resume.set()
            await inflight
            await read(c, "carol-secret", 403)
            grants[c] = "rotated-secret"
            await read(c, grants[c], 200)
        assert sorted(installs) == [a, b, c]
        assert delegated_bearer.get() is None
        assert all(secret not in caplog.text for secret in secrets)
    finally:
        cache.close()
