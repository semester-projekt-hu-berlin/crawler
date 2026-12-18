"""Which URLs the crawler may request at all.

Feeds and redirects come from third parties. A hostile one must not make the crawler call
internal or cloud metadata addresses of the machine it runs on (CI runners hold credentials).
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

import requests

ALLOWED_SCHEMES = ("http", "https")


class UnsafeURL(requests.RequestException):
    """Raised for a URL the crawler refuses to request (scheme, foreign host or non-public address)."""


def site(host: str) -> str:
    """Registrable part of a host, approximated by its last two labels (``www.taz.de`` -> ``taz.de``)."""
    return ".".join(host.lower().rstrip(".").split(".")[-2:])


def on_domain(url: str, domain: str) -> bool:
    """Whether ``url`` is http(s) on ``domain`` or one of its subdomains."""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    domain = domain.lower()
    return parts.scheme in ALLOWED_SCHEMES and (host == domain or host.endswith("." + domain))


def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_public_url(url: str) -> None:
    """Raise :class:`UnsafeURL` unless ``url`` is http(s) and its host resolves only to public addresses.

    A host that does not resolve is let through: the request itself then fails as usual.
    """
    parts = urlsplit(url)
    if parts.scheme not in ALLOWED_SCHEMES or not parts.hostname:
        raise UnsafeURL(f"refusing non-http(s) URL: {url}")
    try:
        infos = socket.getaddrinfo(parts.hostname, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        if not _is_public(ip):
            raise UnsafeURL(f"refusing {url}: {parts.hostname} resolves to non-public address {ip}")
