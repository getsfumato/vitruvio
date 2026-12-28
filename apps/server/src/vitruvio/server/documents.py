"""Bounded document reads from HTTPS or S3; credentials stay in the worker environment."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlsplit

import httpx

from vitruvio.kernel import EvidenceRefusedError, SourceError, UsageError

DEFAULT_MAX_BYTES = 50 * 1024 * 1024

DOWNLOAD_SECONDS = 600
"""Total time for one HTTPS document. The host is the tenant's choice, and one that drips bytes is never silent."""

ENV_ALLOWED_HOSTS = "VITRUVIO_SERVER_ALLOWED_DOCUMENT_HOSTS"
"""Comma-separated hosts a document may come from. Unset, any host with a public address."""

NAT64 = ipaddress.ip_network("64:ff9b::/96")


def max_document_bytes(configured: int | None) -> int:
    deployment = int(os.environ.get("VITRUVIO_SERVER_MAX_DOCUMENT_BYTES", DEFAULT_MAX_BYTES))
    return min(configured, deployment) if configured else deployment


def _is_public(address: str) -> bool:
    """Whether an address is on the public internet, looking through the IPv6 forms that carry an IPv4 one."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        # A NAT64 or 6to4 gateway delivers to the embedded address, so that is the one that has to be public.
        nat64 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in NAT64 else None
        embedded = ip.ipv4_mapped or ip.sixtofour or nat64
        if embedded is not None:
            return _is_public(str(embedded))
        if ip.is_site_local:
            return False
    return ip.is_global and not ip.is_multicast


async def _public_addresses(host: str, port: int) -> list[str]:
    """
    Resolve a host once, and refuse it unless every address it names is public.

    The caller connects to what this returns rather than to the name. Resolving again at connect time would let the
    name answer differently the second time, which is the whole of a DNS rebinding attack.
    """
    allowed = {name.strip().lower().rstrip(".") for name in os.environ.get(ENV_ALLOWED_HOSTS, "").split(",")} - {""}
    if allowed and host.lower().rstrip(".") not in allowed:
        raise EvidenceRefusedError("document host is not approved for this deployment")
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise SourceError("document host could not be resolved") from error
    addresses = list(dict.fromkeys(str(entry[4][0]) for entry in found))
    if not addresses or not all(_is_public(address) for address in addresses):
        raise EvidenceRefusedError("document host does not resolve to a public address")
    return addresses


async def _read_https(uri: str, max_bytes: int) -> bytes:
    try:
        url = httpx.URL(uri)
    except httpx.InvalidURL as error:
        raise UsageError("document uri is not a valid URL") from error
    addresses = await _public_addresses(url.host, url.port or 443)
    # No environment proxies: a proxy would resolve the name again, past the check above.
    async with httpx.AsyncClient(timeout=60, follow_redirects=False, trust_env=False) as client:
        for remaining, address in zip(range(len(addresses) - 1, -1, -1), addresses, strict=True):
            request = client.build_request(
                "GET",
                url.copy_with(host=address),
                headers={"Host": url.netloc.decode("ascii")},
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
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise EvidenceRefusedError(f"document exceeds the {max_bytes} byte limit")
                return bytes(body)
            finally:
                await response.aclose()
    raise AssertionError("unreachable")  # pragma: no cover


async def read_document(uri: str, max_bytes: int) -> bytes:
    parsed = urlsplit(uri)
    if parsed.scheme == "https" and parsed.hostname:
        try:
            async with asyncio.timeout(DOWNLOAD_SECONDS):
                return await _read_https(uri, max_bytes)
        except (httpx.HTTPError, TimeoutError) as error:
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
    import boto3

    client = boto3.client("s3", endpoint_url=os.environ.get("VITRUVIO_SERVER_S3_ENDPOINT"))
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except Exception as error:
        raise SourceError("S3 document download failed") from error
    if response.get("ContentLength", 0) > max_bytes:
        response["Body"].close()
        raise EvidenceRefusedError(f"document exceeds the {max_bytes} byte limit")
    body = bytearray()
    stream = response["Body"]
    try:
        for chunk in stream.iter_chunks(chunk_size=1024 * 1024):
            body.extend(chunk)
            if len(body) > max_bytes:
                raise EvidenceRefusedError(f"document exceeds the {max_bytes} byte limit")
    finally:
        stream.close()
    return bytes(body)
