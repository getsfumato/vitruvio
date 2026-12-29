"""Encrypt delegated registry credentials while a job is queued or running.

The worker needs the plaintext to talk to the registry, and a retry may renew it, so the secret has to live
until the job ends. Encrypting it means a Redis dump or a stray ``HGETALL`` does not yield a reusable Basic
password or bearer. The ciphertext is removed with the other spent fields when the job reaches a terminal state.
"""

from __future__ import annotations

import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "enc:"
"""Marks a value this module wrote. A legacy plaintext secret is still accepted so a drain is not required."""

ENV_JOB_CREDENTIAL_KEY = "VITRUVIO_SERVER_JOB_CREDENTIAL_KEY"
"""Optional dedicated key. Unset, the gateway token is used; insecure local mode has a fixed local key."""

_LOCAL_KEY = "vitruvio-insecure-local-job-credentials"
SECRET_FIELDS = ("registry_bearer", "output_bearer")


def _material() -> str:
    if key := os.environ.get(ENV_JOB_CREDENTIAL_KEY, "").strip():
        return key
    if token := os.environ.get("VITRUVIO_SERVER_AUTH_TOKEN", "").strip():
        return token
    if os.environ.get("VITRUVIO_SERVER_INSECURE_LOCAL") == "1":
        return _LOCAL_KEY
    raise RuntimeError("Set VITRUVIO_SERVER_JOB_CREDENTIAL_KEY or VITRUVIO_SERVER_AUTH_TOKEN to store job credentials")


def _fernet() -> Fernet:
    digest = hashlib.sha256(_material().encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal(value: str) -> str:
    """Return ``value`` encrypted for Redis."""
    return PREFIX + _fernet().encrypt(value.encode()).decode()


def reveal(value: str) -> str:
    """Decrypt a stored credential. A value without the prefix is a legacy plaintext secret."""
    if not value.startswith(PREFIX):
        return value
    try:
        return _fernet().decrypt(value[len(PREFIX) :].encode()).decode()
    except InvalidToken as error:
        raise RuntimeError("a stored job credential could not be decrypted") from error


def seal_fields(fields: dict[str, str]) -> dict[str, str]:
    return {name: seal(value) if name in SECRET_FIELDS else value for name, value in fields.items()}


def reveal_fields(fields: dict[str, str]) -> dict[str, str]:
    revealed = dict(fields)
    for name in SECRET_FIELDS:
        if revealed.get(name):
            revealed[name] = reveal(revealed[name])
    return revealed
