"""Create local passkey-protected Ed25519 signing keys."""

from __future__ import annotations

from uuid import UUID

from cyclopts import App

from vitruvio.cli.context import current
from vitruvio.cli.passkey_flow import Flow
from vitruvio.kernel import ExitCode
from vitruvio.runtime import passkeys

app = App(
    name="passkey", help="Manage passkey-protected signing keys.", result_action="return_value", exit_on_error=False
)


def _show(operation: str, entry: passkeys.Envelope) -> ExitCode:
    return current().console.emit(
        f"auth.passkey.{operation}",
        {"fingerprint": entry.fingerprint, "public_key": entry.public},
        lines=[entry.fingerprint, entry.public],
    )


@app.command(name="enroll")
def enroll(*, host: str | None = None) -> ExitCode:
    """Create an Ed25519 key protected by a browser passkey."""
    flow = Flow(host)
    with passkeys.generate() as signer:
        return _show("enroll", flow.enroll(signer))


@app.command(name="add-passkey")
def add_passkey(key: str, *, host: str | None = None) -> ExitCode:
    """Unlock an existing key and enroll a second recovery passkey."""
    flow = Flow(host)
    with flow.open(key, "recover") as (signer, _):
        return _show("add-passkey", flow.enroll(signer))


@app.command(name="resume")
def resume(ticket: UUID, *, host: str | None = None) -> ExitCode:
    """Retry a pending registration or confirmation without signing again."""
    identity = Flow(host).resume(ticket)
    if isinstance(identity, passkeys.Envelope):
        return _show("resume", identity)
    return current().console.emit("auth.passkey.resume", {"confirmed": identity}, lines=[identity])
