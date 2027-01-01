"""Optional Empireo account integration, with no changes to generic OCI commands."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
import webbrowser
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from cyclopts import App

from vitruvio.cli import empireo_review, render
from vitruvio.cli.commands import signer
from vitruvio.cli.context import current
from vitruvio.kernel import CredentialError, ExitCode, credentials_file
from vitruvio.runtime import approval, registry

# The public forge. A login goes here when no host is named, so it must be a domain the project owns.
DEFAULT_HOST = "empireo.studio"

app = App(name="empireo", help="Connect to an Empireo forge.", result_action="return_value", exit_on_error=False)
app.command(signer.app)


def _origin(host: str | None) -> str:
    name = host or os.environ.get("VITRUVIO_EMPIREO_HOST", DEFAULT_HOST)
    if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", name):
        raise CredentialError("expected a host, optionally followed by a port")
    domain, _, raw_port = name.lower().partition(":")
    scheme = "http" if domain in ("localhost", "127.0.0.1") else "https"
    default = 80 if scheme == "http" else 443
    port = int(raw_port) if raw_port else default
    if not 0 < port <= 65535:
        raise CredentialError("invalid Empireo port")
    return f"{scheme}://{domain}" + (f":{port}" if port != default else "")


def _url(url: str) -> str:
    parts = urlsplit(url)
    if (
        not parts.hostname
        or parts.username
        or parts.password
        or (parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")))
    ):
        raise CredentialError("unsafe Empireo endpoint")
    return url


def _call(
    url: str,
    *,
    form: dict[str, str] | None = None,
    token: str | None = None,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    listing: bool = False,
) -> dict[str, Any]:
    parts = urlsplit(_url(url))
    connection = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    client = connection(parts.netloc, timeout=15)
    headers = {"Accept": "application/json"}
    body = None
    if form is not None:
        method = "POST"
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form)
    if token:
        headers["Authorization"] = "Bearer " + token
        if method == "POST":
            headers["Content-Type"] = "application/json"
            body = json.dumps(
                payload
                if payload is not None
                else {"hostname": re.sub("[^A-Za-z0-9_.-]", "-", socket.gethostname())[:80]}
            )
    try:
        client.request(method, (parts.path or "/") + ("?" + parts.query if parts.query else ""), body, headers)
        response = client.getresponse()
        if response.status == 204 and not listing:
            return {}
        if response.status != 200 and not (form and response.status == 400):
            raise CredentialError(
                f"Empireo request refused ({response.status})",
                hint="check the host and complete onboarding in the browser",
            )
        data = json.loads(response.read(1024 * 1024))
    except (OSError, HTTPException, ValueError):
        raise CredentialError("Empireo connection failed", hint="check the host and retry") from None
    finally:
        client.close()
    if listing:
        if not isinstance(data, list):
            raise CredentialError("invalid Empireo inbox")
        return {"requests": data}
    if not isinstance(data, dict):
        raise CredentialError("invalid Empireo response")
    return data


def _authorize(config: dict[str, Any]) -> str:
    client = {"client_id": config["client_id"]}
    device = _call(config["device_authorization_endpoint"], form={**client, "scope": "openid profile"})
    url = _url(device["verification_uri"])
    print(f"Open {url} and enter {device['user_code']}", file=sys.stderr)
    webbrowser.open(_url(device.get("verification_uri_complete") or url))
    interval = max(1, int(device.get("interval", 5)))
    deadline = time.monotonic() + int(device["expires_in"])
    while time.monotonic() + interval < deadline:
        time.sleep(interval)
        result = _call(
            config["token_endpoint"],
            form={
                **client,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device["device_code"],
            },
        )
        if result.get("access_token"):
            return str(result["access_token"])
        error = result.get("error")
        if error == "slow_down":
            interval += 5
        elif error != "authorization_pending":
            raise CredentialError(
                "device authorization expired" if error == "expired_token" else "device authorization denied",
                hint="run vitruvio empireo login again",
            )
    raise CredentialError("device authorization expired", hint="run vitruvio empireo login again")


def _profile(origin: str) -> Path:
    return credentials_file().parent / ("empireo-" + hashlib.sha256(origin.encode()).hexdigest() + ".json")


def _api_origin(origin: str, api: str) -> str:
    parts = urlsplit(_url(api))
    if (
        parts.scheme != urlsplit(origin).scheme
        or _origin(parts.netloc) != origin
        or parts.query
        or parts.fragment
        or not parts.path.rstrip("/")
    ):
        raise CredentialError("unexpected Empireo API origin")
    return origin + parts.path.rstrip("/")


@app.command(name="login")
def login(*, host: str | None = None) -> ExitCode:
    """Authorize this desktop in the browser and store a revocable registry token."""
    origin = _origin(host)
    try:
        config = _call(origin + "/.well-known/empireo.json")
        api = _api_origin(origin, config["api_url"])
        target = config["registry_host"]
        domain = urlsplit(origin).hostname
        registry_domain = urlsplit(_origin(target)).hostname
        if (
            not domain
            or not registry_domain
            or not (registry_domain == domain or registry_domain.endswith("." + domain))
        ):
            raise CredentialError("unexpected registry domain")
        result = _call(api + "/cli/tokens/exchange", method="POST", token=_authorize(config))
        if result["registry_host"] != target or not result["token"].startswith("empireo_pat_"):
            raise CredentialError("invalid exchange response")
        handle = result["handle"]
        where = registry.store(target, handle, result["token"])
    except (KeyError, ValueError, TypeError):
        raise CredentialError("invalid device authorization response", hint="check the Empireo deployment") from None
    profile = _profile(origin)
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(json.dumps({"registry": target, "api": api, "prefix": result["token"][12:20]}))
    console = current().console
    if where != "keyring":
        console.warn(f"no system keyring available, stored credentials at {where} (mode 0600)")
    return console.emit(
        "empireo.login",
        {"host": origin, "handle": handle, "namespace": f"{target}/{handle}"},
        view=render.fields([("handle", handle), ("vitruvio.toml", f'namespace = "{target}/{handle}"')]),
    )


def _saved_profile(host: str | None) -> Path:
    current_path = _profile(_origin(host))
    if current_path.exists():
        return current_path
    raw = host or os.environ.get("VITRUVIO_EMPIREO_HOST", DEFAULT_HOST)
    scheme = "http" if raw.split(":")[0] in ("localhost", "127.0.0.1") else "https"
    return _profile(f"{scheme}://{raw}")


def _read(host: str | None) -> tuple[str, dict[str, str], registry.Credential]:
    origin = _origin(host)
    try:
        profile = json.loads(_saved_profile(host).read_text())
        profile["api"] = _api_origin(origin, profile["api"])
    except (OSError, ValueError):
        raise CredentialError("no saved Empireo login", hint="run vitruvio empireo login") from None
    credential = registry.credential_for(profile["registry"] + "/probe/probe")
    if credential.source not in ("keyring", "file") or not credential.token.reveal().startswith(
        "empireo_pat_" + profile["prefix"]
    ):
        raise CredentialError(
            "registry credentials have changed", hint="check vitruvio registry whoami before logging in again"
        )
    return origin, profile, credential


@app.command(name="logout")
def logout(*, host: str | None = None) -> ExitCode:
    """Revoke this client's token and forget its local credential."""
    origin, profile, credential = _read(host)
    console = current().console
    revoked = False
    if profile["api"].startswith(origin + "/"):
        try:
            _call(profile["api"] + "/cli/tokens/current", method="DELETE", token=credential.token.reveal())
            revoked = True
        except CredentialError:
            console.warn("remote revocation failed, revoke the token in Settings")
    registry.forget(profile["registry"])
    _saved_profile(host).unlink()
    return console.emit("empireo.logout", {"host": origin, "revoked": revoked}, view="Local login removed")


