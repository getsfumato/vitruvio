"""Bounded document reads from HTTPS or S3; credentials stay in the worker environment."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import tempfile
import zlib
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpx

from vitruvio.kernel import EvidenceRefusedError, SourceError, UsageError

DEFAULT_MAX_BYTES = 50 * 1024 * 1024

DOWNLOAD_SECONDS = 600
"""Total time for one HTTPS document. The host is the tenant's choice, and one that drips bytes is never silent."""

CONNECT_SECONDS = 5
"""Time for each address of a host to accept a connection."""

logger = logging.getLogger(__name__)

ENV_ALLOWED_HOSTS = "VITRUVIO_SERVER_ALLOWED_DOCUMENT_HOSTS"
"""Comma-separated hosts a document may come from. Unset, any host with a public address."""

EMBEDDED_IPV4 = tuple(ipaddress.IPv6Network(prefix) for prefix in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96"))
"""IPv6 forms whose last four bytes are the IPv4 address a gateway delivers to: NAT64, compatible and translated."""

UNCOMPRESSED = frozenset({"", "identity", "none", "aws-chunked", "utf-8"})
"""Content encodings that hosts send with a body that is not compressed."""

NO_SUCH_NAME = frozenset({socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)})


def max_document_bytes(configured: int | None) -> int:
    deployment = int(os.environ.get("VITRUVIO_SERVER_MAX_DOCUMENT_BYTES", DEFAULT_MAX_BYTES))
    return min(configured, deployment) if configured else deployment


class _Spool:
    """
    A download on its way to being one ``bytes``.

    On disk rather than in memory, because joining what arrived makes a second copy: a document would need twice its
    size at the moment it is complete.
    """

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.size = 0
        self._file = tempfile.TemporaryFile(prefix="vitruvio-document-")  # noqa: SIM115 -- closed by __exit__

    def __enter__(self) -> _Spool:
        return self

    def __exit__(self, *_error: object) -> None:
        self._file.close()

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self.max_bytes:
            raise EvidenceRefusedError(f"document exceeds the {self.max_bytes} byte limit")
        self._file.write(chunk)

    def read(self) -> bytes:
        self._file.seek(0)
        return self._file.read()


@lru_cache(maxsize=1)
def _s3_client(endpoint: str | None) -> Any:
    """One client per process. Building one parses botocore's service model, and a client is safe to share."""
    import boto3

    return boto3.client("s3", endpoint_url=endpoint)


