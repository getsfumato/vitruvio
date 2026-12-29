"""Public-registry destination checks, DNS pinning, and delegated Basic clients."""

from __future__ import annotations

import base64
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from vitruvio.kernel import CredentialError, Secret
from vitruvio.runtime.registry import delegated_bearer, delegated_client, delegated_scheme
from vitruvio.runtime.registry_guard import (
    RegistryDestinationError,
    connect_pinned,
    is_public_address,
    public_addresses,
    require_public_https_url,
)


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
        "::1",
        "fc00::1",
        "fe80::1",
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::",
    ],
)
def test_an_internal_address_is_not_public(address: str) -> None:
    assert not is_public_address(address)


def test_a_public_address_is_accepted() -> None:
    assert is_public_address("93.184.215.14")
    assert is_public_address("2606:2800:21f:cb07:6820:80da:af6b:8b2c")


def test_a_name_that_resolves_to_a_private_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(host: str, port: int, **_kwargs: Any) -> list[Any]:
        return [(0, 0, 0, "", ("10.0.0.7", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(RegistryDestinationError, match="public address") as caught:
        public_addresses("harbor.example", 443)
    assert "10.0.0.7" not in str(caught.value)


def test_an_ip_literal_and_plain_http_are_refused() -> None:
    with pytest.raises(RegistryDestinationError):
        require_public_https_url("https://127.0.0.1/v2/")
    with pytest.raises(RegistryDestinationError):
        require_public_https_url("http://harbor.example/v2/")
    with pytest.raises(RegistryDestinationError):
        public_addresses("localhost", 443)


def test_connect_uses_the_address_that_was_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    lookups = {"n": 0}

    def resolve(host: str, port: int, **_kwargs: Any) -> list[Any]:
        lookups["n"] += 1
        address = "93.184.215.14" if lookups["n"] == 1 else "127.0.0.1"
        return [(0, 0, 0, "", (address, port))]

    seen: list[tuple[str, int]] = []

    def connect(address: tuple[str, int], *_args: Any, **_kwargs: Any) -> str:
        seen.append(address)
        return "sock"

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr("urllib3.util.connection.create_connection", connect)

    class Connection:
        host = "harbor.example"
        port = 443
        timeout = 1
        source_address = None
        socket_options = None

    assert connect_pinned(Connection()) == "sock"
    assert seen == [("93.184.215.14", 443)]
    assert lookups["n"] == 1


def test_a_delegated_basic_client_sends_basic_and_hides_the_secret() -> None:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    payload = base64.b64encode(b"AWS:ecr-secret").decode()
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host = f"127.0.0.1:{server.server_address[1]}"
        reference = f"{host}/team/brain"
        scope = delegated_bearer.set((reference, Secret(payload, "test")))
        scheme = delegated_scheme.set("Basic")
        try:
            client = delegated_client(reference, insecure=True)
            response = client.registry.do_request(f"http://{host}/v2/", "GET")
            assert response.status_code == 200
        finally:
            delegated_scheme.reset(scheme)
            delegated_bearer.reset(scope)
            server.shutdown()
    assert seen == [f"Basic {payload}"]


def test_a_guarded_client_refuses_http_and_a_private_realm(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(host: str, port: int, **_kwargs: Any) -> list[Any]:
        address = "10.0.0.9" if host == "metadata.internal" else "93.184.215.14"
        return [(0, 0, 0, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    reference = "harbor.example/team/brain"
    scope = delegated_bearer.set((reference, Secret("token", "test")))
    try:
        client = delegated_client(reference, insecure=False)
        client.registry.ssrf = True
        with pytest.raises(RegistryDestinationError):
            client.registry.session.get("http://harbor.example/v2/")
        with pytest.raises(RegistryDestinationError):
            client.registry.auth.session.get("https://metadata.internal/token")
        with pytest.raises(RegistryDestinationError):
            client.registry.session.get("https://127.0.0.1/v2/")
    finally:
        delegated_bearer.reset(scope)


@pytest.mark.parametrize(
    ("scheme", "secret", "expected"),
    [
        ("Bearer", "bearer-secret", "Bearer bearer-secret"),
        ("Basic", base64.b64encode(b"robot:pw").decode(), "Basic " + base64.b64encode(b"robot:pw").decode()),
    ],
)
def test_a_cross_host_upload_location_does_not_receive_the_delegated_credential(
    scheme: str, secret: str, expected: str
) -> None:
    other_seen: list[str | None] = []
    registry_seen: list[str | None] = []

    class Other(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_PUT(self) -> None:
            other_seen.append(self.headers.get("Authorization"))
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

    class RegistryHandler(BaseHTTPRequestHandler):
        other_port = 0

        def log_message(self, *_args: Any) -> None:
            pass

        def do_POST(self) -> None:
            registry_seen.append(self.headers.get("Authorization"))
            self.send_response(202)
            self.send_header("Location", f"http://127.0.0.1:{self.other_port}/upload/abc")
            self.send_header("Content-Length", "0")
            self.end_headers()

    other = ThreadingHTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    RegistryHandler.other_port = other.server_address[1]
    registry = ThreadingHTTPServer(("127.0.0.1", 0), RegistryHandler)
    threading.Thread(target=registry.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{registry.server_address[1]}"
    reference = f"{host}/team/brain"
    scope = delegated_bearer.set((reference, Secret(secret, "test")))
    scheme_scope = delegated_scheme.set(scheme)
    try:
        client = delegated_client(reference, insecure=True)
        started = client.registry.do_request(f"http://{host}/v2/team/brain/blobs/uploads/", "POST")
        client.registry.do_request(started.headers["Location"], "PUT", data=b"x")
        client.registry.session.close()
    finally:
        delegated_scheme.reset(scheme_scope)
        delegated_bearer.reset(scope)
        registry.shutdown()
        registry.server_close()
        other.shutdown()
        other.server_close()
    assert registry_seen == [expected]
    assert other_seen == [None]


@pytest.mark.parametrize("scheme", ["Bearer", "Basic"])
def test_an_https_to_http_downgrade_does_not_receive_the_delegated_credential(scheme: str) -> None:
    import requests

    from vitruvio.runtime.registry import _scope_delegated_authorization

    secret = "bearer-secret" if scheme == "Bearer" else base64.b64encode(b"robot:pw").decode()
    reference = "registry.example/team/brain"
    scope = delegated_bearer.set((reference, Secret(secret, "test")))
    scheme_scope = delegated_scheme.set(scheme)
    try:
        client = delegated_client(reference, insecure=False)
        for url in ("http://registry.example/down", "http://registry.example/upload"):
            request = requests.Request("GET", url).prepare()
            request.headers["Authorization"] = client.registry.delegated_authorization
            _scope_delegated_authorization(request, client.registry)
            assert "Authorization" not in request.headers
        kept = requests.Request("GET", "https://registry.example/v2/").prepare()
        _scope_delegated_authorization(kept, client.registry)
        assert kept.headers["Authorization"] == client.registry.delegated_authorization
    finally:
        delegated_scheme.reset(scheme_scope)
        delegated_bearer.reset(scope)


@pytest.mark.parametrize(
    "host",
    ["Registry.Example", "registry.example.", "bücher.example"],
)
def test_a_normalized_registry_host_still_receives_its_credential(host: str) -> None:
    import requests

    from vitruvio.runtime.registry import _canonical_host, _scope_delegated_authorization

    reference = f"{host}/team/brain"
    scope = delegated_bearer.set((reference, Secret("token", "test")))
    try:
        client = delegated_client(reference, insecure=False)
        ascii_host = _canonical_host(host)
        request = requests.Request("GET", f"https://{ascii_host}/v2/").prepare()
        _scope_delegated_authorization(request, client.registry)
        assert request.headers["Authorization"] == "Bearer token"
    finally:
        delegated_bearer.reset(scope)


def test_a_malformed_delegated_basic_secret_is_refused_without_echoing_it() -> None:
    secret = "not-valid-base64!!!"
    reference = "registry.example/team/brain"
    scope = delegated_bearer.set((reference, Secret(secret, "test")))
    scheme = delegated_scheme.set("Basic")
    try:
        with pytest.raises(CredentialError) as caught:
            delegated_client(reference, insecure=False)
        assert secret not in str(caught.value)
        assert secret not in (caught.value.hint or "")
    finally:
        delegated_scheme.reset(scheme)
        delegated_bearer.reset(scope)
