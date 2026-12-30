"""Outbound notifications only. No signing ability or local listener."""

from __future__ import annotations

import re
import sys
import time
import webbrowser
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from cyclopts import App

from vitruvio.cli.context import current
from vitruvio.kernel import CredentialError, ExitCode

app = App(
    name="signer",
    help="Receive signing request notifications on this desktop.",
    result_action="return_value",
    exit_on_error=False,
)


def _login(host: str | None) -> tuple[str, str]:
    from vitruvio.cli.commands import empireo

    inbox, token, _ = empireo._inbox(host)
    return inbox.removesuffix("/signing-requests") + "/cli/signer", token


def _request(login: tuple[str, str], path: str, method: str = "GET") -> dict[str, Any]:
    from vitruvio.cli.commands import empireo

    base, token = login
    return empireo._call(base + path, token=token, method=method, payload={})


def _status(login: tuple[str, str]) -> tuple[str | None, bool]:
    data = _request(login, "/status")
    pairing = data.get("pairing")
    pending = data.get("pending")
    if "pairing" not in data or not isinstance(pending, bool):
        raise CredentialError("invalid signer status")
    if pairing is not None:
        if (
            not isinstance(pairing, str)
            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", pairing)
            or pending
        ):
            raise CredentialError("invalid pairing identifier")
        return str(UUID(pairing)), False
    return None, pending


@app.command(name="pair")
def pair(*, host: str | None = None) -> ExitCode:
    """Enable notifications with a single-use code in your signed-in browser."""
    from vitruvio.cli.commands import empireo

    if not sys.stderr.isatty():
        raise CredentialError("pairing requires an interactive terminal")
    login = _login(host)
    code = _request(login, "/pair", "POST").get("code")
    if not isinstance(code, str) or not re.fullmatch("[A-F0-9]{20}", code):
        raise CredentialError("invalid pairing code")
    url = empireo._origin(host) + "/cli/signer"
    print(f"Enter {code} at {url} within five minutes. Do not share this code.", file=sys.stderr)
    webbrowser.open(url)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        pairing, pending = _status(login)
        if pairing:
            return current().console.emit(
                "empireo.signer.pair", {"paired": True}, lines=["Signing notifications paired."]
            )
        if not pending:
            break
        time.sleep(3)
    raise CredentialError("pairing expired or cancelled", hint="check signer status before trying again")


@app.command(name="status")
def status(*, host: str | None = None) -> ExitCode:
    """Show whether the current CLI login receives signing notifications."""
    pairing, pending = _status(_login(host))
    state = "paired" if pairing else "pending" if pending else "unpaired"
    return current().console.emit("empireo.signer.status", {"status": state}, lines=[state])


@app.command(name="unpair")
def unpair(*, host: str | None = None) -> ExitCode:
    """Stop notifications or cancel pairing while keeping the CLI login."""
    if _request(_login(host), "/pair", "DELETE").get("paired") is not False:
        raise CredentialError("could not confirm unpairing")
    return current().console.emit("empireo.signer.unpair", {"paired": False}, lines=["Signing notifications disabled."])


def _scan(login: tuple[str, str], pairing: str, *, once: bool) -> list[str]:
    path = f"/poll?pairing={pairing}&wait={0 if once else 8}"
    codes: list[str] = []
    while True:
        page = _request(login, path + ("&after=" + codes[-1] if codes else ""))
        items, more = page.get("codes"), page.get("more")
        if not isinstance(items, list) or len(items) > 50 or not isinstance(more, bool) or (more and not items):
            raise CredentialError("invalid signer notification page")
        for code in items:
            if not isinstance(code, str) or not re.fullmatch("[0-9A-F]{16}", code) or (codes and code <= codes[-1]):
                raise CredentialError("invalid signer notification")
            codes.append(code)
        if not more:
            return codes


@app.command(name="start")
def start(*, host: str | None = None, once: bool = False) -> ExitCode:
    """Watch pending request codes. Use --once for a single scan or JSON output."""
    console = current().console
    if not once and (console.json_mode or not sys.stderr.isatty()):
        raise CredentialError("continuous notifications need a terminal", hint="use --once for one scan")
    login = _login(host)
    pairing, _ = _status(login)
    if not pairing:
        raise CredentialError("signer is not paired", hint="run vitruvio empireo signer pair")
    authority = urlsplit(login[0]).netloc
    previous: set[str] = set()
    while True:
        codes = _scan(login, pairing, once=once)
        if once:
            return console.emit(
                "empireo.signer.start", {"codes": codes}, lines=codes or ["No pending signing requests."]
            )
        for code in codes:
            if code not in previous:
                print(
                    f"Pending signing request {code}. Review it with vitruvio empireo review {code} --host {authority}",
                    file=sys.stderr,
                )
        previous = set(codes)
        time.sleep(5)
