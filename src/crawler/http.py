"""Polite HTTP client: robots.txt check, per-host rate limit, retries with backoff."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from crawler.config import (
    HOST_MIN_DELAY,
    MAX_RESPONSE_BYTES,
    MAX_RETRIES,
    MIN_DELAY_PER_HOST,
    REQUEST_TIMEOUT,
    USER_AGENT,
)
from crawler.logging_setup import log_event
from crawler.robots import RobotsCache
from crawler.urlsafety import PublicOnlyAdapter, UnsafeURL, check_public_url, same_site

log = logging.getLogger(__name__)


class RobotsDisallowed(Exception):
    """Raised when robots.txt forbids fetching a URL. The URL is then skipped."""


class ResponseTooLarge(requests.RequestException):
    """Raised when a response body exceeds ``MAX_RESPONSE_BYTES`` (not retried)."""


def _read_body(resp: requests.Response, limit: int) -> None:
    """Read a streamed response into ``resp.content``, giving up beyond ``limit`` decoded bytes."""
    length = resp.headers.get("Content-Length", "")
    if length.isdigit() and int(length) > limit:
        resp.close()
        raise ResponseTooLarge(f"{resp.url}: Content-Length {length} exceeds {limit} bytes")
    chunks, size = [], 0
    for chunk in resp.iter_content(64 * 1024):
        size += len(chunk)
        if size > limit:
            resp.close()
            raise ResponseTooLarge(f"{resp.url}: body exceeds {limit} bytes")
        chunks.append(chunk)
    resp._content = b"".join(chunks)


class _HostThrottle:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self, delay: float) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                time.sleep(self._next_allowed - now)
            self._next_allowed = time.monotonic() + delay

    def defer(self, seconds: float) -> None:
        """No request to this host for ``seconds`` (a backoff the caller does not wait for itself)."""
        with self._lock:
            self._next_allowed = max(self._next_allowed, time.monotonic() + seconds)


class PoliteSession:
    """Wraps :class:`requests.Session`. Every request

    1. is checked against robots.txt of its host (cached per run),
    2. waits until at least ``max(min_delay, Crawl-delay)`` seconds passed since the
       previous request to the same host,
    3. is retried on network errors, 429 and 5xx with exponential backoff
       (``Retry-After`` is honoured),
    4. is read up to ``max_bytes`` (decompressed); a larger body raises :class:`ResponseTooLarge`.
    """

    def __init__(
        self,
        min_delay: float = MIN_DELAY_PER_HOST,
        user_agent: str = USER_AGENT,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.session = requests.Session()
        self.session.mount("http://", PublicOnlyAdapter())
        self.session.mount("https://", PublicOnlyAdapter())
        self.session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept-Language": "de-DE,de;q=0.9",
                # Compressed transfer (requests decodes gzip/deflate transparently).
                "Accept-Encoding": "gzip, deflate",
            }
        )
        self.min_delay = min_delay
        self.max_bytes = max_bytes
        self.robots = RobotsCache(self.session)
        self._throttles: dict[str, _HostThrottle] = {}
        self._lock = threading.Lock()
        self.request_count = 0
        # Bytes received on the wire (compressed), for the run summary.
        self.bytes_received = 0

    def _throttle(self, host: str) -> _HostThrottle:
        with self._lock:
            return self._throttles.setdefault(host, _HostThrottle())

    def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        allow_404: bool = False,
        max_retries: int = MAX_RETRIES,
    ) -> requests.Response:
        """GET with robots check, throttling and retries. Redirects are followed manually
        (max 5) so that every redirect target is checked against robots.txt as well.
        Only http(s) URLs resolving to public addresses are requested, and redirects must stay
        on the host of ``url``, a subdomain of it or a parent domain; otherwise :class:`UnsafeURL` is raised.
        ``max_retries=0`` gives up after the first failed attempt (429, 5xx, network error)."""
        current = requests.Request("GET", url, params=params).prepare().url or url
        origin = urlsplit(current).hostname or ""
        for _ in range(6):
            resp = self._get_once(current, headers=headers, max_retries=max_retries)
            if resp.is_redirect and resp.headers.get("Location"):
                current = urljoin(current, resp.headers["Location"])
                if not same_site(urlsplit(current).hostname or "", origin):
                    log_event(log, "http.redirect_refused", logging.WARNING, url=url, location=current)
                    raise UnsafeURL(f"refusing redirect from {url} to foreign host: {current}")
                continue
            if resp.status_code == 404 and allow_404:
                return resp
            resp.raise_for_status()
            return resp
        raise requests.TooManyRedirects(f"too many redirects for {url}")

    def _get_once(
        self, full_url: str, headers: dict[str, str] | None, max_retries: int = MAX_RETRIES
    ) -> requests.Response:
        check_public_url(full_url)  # before robots.txt, which is a request to the same host
        if not self.robots.can_fetch(full_url):
            log_event(log, "http.robots_disallowed", logging.WARNING, url=full_url)
            raise RobotsDisallowed(full_url)
        host = urlsplit(full_url).netloc
        delay = max(self.min_delay, HOST_MIN_DELAY.get(host, 0.0), self.robots.crawl_delay(full_url) or 0.0)
        throttle = self._throttle(host)

        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            last_attempt = attempt == max_retries
            throttle.wait(delay)
            with self._lock:
                self.request_count += 1
            try:
                resp = self.session.get(
                    full_url, headers=headers, timeout=REQUEST_TIMEOUT, allow_redirects=False, stream=True
                )
                _read_body(resp, self.max_bytes)
            except ResponseTooLarge as exc:
                log_event(log, "http.too_large", logging.WARNING, url=full_url, error=str(exc))
                raise
            except UnsafeURL as exc:  # e.g. DNS rebinding to an internal address: never retried
                log_event(log, "http.unsafe_peer", logging.WARNING, url=full_url, error=str(exc))
                raise
            except requests.RequestException as exc:
                last_exc = exc
                log_event(log, "http.error", logging.WARNING, url=full_url, attempt=attempt, error=str(exc))
                if last_attempt:  # nobody waits here any more; the host still gets its pause
                    throttle.defer(2**attempt * 2)
                else:
                    time.sleep(2**attempt * 2)
                continue
            try:  # the body is read, so the raw (compressed) byte count is final
                wire = int(resp.raw.tell())
            except (AttributeError, TypeError, ValueError):
                wire = 0
            if wire <= 0:  # urllib3 cannot always tell (e.g. chunked without compression)
                wire = int(resp.headers.get("Content-Length") or len(resp.content))
            with self._lock:
                self.bytes_received += wire
            log_event(log, "http.get", logging.DEBUG, url=full_url, status=resp.status_code, bytes=wire)
            if resp.status_code == 429 or resp.status_code >= 500:
                retry_after = resp.headers.get("Retry-After", "")
                backoff = float(retry_after) if retry_after.isdigit() else 2**attempt * 5
                log_event(
                    log,
                    "http.retry",
                    logging.WARNING,
                    url=full_url,
                    status=resp.status_code,
                    attempt=attempt,
                    backoff=backoff,
                )
                last_exc = requests.HTTPError(f"{resp.status_code} for {full_url}", response=resp)
                if last_attempt:
                    throttle.defer(min(backoff, 120))
                else:
                    time.sleep(min(backoff, 120))
                continue
            return resp
        assert last_exc is not None
        raise last_exc

    def get_json(self, url: str, **kwargs: Any) -> Any:
        """GET and decode JSON. With ``allow_404=True`` a 404 yields ``None``."""
        resp = self.get(url, **kwargs)
        if resp.status_code == 404:
            return None
        return resp.json()
