"""Public-internet checks for a registry the operator did not name exactly.

A wildcard or a delegated public host is caller-chosen. The process must not be talked into opening HTTP,
an IP literal, or a name that resolves onto a private, loopback, link-local, metadata or CGNAT address --
including the token realm and every redirect. Resolution happens at connect time and the socket is opened
to the address that was checked, so a later DNS answer cannot swap in an internal one.
"""

from __future__ import annotations

import ipaddress
import socket
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

from vitruvio.kernel import ExitCode, VitruvioError

# Set on the registry client for one guarded destination. Connection classes read it at connect time.
registry_ssrf: ContextVar[bool] = ContextVar("registry_ssrf", default=False)

# Hosts this request approved only through a wildcard or the delegated-public opt-in.
guarded_registry_hosts: ContextVar[frozenset[str]] = ContextVar("guarded_registry_hosts", default=frozenset())

EMBEDDED_IPV4 = tuple(ipaddress.IPv6Network(prefix) for prefix in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96"))
"""IPv6 forms whose last four bytes are the IPv4 address a gateway delivers to."""


class RegistryDestinationError(VitruvioError):
    """A registry, realm or redirect is not a public HTTPS destination."""

    code = "DESTINATION_REFUSED"
    exit_code = ExitCode.POLICY
    http_status = 403


def guard_registry_host(host: str) -> None:
    """Remember that this host was approved only under the public-registry rules."""
    guarded_registry_hosts.set(guarded_registry_hosts.get() | {host.lower()})


def host_is_guarded(host: str) -> bool:
    return host.lower() in guarded_registry_hosts.get()


def split_host(host: str) -> tuple[str, int | None]:
    """Hostname and optional port, including a bracketed IPv6 literal."""
    value = host.strip().lower().rstrip(".")
    if value.startswith("["):
        name, _, rest = value[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else None
        return name, port
    if value.count(":") == 1:
        name, port_text = value.rsplit(":", 1)
        if port_text.isdigit():
            return name, int(port_text)
    return value, None


def is_ip_literal(host: str) -> bool:
    """Whether the caller wrote an address instead of a DNS name."""
    name, _ = split_host(host)
    if name.isdigit():
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def is_public_address(address: str) -> bool:
    """Whether an address is on the public internet, looking through IPv6 forms that carry IPv4."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        last = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if any(ip in network for network in EMBEDDED_IPV4) else None
        embedded = ip.ipv4_mapped or ip.sixtofour or last
        if embedded is not None:
            return is_public_address(str(embedded))
        if ip.is_site_local:
            return False
    return bool(ip.is_global and not ip.is_multicast)


def require_public_https_url(url: str) -> None:
    """Refuse a URL that is not HTTPS to a public DNS name."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise RegistryDestinationError("registry destination must be a public HTTPS URL")
    if parts.username or parts.password or is_ip_literal(parts.hostname):
        raise RegistryDestinationError("registry destination must be a public HTTPS URL")
    public_addresses(parts.hostname, parts.port or 443)


def public_addresses(host: str, port: int) -> list[str]:
    """
    Resolve a host and refuse it unless every address is public.

    The caller connects to what this returns. Resolving again at connect time would let the name answer
    differently the second time.
    """
    name, _ = split_host(host)
    if not name or is_ip_literal(name) or name == "localhost":
        raise RegistryDestinationError("registry host does not resolve to a public address")
    try:
        found = socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise RegistryDestinationError("registry host does not resolve to a public address") from error
    addresses = list(dict.fromkeys(str(entry[4][0]) for entry in found))
    if not addresses or not all(is_public_address(address) for address in addresses):
        raise RegistryDestinationError("registry host does not resolve to a public address")
    return addresses


def connect_pinned(connection: Any) -> Any:
    """Open a TCP socket to an address that was just resolved and checked."""
    from urllib3.util import connection as urllib3_connection

    addresses = public_addresses(connection.host, connection.port)
    last: OSError | None = None
    for address in addresses:
        try:
            return urllib3_connection.create_connection(
                (address, connection.port),
                connection.timeout,
                source_address=connection.source_address,
                socket_options=connection.socket_options,
            )
        except OSError as error:
            last = error
    if last is not None:
        raise last
    raise RegistryDestinationError("registry host does not resolve to a public address")