def _report(host: str | None, command: str) -> ExitCode:
    origin, _, credential = _read(host)
    data = {
        "host": origin,
        "handle": credential.username,
        "source": credential.source,
        "token": credential.token.masked(),
    }
    return current().console.emit(command, data, view=render.fields(list(data.items())))


@app.command(name="whoami")
def whoami(*, host: str | None = None) -> ExitCode:
    """Show the saved account on this desktop."""
    return _report(host, "empireo.whoami")


@app.command(name="status")
def status(*, host: str | None = None) -> ExitCode:
    """Show the local credential source."""
    return _report(host, "empireo.status")


def _inbox(host: str | None, code: str | None = None) -> tuple[str, str, str]:
    origin, profile, credential = _read(host)
    api = profile["api"].rstrip("/")
    if not api.startswith(origin + "/") or urlsplit(api).query or urlsplit(api).fragment:
        raise CredentialError("unexpected Empireo API origin")
    if code is not None and not re.fullmatch(r"[A-F0-9]{16}", code):
        raise CredentialError("expected a 16-character request code")
    return api + "/signing-requests" + ("/" + code if code else ""), credential.token.reveal(), profile["registry"]


def _public(data: dict[str, Any]) -> dict[str, Any]:
    return {k: data[k] for k in ("code", "status", "repository", "tag", "snapshot", "expires_at") if k in data}


