"""Encrypt delegated registry credentials while a job is queued or running.

The worker needs the plaintext to talk to the registry, and a retry may renew it, so the secret has to live
until the job ends. Encrypting it means a Redis dump or a stray ``HGETALL`` does not yield a reusable Basic
password or bearer. The ciphertext is removed with the other spent fields when the job reaches a terminal state.

Hosted ingest and worker processes require a dedicated key. The gateway token is a different secret and is not
used here. Previous keys may still decrypt during a rotation; only the current key encrypts.
"""

from __future__ import annotations

import base64
import os

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "enc:"
"""Marks a value this module wrote. A legacy plaintext secret is still accepted so a drain is not required."""

ENV_JOB_CREDENTIAL_KEY = "VITRUVIO_SERVER_JOB_CREDENTIAL_KEY"
"""Dedicated Fernet key shared by ingest and worker. Required unless insecure local mode is on."""

ENV_JOB_CREDENTIAL_KEY_PREVIOUS = "VITRUVIO_SERVER_JOB_CREDENTIAL_KEY_PREVIOUS"
"""Comma-separated previous keys that may still decrypt during a rotation."""

_INSECURE_LOCAL_KEY = base64.urlsafe_b64encode(b"vitruvio-insecure-local-job-key!")
SECRET_FIELDS = ("registry_bearer", "output_bearer")
_HKDF_INFO = b"vitruvio/job-credentials/v1"


class JobCredentialError(RuntimeError):
    """A stored job credential could not be decrypted. The message never includes the secret."""


def _decode_key(raw: str) -> bytes:
    """Accept a Fernet key and reject anything an operator could have typed by hand."""
    value = raw.strip()
    try:
        Fernet(value.encode())
        decoded = base64.urlsafe_b64decode(value.encode())
    except (ValueError, TypeError) as error:
        raise RuntimeError(f"{ENV_JOB_CREDENTIAL_KEY} must be a Fernet key") from error
    if len(decoded) != 32:
        raise RuntimeError(f"{ENV_JOB_CREDENTIAL_KEY} must be a Fernet key")
    return decoded


def _derive(raw: str) -> bytes:
    material = _decode_key(raw)
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(material)
    return base64.urlsafe_b64encode(derived)


def _configured_keys() -> list[bytes]:
    current = os.environ.get(ENV_JOB_CREDENTIAL_KEY, "").strip()
    previous = [item.strip() for item in os.environ.get(ENV_JOB_CREDENTIAL_KEY_PREVIOUS, "").split(",") if item.strip()]
    if current:
        return [_derive(current), *(_derive(item) for item in previous)]
    if os.environ.get("VITRUVIO_SERVER_INSECURE_LOCAL") == "1":
        return [_derive(_INSECURE_LOCAL_KEY.decode())]
    raise RuntimeError(
        f"Set {ENV_JOB_CREDENTIAL_KEY} on ingest and worker to a Fernet key; "
        "the gateway token is not used for job credentials"
    )


def validate_job_credential_key() -> None:
    """Fail startup when hosted ingest or the worker cannot encrypt or decrypt job credentials."""
    _configured_keys()


def _fernet() -> MultiFernet:
    return MultiFernet([Fernet(key) for key in _configured_keys()])


def seal(value: str) -> str:
    """Return ``value`` encrypted for Redis with the current key."""
    return PREFIX + _fernet().encrypt(value.encode()).decode()


def reveal(value: str) -> str:
    """Decrypt a stored credential. A value without the prefix is a legacy plaintext secret."""
    if not value.startswith(PREFIX):
        return value
    try:
        return _fernet().decrypt(value[len(PREFIX) :].encode()).decode()
    except InvalidToken as error:
        raise JobCredentialError("a stored job credential could not be decrypted") from error


def seal_fields(fields: dict[str, str]) -> dict[str, str]:
    return {name: seal(value) if name in SECRET_FIELDS else value for name, value in fields.items()}


def reveal_fields(fields: dict[str, str]) -> dict[str, str]:
    revealed = dict(fields)
    for name in SECRET_FIELDS:
        if revealed.get(name):
            revealed[name] = reveal(revealed[name])
    return revealed
