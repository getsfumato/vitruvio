"""Encrypted local signing keys. Each recovery credential wraps the same seed independently."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import warnings
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import UUID

from boltzmann.authenticity import SshPublicKey, rfc4253_signature
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from vitruvio.kernel import CredentialError, config_home

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

INFO = b"vitruvio/passkey/ed25519/v1"


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def decode(value: str) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,2048}", value):
        raise CredentialError("invalid passkey field")
    result = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if encode(result) != value:
        raise CredentialError("invalid passkey encoding")
    return result


def wipe(value: bytearray) -> None:
    value[:] = bytes(len(value))


def directory() -> Path:
    return config_home() / "signing-keys"


def _id(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Envelope:
    version: int
    origin: str
    rp: str
    credential: str
    public: str
    salt: str
    nonce: str

    @property
    def fingerprint(self) -> str:
        return SshPublicKey.parse(self.public).fingerprint

    @property
    def path(self) -> Path:
        return directory() / f"{_id(self.fingerprint)}-{_id(self.credential)}.enc"

    def aad(self) -> bytes:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()

    def cipher(self, prf: bytearray) -> AESGCM:
        if len(prf) != 32 or not any(prf):
            raise CredentialError("passkey PRF unavailable")
        derived = bytearray(HKDF(algorithm=hashes.SHA256(), length=32, salt=decode(self.salt), info=INFO).derive(prf))
        try:
            return AESGCM(derived)
        finally:
            wipe(derived)


def _read(path: Path, origin: str, key: str) -> tuple[Envelope, bytes]:
    try:
        return _parse(path, origin, key)
    except Exception:
        raise CredentialError("invalid signing key file or unexpected Empireo origin") from None


def _parse(path: Path, origin: str, key: str) -> tuple[Envelope, bytes]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8192:
        raise ValueError
    data = json.loads(path.read_bytes())
    ciphertext = decode(data.pop("ciphertext"))
    entry = Envelope(**data)
    if (
        entry.version != 1
        or entry.origin != origin
        or entry.rp != urlsplit(origin).hostname
        or len(decode(entry.salt)) != 32
        or len(decode(entry.nonce)) != 12
        or len(ciphertext) != 48
        or not decode(entry.credential)
        or entry.fingerprint != key
        or entry.path != path
    ):
        raise ValueError
    return entry, ciphertext


def entries(key: str, origin: str) -> list[Envelope]:
    paths = sorted(directory().glob(f"{_id(key)}-*.enc"))
    damaged = []
    valid = []
    for path in paths:
        try:
            valid.append(_read(path, origin, key)[0])
        except CredentialError:
            damaged.append(path.name)
    if paths and not valid:
        raise CredentialError("no valid passkey envelope for this origin")
    for name in damaged:
        warnings.warn(f"Ignoring unreadable or foreign passkey file {name}", RuntimeWarning, stacklevel=2)
    return valid


def save_private(path: Path, data: bytes) -> None:
    directory().mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory()) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        path.hardlink_to(stream.name)


def activate(ticket: UUID, key: str, origin: str) -> Envelope:
    pending = directory() / f"{ticket}.pending"
    data = json.loads(pending.read_bytes())
    data.pop("ciphertext")
    entry = Envelope(**data)
    if entry.fingerprint != key or entry.origin != origin:
        raise CredentialError("pending key does not match the device")
    if not entry.path.exists():
        entry.path.hardlink_to(pending)
    if not entry.path.samefile(pending):
        raise CredentialError("refusing to replace another key")
    return _read(entry.path, origin, key)[0]


class LocalSigner:
    """Drop the provider handle when the operation ends, including on an exception."""

    def __init__(self, private: Ed25519PrivateKey) -> None:
        self._private: Ed25519PrivateKey | None = private
        public = private.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        self.public_key = SshPublicKey.parse(public.decode())

    def sign_blob(self, data: bytes) -> bytes:
        if self._private is None:
            raise CredentialError("signing window closed")
        return rfc4253_signature("ssh-ed25519", self._private.sign(data))

    def close(self) -> None:
        self._private = None

    def wrap(self, origin: str, credential: str, salt: str, prf: bytearray, *, pending: UUID | None = None) -> Envelope:
        try:
            domain = urlsplit(origin).hostname
            if self._private is None or not domain or not decode(credential) or len(decode(salt)) != 32:
                raise CredentialError("invalid passkey enrollment")
            entry = Envelope(
                1, origin, domain, credential, self.public_key.authorized_key, salt, encode(secrets.token_bytes(12))
            )
            seed = bytearray(self._private.private_bytes_raw())
            try:
                ciphertext = entry.cipher(prf).encrypt(decode(entry.nonce), seed, entry.aad())
            finally:
                wipe(seed)
            destination = entry.path if pending is None else directory() / f"{pending}.pending"
            save_private(destination, json.dumps({**asdict(entry), "ciphertext": encode(ciphertext)}).encode())
            return entry
        finally:
            wipe(prf)


@contextmanager
def generate() -> Iterator[LocalSigner]:
    signer = LocalSigner(Ed25519PrivateKey.generate())
    try:
        yield signer
    finally:
        signer.close()


@contextmanager
def unlock(entry: Envelope, prf: bytearray) -> Iterator[LocalSigner]:
    seed = bytearray(32)
    try:
        current, ciphertext = _read(entry.path, entry.origin, entry.fingerprint)
        if current != entry:
            raise CredentialError("signing credential changed")
        entry.cipher(prf).decrypt_into(decode(entry.nonce), ciphertext, entry.aad(), seed)
        signer = LocalSigner(Ed25519PrivateKey.from_private_bytes(seed))
    except InvalidTag:
        raise CredentialError("passkey did not unlock the signing key") from None
    finally:
        wipe(seed)
        wipe(prf)
    try:
        if signer.public_key.fingerprint != entry.fingerprint:
            raise CredentialError("unexpected signing key")
        yield signer
    finally:
        signer.close()
