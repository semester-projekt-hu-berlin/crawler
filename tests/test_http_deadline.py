import socket
import threading
import time
from datetime import UTC, datetime

import pytest
import requests

import crawler.http as http_mod
import crawler.pipeline as pipeline
from crawler.http import DeadlineExceeded, PoliteSession, _read_body
from crawler.models import ArticleRef, FetchResult
from crawler.pipeline import RunOptions, run
from crawler.sources.base import Source


class TrickleRaw:
    """File-like body that hands out one byte per read, ``delay`` seconds apart."""

    def __init__(self, size, delay=0.0):
        self.left = size
        self.delay = delay
        self.reads = 0

    def read(self, amt=None, **kw):
        if self.left <= 0:
            return b""
        time.sleep(self.delay)
        self.left -= 1
        self.reads += 1
        return b"x"

    def close(self):
        pass


def _trickle_response(size, delay=0.0):
    resp = requests.Response()
    resp.status_code = 200
    resp.url = "https://slow.example/"
    resp.raw = TrickleRaw(size, delay)
    return resp


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        self.now += 1.0  # every look at the clock costs a second
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(http_mod.time, "monotonic", c.monotonic)
    monkeypatch.setattr(http_mod.time, "sleep", c.sleep)
    return c


@pytest.fixture
def session(monkeypatch):
    s = PoliteSession(min_delay=0)
    monkeypatch.setattr(http_mod, "check_public_url", lambda url: None)
    monkeypatch.setattr(s.robots, "can_fetch", lambda url: True)
    monkeypatch.setattr(s.robots, "crawl_delay", lambda url: None)
    return s


def test_read_body_gives_up_on_one_byte_per_read_after_deadline(clock):
    resp = _trickle_response(10_000)
    with pytest.raises(DeadlineExceeded):
        _read_body(resp, 1 << 20, deadline=clock.now + 60)
    assert resp.raw.reads < 100  # gave up instead of reading all 10 000 bytes


def test_get_raises_on_trickling_host_without_retrying(clock, session, monkeypatch):
    sent = []
    monkeypatch.setattr(session.session, "get", lambda url, **kw: sent.append(kw) or _trickle_response(10_000))
    with pytest.raises(DeadlineExceeded):
        session.get("https://slow.example/")
    assert len(sent) == 1
    assert sent[0]["timeout"] <= http_mod.REQUEST_TIMEOUT


def test_retry_after_beyond_run_deadline_is_not_slept(clock, session, monkeypatch):
    def busy(url, **kw):
        resp = requests.Response()
        resp.status_code = 503
        resp.headers["Retry-After"] = "120"
        resp.raw = TrickleRaw(0)
        return resp

    monkeypatch.setattr(session.session, "get", busy)
    session.deadline = clock.now + 50
    start = clock.now
    with pytest.raises(DeadlineExceeded):
        session.get("https://slow.example/")
    assert clock.now - start < 50


def test_no_request_starts_after_run_deadline(clock, session, monkeypatch):
    monkeypatch.setattr(session.session, "get", lambda url, **kw: pytest.fail("request sent"))
    session.deadline = clock.now - 1
    with pytest.raises(DeadlineExceeded):
        session.get("https://slow.example/")


def test_read_body_stops_on_real_trickling_socket():
    """iter_content would block for a whole 64 KiB chunk; the body must be read as bytes arrive."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def serve():
        conn, _ = srv.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
        try:
            for _ in range(1000):
                if stop.is_set():
                    break
                conn.sendall(b"x")
                time.sleep(0.01)
        except OSError:
            pass
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    resp = requests.get(f"http://127.0.0.1:{srv.getsockname()[1]}/", stream=True, timeout=5)
    t0 = time.monotonic()
    try:
        with pytest.raises(DeadlineExceeded):
            _read_body(resp, 1 << 20, deadline=t0 + 0.3)
    finally:
        stop.set()
        srv.close()
    assert time.monotonic() - t0 < 2


def test_crawl_against_stalling_host_ends_within_time_budget(monkeypatch):
    class StallSource(Source):
        id = "stall"
        name = "Stall"
        domain = "slow.example"
        country = "DE"
        news_sitemap = "https://slow.example/news.xml"

        def canonical_url(self, url):
            return url

        def discover(self, since, until):
            now = datetime.now(UTC)
            return [
                ArticleRef(url=f"https://slow.example/a/{i}", source_id=self.id, published_at=now) for i in range(5)
            ]

        def fetch(self, ref):
            self.http.get(ref.url)
            return FetchResult(ref, [], 0)

    monkeypatch.setitem(pipeline.SOURCES, "stall", StallSource)
    monkeypatch.setattr(pipeline, "RUN_DEADLINE_GRACE_S", 0.2)
    monkeypatch.setattr(http_mod, "RESPONSE_DEADLINE", 0.3)
    monkeypatch.setattr(http_mod, "check_public_url", lambda url: None)
    monkeypatch.setattr(http_mod.RobotsCache, "can_fetch", lambda self, url: True)
    monkeypatch.setattr(http_mod.RobotsCache, "crawl_delay", lambda self, url: None)
    monkeypatch.setattr(http_mod._HostThrottle, "wait", lambda self, delay: None)
    # each response would take 5 s to arrive in full
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: _trickle_response(500, 0.01))

    t0 = time.monotonic()
    summary = run(["stall"], RunOptions(dry_run=True, time_budget_s=0.5), None)
    elapsed = time.monotonic() - t0

    assert elapsed < 0.5 + 0.2 + 0.3 + 1.0
    assert summary.sources[0].articles_failed >= 1
