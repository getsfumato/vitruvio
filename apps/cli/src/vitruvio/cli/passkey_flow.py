"""Only the browser and the local loopback peer receive PRF material."""

from __future__ import annotations

import secrets
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from uuid import UUID

from vitruvio.cli import passkey_bridge
from vitruvio.kernel import CredentialError
from vitruvio.runtime import passkey_signing, passkeys

if TYPE_CHECKING:
    from collections.abc import Iterator


class Flow:
    def __init__(self, host: str | None):
        from vitruvio.cli.commands import empireo

        self.origin = empireo._origin(host)
        base, self.token, _ = empireo._inbox(host)
        self.endpoint = base.removesuffix("/signing-requests") + "/cli/passkeys"

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        from vitruvio.cli.commands import empireo

        return empireo._call(self.endpoint + path, token=self.token, method="POST", payload=payload)

    def ceremony(self, payload: dict[str, Any]) -> tuple[str, str, bytearray]:
        ticket = UUID(self.post("/start", payload)["ticket"])
        credential, secret = passkey_bridge.receive(self.origin, ticket)
        try:
            result = self.post(f"/{ticket}/result", {})
        except BaseException:
            passkeys.wipe(secret)
            raise
        if result.get("credential") != credential or result.get("verified") is not True:
            passkeys.wipe(secret)
            raise CredentialError("passkey ceremony not verified")
        return str(ticket), credential, secret

    def enroll(self, signer: passkeys.LocalSigner) -> passkeys.Envelope:
        salt = passkeys.encode(secrets.token_bytes(32))
        ticket, credential, secret = self.ceremony(
            {"purpose": "enroll", "public_key": signer.public_key.authorized_key, "salt": salt}
        )
        entry = signer.wrap(self.origin, credential, salt, secret)
        self.post(f"/{ticket}/bind", passkey_signing.receipt(signer, ticket))
        return entry

    @contextmanager
    def open(self, key: str, purpose: str, **fields: Any) -> Iterator[tuple[passkeys.LocalSigner, str]]:
        entries = passkeys.entries(key, self.origin)
        if not entries:
            raise CredentialError("no local passkey for this signing key")
        options = {e.credential: e.salt for e in entries}
        ticket, credential, secret = self.ceremony(
            {"purpose": purpose, "fingerprint": key, "credentials": options, **fields}
        )
        entry = next((e for e in entries if e.credential == credential), None)
        if entry is None:
            passkeys.wipe(secret)
            raise CredentialError("unexpected passkey")
        with passkeys.unlock(entry, secret) as signer:
            yield signer, ticket
