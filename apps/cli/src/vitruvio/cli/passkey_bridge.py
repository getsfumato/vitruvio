"""A single browser reply on loopback. Only the ephemeral recipient can read the PRF."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from vitruvio.kernel import CredentialError
from vitruvio.runtime.passkeys import decode, encode, wipe


def recipient_label(state: str, ticket: str, credential: str) -> bytes:
    return hashlib.sha256(f"vitruvio-passkey-v1/{state}/{ticket}/{credential}".encode()).digest()


class Receiver(HTTPServer):
    def __init__(self, origin: str, ticket: UUID):
        parsed = urlsplit(origin)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or (
                parsed.scheme != "https"
                and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1"))
            )
        ):
            raise CredentialError("unsafe passkey origin")
        self.origin = origin
        self.ticket = str(ticket)
        self.state = secrets.token_urlsafe(32)
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        self.reply: tuple[str, bytearray] | None = None
        super().__init__(("127.0.0.1", 0), Callback)
        self.timeout = 0.5

    def url(self) -> str:
        public = self.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        fragment = urlencode(
            {"ticket": self.ticket, "state": self.state, "port": self.server_port, "recipient": encode(public)}
        )
        return self.origin + "/cli/passkey-unlock#" + fragment

    def accept_reply(self, body: dict[str, Any]) -> None:
        if self.reply is not None or not secrets.compare_digest(body["state"], self.state):
            raise ValueError("invalid or repeated reply")
        credential = body["credential"]
        decode(credential)
        label = recipient_label(self.state, self.ticket, credential)
        encrypted = decode(body["ciphertext"])
        secret = bytearray(
            self.private.decrypt(
                encrypted, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label)
            )
        )
        if len(secret) != 32 or not any(secret):
            wipe(secret)
            raise ValueError("invalid or repeated reply")
        self.reply = credential, secret

    def wait(self, seconds: float = 120) -> tuple[str, bytearray]:
        deadline = time.monotonic() + seconds
        while self.reply is None and time.monotonic() < deadline:
            self.handle_request()
        if self.reply is None:
            raise CredentialError("passkey request timed out")
        return self.reply


class Callback(BaseHTTPRequestHandler):
    server: Receiver

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(2)

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _allowed(self) -> bool:
        return (
            self.path == "/unlock"
            and self.headers.get_all("Origin") == [self.server.origin]
            and self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]
        )

    def _success(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.server.origin)
        self.send_header("Access-Control-Allow-Methods", "POST")
        self.send_header("Access-Control-Allow-Headers", "content-type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_OPTIONS(self) -> None:
        if self._allowed():
            self._success()
        else:
            self.send_error(403)

    def do_POST(self) -> None:
        if not self._allowed() or self.headers.get("Content-Type") != "application/json":
            self.send_error(403)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                self.send_error(413)
                return
            self.server.accept_reply(json.loads(self.rfile.read(size)))
        except (TypeError, KeyError, ValueError, CredentialError, RecursionError):
            self.send_error(400)
            return
        self._success()


def receive(origin: str, ticket: UUID) -> tuple[str, bytearray]:
    with Receiver(origin, ticket) as server:
        if not webbrowser.open(server.url()):
            raise CredentialError("could not open the passkey window")
        return server.wait()
