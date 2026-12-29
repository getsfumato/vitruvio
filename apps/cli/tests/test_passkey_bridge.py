"""Loopback assertions use a synthetic browser and real encrypted replies."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from vitruvio.cli import passkey_bridge as bridge
from vitruvio.kernel import CredentialError
from vitruvio.runtime.passkeys import encode

ORIGIN = "https://example.test"


def test_only_the_expected_origin_and_encrypted_single_use_reply_are_accepted():
    ticket = uuid4()
    with bridge.Receiver(ORIGIN, ticket) as server, ThreadPoolExecutor(1) as pool:
        parts = urlsplit(server.url())
        assert not parts.query
        fragment = parse_qs(parts.fragment)
        assert fragment["ticket"] == [str(ticket)]
        recipient = serialization.load_der_public_key(bridge.decode(fragment["recipient"][0]))
        assert isinstance(recipient, rsa.RSAPublicKey)
        secret = os.urandom(32)
        state = fragment["state"][0]
        credential = "YWJj"
        label = bridge.recipient_label(state, str(ticket), credential)
        ciphertext = recipient.encrypt(
            secret, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label)
        )
        payload = {"credential": credential, "state": state, "ciphertext": encode(ciphertext)}
        reply = pool.submit(server.wait, 10)

        def request(origin=ORIGIN, method="POST", **override):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request(
                    method,
                    "/unlock",
                    json.dumps({**payload, **override}),
                    {"Origin": origin, "Content-Type": "application/json"},
                )
                return conn.getresponse().status
            finally:
                conn.close()

        assert request(origin="https://other.example.test") == 403
        assert request(method="OPTIONS") == 204
        assert request(state="unrelated") == 400
        assert request(credential="ZGVm") == 400
        assert request(ciphertext=encode(secret)) == 400
        assert request() == 204
        assert reply.result() == (credential, bytearray(secret))
        with pytest.raises(ValueError, match="invalid or repeated"):
            server.accept_reply(payload)


@pytest.mark.parametrize("origin", ["http://example.test", "https://user@example.test", "https://example.test/bad"])
def test_untrusted_origins_are_rejected_before_binding(origin):
    with pytest.raises(CredentialError):
        bridge.Receiver(origin, uuid4())


def test_device_enrollment_and_each_signing_window_need_browser_verification(tmp_path, monkeypatch):
    from vitruvio.cli.commands import empireo
    from vitruvio.cli.passkey_flow import Flow
    from vitruvio.runtime import passkeys

    monkeypatch.setattr(passkeys, "config_home", lambda: tmp_path)
    monkeypatch.setattr(
        empireo, "_inbox", lambda host: (ORIGIN + "/api/signing-requests", "token", "registry.example.test")
    )
    deliveries = []
    secret = os.urandom(32)
    verified = True
    tickets: list[str] = []

    def receive(origin, ticket):
        assert origin == ORIGIN
        assert str(ticket) == tickets[-1]
        deliveries.append(bytearray(secret))
        return "YWJj", deliveries[-1]

    def api(url, *, token, method, payload):
        assert url.startswith(ORIGIN + "/api/cli/passkeys/")
        assert token == "token"
        assert method == "POST"
        assert encode(secret) not in json.dumps(payload)
        if url.endswith("/start"):
            tickets.append(str(uuid4()))
            return {"ticket": tickets[-1]}
        if url.endswith("/result"):
            return {"credential": "YWJj", "verified": verified}
        assert url.endswith("/bind")
        assert payload["record_digest"] == "enroll"
        return {}

    monkeypatch.setattr(bridge, "receive", receive)
    monkeypatch.setattr(empireo, "_call", api)
    flow = Flow("example.test")
    with passkeys.generate() as signer:
        key = flow.enroll(signer).fingerprint
    for _ in range(2):
        with flow.open(key, "sign", snapshot="sha256:" + "a" * 64) as (signer, _ticket):
            assert signer.public_key.fingerprint == key
    verified = False
    with pytest.raises(CredentialError), flow.open(key, "recover"):
        pytest.fail("unverified ceremony accepted")
    assert len(set(tickets)) == 4
    assert len(deliveries) == 4
    assert not any(any(value) for value in deliveries)


@pytest.mark.parametrize("existing", [False, True])
def test_unacknowledged_registration_never_enters_unlock_options(tmp_path, monkeypatch, existing, capsys):
    from vitruvio.cli.commands import empireo
    from vitruvio.cli.passkey_flow import Flow
    from vitruvio.runtime import passkeys

    monkeypatch.setattr(passkeys, "config_home", lambda: tmp_path)
    monkeypatch.setattr(
        empireo, "_inbox", lambda host: (ORIGIN + "/api/signing-requests", "token", "registry.example.test")
    )
    flow = Flow("example.test")
    ticket = uuid4()
    monkeypatch.setattr(flow, "ceremony", lambda payload: (str(ticket), "YWJj", bytearray(os.urandom(32))))
    posts = []

    def refused(path, payload):
        posts.append((path, payload))
        raise CredentialError("no response")

    monkeypatch.setattr(flow, "post", refused)
    with passkeys.generate() as signer:
        key = signer.public_key.fingerprint
        if existing:
            signer.wrap(ORIGIN, "ZGVm", encode(os.urandom(32)), bytearray(os.urandom(32)))
        with pytest.raises(CredentialError, match="Confirmation unknown"):
            flow.enroll(signer)
    assert len(passkeys.entries(key, ORIGIN)) == int(existing)
    with pytest.raises(CredentialError):
        flow.resume(ticket)
    monkeypatch.setattr(flow, "post", lambda path, payload: posts.append((path, payload)))
    from vitruvio.cli.main import main

    monkeypatch.setattr(Flow, "post", lambda self, path, payload: posts.append((path, payload)))
    assert main(["--json", "auth", "passkey", "resume", str(ticket), "--host", "Example.test:443"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data == {"fingerprint": key, "public_key": signer.public_key.authorized_key}
    assert posts[0] == posts[1] == posts[2]
    assert len(passkeys.entries(key, ORIGIN)) == int(existing) + 1


def test_confirmation_timeout_reports_the_persisted_digest_and_reuses_the_receipt(tmp_path, monkeypatch):
    from vitruvio.cli.commands import empireo
    from vitruvio.cli.passkey_flow import Flow
    from vitruvio.runtime import passkeys

    monkeypatch.setattr(passkeys, "config_home", lambda: tmp_path)
    monkeypatch.setattr(
        empireo, "_inbox", lambda host: (ORIGIN + "/api/signing-requests", "token", "registry.example.test")
    )
    flow = Flow("example.test")
    ticket = uuid4()
    digest = "sha256:" + "a" * 64
    payload = {"record_digest": digest, "proof": "signed-receipt"}
    attempts = []

    def send(path, body):
        attempts.append((path, body))
        if len(attempts) == 1:
            raise CredentialError("timeout")

    monkeypatch.setattr(flow, "post", send)
    with pytest.raises(CredentialError, match=digest):
        flow.commit(str(ticket), "key", payload)
    assert flow.resume(ticket) == digest
    assert attempts == [(f"/{ticket}/confirm", payload)] * 2


@pytest.mark.parametrize(
    ("host", "origin"),
    [("Example.test:443", ORIGIN), ("LOCALHOST:80", "http://localhost"), ("Example.test:08443", ORIGIN + ":8443")],
)
def test_device_origins_match_the_browser_serialization(host, origin):
    from vitruvio.cli.commands.empireo import _origin

    assert _origin(host) == origin
