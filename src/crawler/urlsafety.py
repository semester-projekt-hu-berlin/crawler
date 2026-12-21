"""Which URLs the crawler may request at all.

Feeds and redirects come from third parties. A hostile one must not make the crawler call
internal or cloud metadata addresses of the machine it runs on (CI runners hold credentials).
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

ALLOWED_SCHEMES = ("http", "https")


class UnsafeURL(requests.RequestException):
    """Raised for a URL the crawler refuses to request (scheme, foreign host or non-public address)."""


def same_site(a: str, b: str) -> bool:
    """Whether hosts ``a`` and ``b`` are equal or one is a subdomain of the other.

    Without a public-suffix list the registrable domain is unknown (``bbc.co.uk`` and ``evil.co.uk`` share
    their last two labels), so only an ancestor relation counts: ``taz.de`` <-> ``www.taz.de`` is allowed,
    siblings such as ``www.taz.de`` -> ``m.taz.de`` are not.
    """
    a, b = a.lower().rstrip("."), b.lower().rstrip(".")
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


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


class NonPublicPeer(Exception):
    """A connection reached a non-public address. Deliberately no ``OSError``, so urllib3 does not retry it."""


def _check_peer(sock: socket.socket) -> None:
    ip = ipaddress.ip_address(str(sock.getpeername()[0]).split("%", 1)[0])
    if not _is_public(ip):
        sock.close()
        raise NonPublicPeer(f"connected to non-public address {ip}")


class _PublicHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        _check_peer(sock)
        return sock


class _PublicHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:  # runs before the TLS handshake
        sock = super()._new_conn()
        _check_peer(sock)
        return sock


class _PublicHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class PublicOnlyAdapter(HTTPAdapter):
    """Checks the address a connection actually reached, not just what an earlier DNS lookup returned.

    :func:`check_public_url` resolves the host once, the connection resolves it again; a rebinding host can
    answer with a public address first and an internal one second. Direct connections are refused here
    unless the peer address is public. Connections through a configured proxy are not checked (the peer is the
    proxy, which resolves the target itself).
    """

    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPConnectionPool,
            "https": _PublicHTTPSConnectionPool,
        }

    def send(self, request, *args, **kwargs):
        try:
            return super().send(request, *args, **kwargs)
        except NonPublicPeer as exc:
            raise UnsafeURL(f"refusing {request.url}: {exc}", request=request) from None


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
