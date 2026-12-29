"""Only the browser and the local loopback peer receive PRF material."""

from __future__ import annotations

import json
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
        entry = signer.wrap(self.origin, credential, salt, secret, pending=UUID(ticket))
        self.commit(ticket, entry.fingerprint, passkey_signing.receipt(signer, ticket))
        return entry

    def commit(self, ticket: str, key: str, payload: dict[str, Any]) -> None:
        operation = UUID(ticket)
        identity = payload["record_digest"]
        description = (
            f"Signature {identity} persisted locally" if identity != "enroll" else f"Enrollment of {key} pending"
        )
        path = passkeys.directory() / f"{operation}.json"
        try:
            passkeys.save_private(path, json.dumps({"origin": self.origin, "key": key, "body": payload}).encode())
        except OSError:
            raise CredentialError(f"{description}. Could not save confirmation receipt") from None
        try:
            self.resume(operation)
        except (CredentialError, OSError):
            raise CredentialError(
                f"{description}. Confirmation unknown",
                hint=f"run vitruvio auth passkey resume {operation} on the same host",
            ) from None

    def resume(self, ticket: UUID) -> str:
        path = passkeys.directory() / f"{ticket}.json"
        if not path.is_file():
            raise CredentialError("no pending receipt")
        data = json.loads(path.read_bytes())
        if data["origin"] != self.origin:
            raise CredentialError("unexpected confirmation origin")
        payload = data["body"]
        enrollment = payload["record_digest"] == "enroll"
        route = "bind" if enrollment else "confirm"
        self.post(f"/{ticket}/{route}", payload)
        if enrollment:
            passkeys.activate(ticket, data["key"], self.origin)
        path.unlink()
        if enrollment:
            (passkeys.directory() / f"{ticket}.pending").unlink(missing_ok=True)
        return str(data["key"] if enrollment else payload["record_digest"])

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
