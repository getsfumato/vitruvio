"""Always use disposable keys and synthetic PRF outputs."""

import json
import os
from pathlib import Path

import pytest
from boltzmann.authenticity import sshsig
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from vitruvio.kernel import CredentialError
from vitruvio.runtime import passkeys as keys

ORIGIN = "https://example.test"


def test_recovery_credentials_wrap_the_same_ordinary_ssh_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keys, "config_home", lambda: tmp_path)
    seed = os.urandom(32)
    first, second = os.urandom(32), os.urandom(32)
    signer = keys.LocalSigner(Ed25519PrivateKey.from_private_bytes(seed))
    prf = bytearray(first)
    entry = signer.wrap(ORIGIN, "YWJj", keys.encode(os.urandom(32)), prf)
    signer.close()
    assert not any(prf)
    key = entry.fingerprint
    assert keys.entries(key, ORIGIN) == [entry]
    with pytest.raises(CredentialError):
        keys.entries(key, "https://other.example.test")
    with pytest.raises(CredentialError), keys.unlock(entry, bytearray(second)):
        pytest.fail("another PRF unlocked the key")
    with keys.unlock(entry, bytearray(first)) as current:
        recovery = current.wrap(ORIGIN, "ZGVm", keys.encode(os.urandom(32)), bytearray(second))
    with pytest.raises(CredentialError):
        current.sign_blob(b"expired")
    for item in keys.entries(key, ORIGIN):
        contents = item.path.read_bytes()
        assert seed not in contents
        assert keys.encode(seed).encode() not in contents
        assert first not in contents
        assert second not in contents
        if os.name == "posix":
            assert item.path.stat().st_mode & 0o777 == 0o600
    entry.path.write_bytes(b"damaged")
    with pytest.warns(RuntimeWarning):
        assert keys.entries(key, ORIGIN) == [recovery]
    secret = bytearray(second)
    with keys.unlock(recovery, secret) as unlocked:
        assert not any(secret)
        assert sshsig.verify(sshsig.sign(b"test", unlocked), b"test").fingerprint == key
    with pytest.raises(CredentialError):
        unlocked.sign_blob(b"again")


def test_header_tampering_and_missing_prf_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keys, "config_home", lambda: tmp_path)
    prf = os.urandom(32)
    with keys.generate() as signer:
        with pytest.raises(CredentialError):
            signer.wrap(ORIGIN, "YWJj", keys.encode(os.urandom(32)), bytearray(32))
        entry = signer.wrap(ORIGIN, "YWJj", keys.encode(os.urandom(32)), bytearray(prf))
        with pytest.raises(FileExistsError):
            signer.wrap(ORIGIN, "YWJj", keys.encode(os.urandom(32)), bytearray(prf))
    data = json.loads(entry.path.read_bytes())
    data["salt"] = keys.encode(os.urandom(32))
    entry.path.write_text(json.dumps(data))
    secret = bytearray(prf)
    with pytest.raises(CredentialError), keys.unlock(keys.entries(entry.fingerprint, ORIGIN)[0], secret):
        pytest.fail("tampered salt accepted")
    assert not any(secret)


def test_receipt_references_the_record_persisted_by_the_sdk(config, monkeypatch):
    from boltzmann.authenticity import SignatureRecord

    from vitruvio.runtime import BrainService, passkey_signing

    service = BrainService(config)
    service.init()
    ticket = "test"
    with keys.generate() as signer:
        result = passkey_signing.sign_snapshot(service, signer, service.state()["snapshot"]["digest"])
        receipt = passkey_signing.receipt(signer, ticket, result)
    record = SignatureRecord.model_validate(result)
    assert receipt["record_digest"] == str(record.digest)
    assert service.brain().store.get_bytes(record.digest) == record.canonical_bytes()
    signature = sshsig.SshSignature.parse(receipt["proof"])
    assert (
        sshsig.verify(signature, f"{ticket}/{record.digest}".encode(), namespace="empireo-passkey-v1").fingerprint
        == record.key
    )


def test_browser_intent_distinguishes_scope_selections_before_signing(config):
    from vitruvio.kernel import UsageError
    from vitruvio.runtime import BrainService, passkey_signing

    service = BrainService(config)
    service.init()
    snapshot = service.state()["snapshot"]["digest"]
    with pytest.raises(UsageError):
        passkey_signing.signing_scopes(service, snapshot, ["bad"])
    with keys.generate() as signer:
        intents = {value: passkey_signing.signing_scopes(service, snapshot, [value]) for value in ("commit", "ingest")}
        for selected, intent in intents.items():
            assert intent["scopes"] == [selected]
            result = passkey_signing.sign_snapshot(service, signer, snapshot, intent["scopes"])
            assert result["scopes"] == [selected]
