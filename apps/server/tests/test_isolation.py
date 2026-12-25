"""Exercise the hosted HTTP boundary and actual cache with a scoped registry double."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import httpx

from vitruvio.runtime.registry import delegated_bearer
from vitruvio.server import brain, query


async def test_two_private_repositories(monkeypatch, caplog):
    monkeypatch.delenv("VITRUVIO_SERVER_INSECURE_LOCAL", raising=False)
    monkeypatch.delenv("VITRUVIO_SERVER_LOCAL_REGISTRY", raising=False)
    monkeypatch.setenv("VITRUVIO_SERVER_AUTH_TOKEN", "gateway")
    monkeypatch.setenv("VITRUVIO_SERVER_ALLOWED_REGISTRIES", "registry.example")
    cache = query.QueryCache()
    monkeypatch.setattr(query, "cache", cache)
    a, b = "registry.example/alice/book", "registry.example/bob/book"
    grants = {a: "alice-secret", b: "bob-secret"}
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
                assert token not in response.text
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
        assert sorted(installs) == [a, b]
        assert delegated_bearer.get() is None
        assert "-secret" not in caplog.text
    finally:
        cache.close()
