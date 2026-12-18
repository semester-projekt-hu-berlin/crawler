import io
import ipaddress
import socket
from datetime import UTC, datetime

import pytest
import requests

from crawler.http import PoliteSession
from crawler.urlsafety import UnsafeURL, check_public_url, on_domain

PUBLIC = "93.184.216.34"


def _fake_dns(monkeypatch, table):
    def getaddrinfo(host, port, *args, **kwargs):
        if host in table:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], 0))]
        try:  # IP literals resolve to themselves
            ipaddress.ip_address(host)
        except ValueError as exc:
            raise socket.gaierror(host) from exc
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def _response(status, body=b"", headers=None):
    resp = requests.Response()
    resp.status_code = status
    resp.headers.update(headers or {})
    resp.raw = io.BytesIO(body)
    return resp


def _redirect(location):
    return _response(302, headers={"Location": location})


@pytest.fixture
def session(monkeypatch):
    _fake_dns(
        monkeypatch, {"news.example.de": PUBLIC, "www.news.example.de": PUBLIC, "internal.example.de": "10.0.0.5"}
    )
    s = PoliteSession(min_delay=0)
    s.robots_checked = []
    monkeypatch.setattr(s.robots, "can_fetch", lambda url: s.robots_checked.append(url) or True)
    monkeypatch.setattr(s.robots, "crawl_delay", lambda url: None)
    s.sent = []
    return s


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://news.example.de.169.254.169.254.nip.io/",
        "http://127.0.0.1/",
        "http://internal.example.de/",
        "file:///etc/passwd",
    ],
)
def test_redirect_to_unsafe_target_raises_before_request(monkeypatch, session, target):
    responses = {"https://news.example.de/a": _redirect(target)}
    monkeypatch.setattr(session.session, "get", lambda url, **kw: session.sent.append(url) or responses[url])
    with pytest.raises(UnsafeURL):
        session.get("https://news.example.de/a")
    assert session.sent == ["https://news.example.de/a"]
    assert session.robots_checked == ["https://news.example.de/a"]


def test_redirect_to_link_local_on_same_site_raises_before_request(monkeypatch, session):
    _fake_dns(monkeypatch, {"news.example.de": PUBLIC, "meta.news.example.de": "169.254.169.254"})
    responses = {"https://news.example.de/a": _redirect("http://meta.news.example.de/")}
    monkeypatch.setattr(session.session, "get", lambda url, **kw: session.sent.append(url) or responses[url])
    with pytest.raises(UnsafeURL):
        session.get("https://news.example.de/a")
    assert session.sent == ["https://news.example.de/a"]
    assert "http://meta.news.example.de/" not in session.robots_checked


def test_redirect_within_site_is_followed(monkeypatch, session):
    responses = {
        "https://news.example.de/a": _redirect("https://www.news.example.de/b"),
        "https://www.news.example.de/b": _response(200, b"fine"),
    }
    monkeypatch.setattr(session.session, "get", lambda url, **kw: session.sent.append(url) or responses[url])
    assert session.get("https://news.example.de/a").content == b"fine"
    assert session.sent == ["https://news.example.de/a", "https://www.news.example.de/b"]


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "ftp://news.example.de/x", "http://169.254.169.254/", "http://[::1]/"]
)
def test_unsafe_start_url_is_never_requested(monkeypatch, session, url):
    monkeypatch.setattr(session.session, "get", lambda url, **kw: session.sent.append(url))
    with pytest.raises(UnsafeURL):
        session.get(url)
    assert session.sent == [] and session.robots_checked == []


def test_robots_redirect_to_link_local_is_not_followed(monkeypatch):
    from crawler.robots import RobotsCache

    _fake_dns(monkeypatch, {})
    sent = []

    class Http:
        def get(self, url, **kw):
            sent.append(url)
            return _redirect("http://169.254.169.254/robots.txt")

    policy = RobotsCache(Http()).policy("https://news.example.de/a")
    assert policy.disallow_all
    assert sent == ["https://news.example.de/robots.txt"]


def test_check_public_url_rejects_ipv4_mapped_private(monkeypatch):
    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:10.0.0.1", 0, 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with pytest.raises(UnsafeURL):
        check_public_url("https://evil.example/")


def test_on_domain():
    assert on_domain("https://taz.de/a", "taz.de")
    assert on_domain("https://www.taz.de/a", "taz.de")
    assert not on_domain("https://eviltaz.de/a", "taz.de")
    assert not on_domain("https://taz.de.evil.example/a", "taz.de")
    assert not on_domain("file:///taz.de", "taz.de")


SITEMAP = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
  <url><loc>https://taz.de/Gute-Nachricht/!6000001/</loc>
    <news:news><news:publication_date>2024-05-01T10:00:00+02:00</news:publication_date><news:title>Gut</news:title></news:news></url>
  <url><loc>http://169.254.169.254/!6000002/</loc>
    <news:news><news:publication_date>2024-05-01T10:00:00+02:00</news:publication_date><news:title>Metadata</news:title></news:news></url>
  <url><loc>https://evil.example/Boese/!6000003/</loc>
    <news:news><news:publication_date>2024-05-01T10:00:00+02:00</news:publication_date><news:title>Fremd</news:title></news:news></url>
</urlset>"""


def test_sitemap_entry_on_foreign_host_is_dropped():
    from crawler.sources.base import Source

    class Site(Source):
        id = "site"
        name = "Site"
        domain = "taz.de"
        country = "DE"
        news_sitemap = "https://taz.de/sitemap.xml"

        def canonical_url(self, url):
            return url  # accepts anything: only the domain check may drop entries

        def fetch(self, ref):
            raise NotImplementedError

    class Http:
        def get(self, url):
            resp = requests.Response()
            resp._content = SITEMAP
            return resp

    refs = Site(Http()).discover(datetime(2024, 5, 1, tzinfo=UTC), datetime(2024, 5, 2, tzinfo=UTC))
    assert [r.url for r in refs] == ["https://taz.de/Gute-Nachricht/!6000001/"]