@app.command(name="requests")
def requests(*, host: str | None = None, offset: int = 0) -> ExitCode:
    """List a page of signing requests for the signed-in account."""
    url, token, _ = _inbox(host)
    page = _call(f"{url}?offset={offset}", token=token, listing=True)
    entries = page.get("requests")
    if not isinstance(entries, list) or not all(isinstance(row, dict) for row in entries):
        raise CredentialError("invalid Empireo inbox")
    rows = [_public(row) for row in entries]
    return current().console.emit("empireo.requests", {"requests": rows}, lines=[json.dumps(row) for row in rows])


@app.command(name="reject")
def reject(code: str, *, host: str | None = None) -> ExitCode:
    """Reject a pending request without signing or publishing."""
    url, token, _ = _inbox(host, code)
    result = _call(url + "/reject", token=token, method="POST", payload={})
    if result.get("status") != "rejected" or result.get("code") != code:
        raise CredentialError("rejection was not confirmed")
    return current().console.emit("empireo.reject", _public(result), lines=[f"Rejected {code}"])


def _publication(url: str, token: str, report: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Validate the submission response and each poll, including the last one."""
    identity = ("id", "code", "snapshot", "repository", "tag", "base_digest", "draft_digest")
    for attempt in range(11):
        if attempt:
            time.sleep(1)
            result = _call(url, token=token)
        if any(result.get(field) != report[field] for field in identity):
            raise CredentialError("unexpected publication response")
        if result.get("status") != "publishing":
            break
    if result.get("status") not in ("approved", "signing", "publishing"):
        raise CredentialError("signature acceptance was not confirmed")
    return result


def _review(code: str, host: str | None, key: str | None) -> ExitCode:
    url, token, registry_host = _inbox(host, code)
    data = _call(url + "/review-access", token=token, method="POST", payload={})
    empireo_review.validate(data, registry_host, code)
    with tempfile.TemporaryDirectory(prefix="vitruvio-review-") as directory:
        service, report = empireo_review.inspect(Path(directory), data)
        if key is None:
            return current().console.emit("empireo.review", report, lines=json.dumps(report, indent=2).splitlines())
        from vitruvio.cli.passkey_flow import Flow
        from vitruvio.runtime import passkey_signing, passkeys

        local = bool(passkeys.entries(key, _origin(host)))
        if report["confirmation"] not in ("ssh", "passkey") or (report["confirmation"] == "passkey" and not local):
            raise CredentialError("this request requires a local passkey-protected signing key")
        empireo_review.confirm(service, report, key, local)
        binding = {
            k: report[k]
            for k in ("id", "code", "repository", "tag", "base_digest", "draft_digest", "snapshot", "confirmation")
        }
        binding["fingerprint"] = key
        challenge = _call(url + "/challenge", token=token, method="POST", payload=binding)
        nonce = challenge.get("nonce")
        if (
            challenge.get("binding") != binding
            or not isinstance(nonce, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce)
        ):
            raise CredentialError("the signing request changed")
        submission: dict[str, Any] = {"nonce": nonce}
        if local:
            intent = passkey_signing.signing_scopes(service, report["snapshot"], None)
            with Flow(host).open(key, "approve", binding=binding, nonce=nonce, **intent) as (signer, ticket):
                record = passkey_signing.sign_snapshot(service, signer, report["snapshot"], intent["scopes"])
                proof = approval.approval_proof(binding, nonce, record, signer=signer)
                submission["ticket"] = ticket
        else:
            record = service.auth_sign(key, snapshot=report["snapshot"])
            if record.get("snapshot") != report["snapshot"] or record.get("key") != key:
                raise CredentialError("unexpected signature identity")
            proof = approval.approval_proof(binding, nonce, record)
        result = _call(
            url + "/signatures", token=token, method="POST", payload={**submission, "signature": record, "proof": proof}
        )
    result = _publication(url, token, report, result)
    return current().console.emit("empireo.approve", _public(result), lines=[f"{code}: {result['status']}"])


@app.command(name="review")
def review(code: str, *, host: str | None = None) -> ExitCode:
    """Verify both manifests and recompute the proposed changes in a temporary workspace."""
    return _review(code, host, None)


@app.command(name="approve")
def approve(code: str, *, key: str, host: str | None = None) -> ExitCode:
    """Review a draft and interactively sign its exact snapshot with a passkey-protected key or SSH agent."""
    if not key or not sys.stdin.isatty() or not sys.stderr.isatty():
        raise CredentialError("approval requires a key fingerprint and an interactive terminal")
    return _review(code, host, key)