def _is_public(address: str) -> bool:
    """Whether an address is on the public internet, looking through the IPv6 forms that carry an IPv4 one."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        # A gateway delivers to the embedded address, so that is the one that has to be public.
        last = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if any(ip in network for network in EMBEDDED_IPV4) else None
        embedded = ip.ipv4_mapped or ip.sixtofour or last
        if embedded is not None:
            return _is_public(str(embedded))
        if ip.is_site_local:
            return False
    return ip.is_global and not ip.is_multicast


def _wire_name(host: str) -> str:
    """A host the way DNS and TLS spell it, so an internationalised name has one form."""
    try:
        name = httpx.URL(scheme="https", host=host.strip()).raw_host.decode("ascii")
    except httpx.InvalidURL:
        name = host.strip()
    return name.lower().rstrip(".")


async def _public_addresses(host: str, port: int) -> list[str]:
    """
    Resolve a host once, and refuse it unless every address it names is public.

    The caller connects to what this returns rather than to the name. Resolving again at connect time would let the
    name answer differently the second time, which is the whole of a DNS rebinding attack.
    """
    allowed = {_wire_name(name) for name in os.environ.get(ENV_ALLOWED_HOSTS, "").split(",") if name.strip()}
    if allowed and _wire_name(host) not in allowed:
        raise EvidenceRefusedError("document host is not approved for this deployment")
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        if isinstance(error, OSError) and error.errno not in NO_SUCH_NAME:
            # The resolver failed, which says nothing about the name. The same document can be read later.
            raise SourceError("document host could not be looked up") from error
        found = []
    addresses = list(dict.fromkeys(str(entry[4][0]) for entry in found))
    if not addresses or not all(_is_public(address) for address in addresses):
        logger.warning("document host %s refused: it %s", host, "is not public" if addresses else "does not exist")
        # One answer for a name that does not exist and for one that is internal. Telling them apart would let a
        # tenant list the names of the internal network.
        raise EvidenceRefusedError("document host does not resolve to a public address")
    return addresses


class _Inflater:
    """
    Undoes a content encoding without producing more than a given size.

    The request asks for none, but a host that stores its files compressed sends them that way regardless. The HTTP
    client would decompress each chunk whole, and a chunk of a few hundred bytes can expand to hundreds of megabytes.
    """

    def __init__(self, encoding: str) -> None:
        """Accept one layer of gzip or deflate, and labels that name no compression at all."""
        layers = [name for part in encoding.lower().split(",") if (name := part.strip()) not in UNCOMPRESSED]
        if len(layers) > 1 or not {"gzip", "x-gzip", "deflate"}.issuperset(layers):
            raise EvidenceRefusedError("document host sent an unsupported content encoding")
        self._stream = zlib.decompressobj(zlib.MAX_WBITS | 32) if layers else None

    def feed(self, chunk: bytes, room: int) -> bytes:
        """The next bytes of the document, at most ``room`` of them."""
        if self._stream is None:
            return chunk
        data = self._stream.decompress(chunk, room)
        if self._stream.unused_data:
            # Held in memory by zlib, and never counted as part of the document.
            raise EvidenceRefusedError("document host sent data after the end of the compressed document")
        return data

    def finish(self) -> None:
        """Refuse a compressed document that stopped before its end, rather than store part of it."""
        if self._stream is not None and not self._stream.eof:
            raise SourceError("the compressed document ended early")


async def _read_https(uri: str, max_bytes: int) -> bytes:
    try:
        url = httpx.URL(uri)
    except httpx.InvalidURL as error:
        raise UsageError("document uri is not a valid URL") from error
    addresses = await _public_addresses(url.raw_host.decode("ascii"), url.port or 443)
    # No environment proxies: a proxy would resolve the name again, past the check above. The context still reads
    # SSL_CERT_FILE and SSL_CERT_DIR, which `trust_env` would drop along with them.
    async with httpx.AsyncClient(
        # Connecting is bounded apart, because a network that drops IPv6 silently spends it before trying IPv4.
        timeout=httpx.Timeout(60, connect=CONNECT_SECONDS),
        follow_redirects=False,
        trust_env=False,
        verify=httpx.create_ssl_context(),
    ) as client:
        for remaining, address in zip(range(len(addresses) - 1, -1, -1), addresses, strict=True):
            request = client.build_request(
                "GET",
                url.copy_with(host=address),
                headers={"Host": url.netloc.decode("ascii"), "Accept-Encoding": "identity"},
                extensions={"sni_hostname": url.raw_host.decode("ascii")},
            )
            try:
                response = await client.send(request, stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if remaining:
                    continue
                raise
            try:
                response.raise_for_status()
                if int(response.headers.get("content-length", "0")) > max_bytes:
                    raise EvidenceRefusedError(f"document exceeds the {max_bytes} byte limit")
                inflater = _Inflater(response.headers.get("content-encoding", ""))
                with _Spool(max_bytes) as spool:
                    async for chunk in response.aiter_raw():
                        # One byte past the limit is enough to know, and all that a compressed chunk may expand to.
                        spool.write(inflater.feed(chunk, max_bytes + 1 - spool.size))
                    inflater.finish()
                    return spool.read()
            finally:
                await response.aclose()
    raise AssertionError("unreachable")  # pragma: no cover


async def read_document(uri: str, max_bytes: int) -> bytes:
    parsed = urlsplit(uri)
    if parsed.scheme == "https" and parsed.hostname:
        try:
            async with asyncio.timeout(DOWNLOAD_SECONDS):
                return await _read_https(uri, max_bytes)
        except (httpx.HTTPError, TimeoutError, zlib.error) as error:
            raise SourceError("HTTPS document download failed") from error
    if parsed.scheme == "s3" and parsed.netloc and parsed.path.lstrip("/"):
        return await asyncio.to_thread(_read_s3, parsed.netloc, parsed.path.lstrip("/"), max_bytes)
    raise UsageError("document uri must be an HTTPS URL or s3://bucket/key")


def _read_s3(bucket: str, key: str, max_bytes: int) -> bytes:
    prefixes = os.environ.get("VITRUVIO_SERVER_ALLOWED_S3_PREFIXES", "").split(",")
    uri = f"s3://{bucket}/{key}"
    if any(part in {".", ".."} for part in key.split("/")) or not any(
        uri.startswith(prefix.strip().rstrip("/") + "/")
        for prefix in prefixes
        if prefix.strip().startswith(f"s3://{bucket}/")
    ):
        raise EvidenceRefusedError("S3 document is outside the approved prefixes")
    client = _s3_client(os.environ.get("VITRUVIO_SERVER_S3_ENDPOINT"))
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except Exception as error:
        raise SourceError("S3 document download failed") from error
    if response.get("ContentLength", 0) > max_bytes:
        response["Body"].close()
        raise EvidenceRefusedError(f"document exceeds the {max_bytes} byte limit")
    stream = response["Body"]
    try:
        with _Spool(max_bytes) as spool:
            for chunk in stream.iter_chunks(chunk_size=1024 * 1024):
                spool.write(chunk)
            return spool.read()
    finally:
        stream.close()
