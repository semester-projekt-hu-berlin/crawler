"""robots.txt handling.

Every URL must be allowed by two checks:

1. :mod:`urllib.robotparser` from the standard library, and
2. our own RFC 9309 evaluation. The standard library only supports plain prefix
   rules, but almost every news site uses wildcards (``Disallow: /*comment/``,
   ``Disallow: */comment-thread?``), and its path normalisation differs between
   Python versions. We therefore also parse the groups ourselves: ``*`` matches
   any sequence, ``$`` anchors the end, the longest matching rule wins and
   ``Allow`` wins a tie.

   One of those differences is not a restriction but a bug: up to Python 3.12 the standard
   library drops an empty query string from a rule, so ``Disallow: /?`` (the home page with any
   query string) becomes ``Disallow: /`` (everything). Such rules are therefore evaluated by
   our own parser only (``_stdlib_lines``), which gives the same answer on every Python version.

Fetch outcomes (RFC 9309, section 2.3.1):

* 2xx: parse and obey.
* 4xx ("unavailable"): the crawler may access any resource on that host.
* 5xx / network error ("unreachable"): assume complete disallow.

Redirects are followed up to five times (section 2.3.1.2); more count as unreachable. Only the first
``ROBOTS_MAX_BYTES`` (512 KiB, section 2.5 asks for a parsing limit of at least 500 KiB) of the
decompressed file are read and parsed; the rest is ignored.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import urllib.robotparser
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import requests

from crawler.config import REQUEST_TIMEOUT, ROBOTS_AGENT, USER_AGENT
from crawler.logging_setup import log_event
from crawler.urlsafety import check_public_url

log = logging.getLogger(__name__)

# RFC 9309 section 2.5: crawlers parse at least 500 KiB; anything after the limit is ignored.
ROBOTS_MAX_BYTES = 512 * 1024
# RFC 9309 section 2.3.1.2: follow at least five consecutive redirects.
ROBOTS_MAX_REDIRECTS = 5


def _read_capped(resp: requests.Response, limit: int) -> tuple[str, bool]:
    """Decoded text of the first ``limit`` (decompressed) bytes of a streamed response, cut at the last
    complete line when truncated, and whether it was truncated."""
    chunks, size, truncated = [], 0, False
    try:
        for chunk in resp.iter_content(64 * 1024):
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                truncated = True
                break
    finally:
        resp.close()
    body = b"".join(chunks)
    if truncated:
        body = body[:limit]
        cut = max(body.rfind(b"\n"), body.rfind(b"\r"))
        if cut >= 0:
            body = body[: cut + 1]
    encoding = resp.encoding if resp.encoding and "charset" in resp.headers.get("Content-Type", "").lower() else None
    try:
        return body.decode(encoding or "utf-8", errors="replace"), truncated
    except LookupError:  # unknown charset name
        return body.decode("utf-8", errors="replace"), truncated


def _glob_match(segments: list[str], anchored: bool, path: str) -> bool:
    """Whether ``path`` matches a rule split at its ``*`` wildcards, without backtracking.

    The first segment must be a prefix; every later segment is matched at its leftmost occurrence
    after the previous one (the leftmost match is always safe for ``*``-only globs). An anchored
    rule's last segment must end the path. Each segment is searched once, so rules with many
    wildcards cannot backtrack catastrophically like the former ``.*`` regexes could.
    """
    first, *rest = segments
    if not rest:
        return path == first if anchored else path.startswith(first)
    if not path.startswith(first):
        return False
    pos = len(first)
    *middle, last = rest
    for segment in middle:
        found = path.find(segment, pos)
        if found < 0:
            return False
        pos = found + len(segment)
    if anchored:
        return len(path) - pos >= len(last) and path.endswith(last)
    return path.find(last, pos) >= 0


@dataclass
class _Rule:
    pattern: str
    allow: bool

    def __post_init__(self) -> None:
        self.anchored = self.pattern.endswith("$")
        self.segments = (self.pattern[:-1] if self.anchored else self.pattern).split("*")

    def matches(self, path: str) -> bool:
        return _glob_match(self.segments, self.anchored, path)


def _parse_groups(text: str) -> list[tuple[list[str], list[tuple[str, str]]]]:
    """Split robots.txt into groups ``(user_agents, [(field, value), ...])`` (RFC 9309 section 2.1)."""
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key in ("user-agent", "useragent"):
            if rules:  # a user-agent line after rules starts a new group
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.lower())
        elif key in ("allow", "disallow", "crawl-delay") and agents:
            rules.append((key, value))
    if agents:
        groups.append((agents, rules))
    return groups


def _stdlib_lines(text: str) -> list[str]:
    """robots.txt lines for :mod:`urllib.robotparser`, without the rules it reads wrongly.

    A rule path that ends in ``?`` loses the ``?`` in Python <= 3.12 (``Disallow: /?`` blocks the
    whole site there, ``Disallow: /search?`` also ``/searching``); Python 3.13 reads it correctly.
    These rules stay in force through :class:`RobotsPolicy`'s own RFC 9309 matching.
    """
    lines = []
    for raw in text.splitlines():
        key, sep, value = raw.split("#", 1)[0].partition(":")
        if sep and key.strip().lower() in ("allow", "disallow") and unquote(value.strip()).endswith("?"):
            continue
        lines.append(raw)
    return lines


class RobotsPolicy:
    """Rules of one host for our user agent.

    Groups naming our product token win; otherwise the ``*`` groups apply (several
    matching groups are merged, as RFC 9309 requires). In addition, the URL must
    be allowed by :mod:`urllib.robotparser` (it cannot evaluate wildcards, so it
    only ever adds restrictions, never removes them).
    """

    def __init__(self, text: str | None, *, allow_all: bool = False, disallow_all: bool = False) -> None:
        self.allow_all = allow_all
        self.disallow_all = disallow_all
        self.rules: list[_Rule] = []
        self.crawl_delay: float | None = None
        self._stdlib: urllib.robotparser.RobotFileParser | None = None
        if text is None:
            return
        groups = _parse_groups(text)
        token = ROBOTS_AGENT.lower()
        selected = [rules for agents, rules in groups if token in agents]
        if not selected:
            selected = [rules for agents, rules in groups if "*" in agents]
        for rules in selected:
            for key, value in rules:
                if key == "crawl-delay":
                    with contextlib.suppress(ValueError):
                        self.crawl_delay = max(self.crawl_delay or 0.0, float(value))
                elif value:  # an empty "Disallow:" allows everything and adds no rule
                    pattern = value if value.startswith(("/", "*")) else "/" + value
                    self.rules.append(_Rule(unquote(pattern), key == "allow"))
        self._stdlib = urllib.robotparser.RobotFileParser()
        self._stdlib.parse(_stdlib_lines(text))

    def can_fetch(self, url: str) -> bool:
        if self.disallow_all:
            return False
        if self.allow_all:
            return True
        if self._stdlib is not None and not self._stdlib.can_fetch(ROBOTS_AGENT, url):
            return False
        parts = urlsplit(url)
        path = unquote(parts.path or "/") + (f"?{unquote(parts.query)}" if parts.query else "")
        best: _Rule | None = None
        for rule in self.rules:
            if not rule.matches(path):
                continue
            if (
                best is None
                or len(rule.pattern) > len(best.pattern)
                or (len(rule.pattern) == len(best.pattern) and rule.allow and not best.allow)
            ):
                best = rule
        return True if best is None else best.allow


class RobotsCache:
    """Fetches and caches robots.txt per scheme+host for the lifetime of a run."""

    def __init__(self, session: requests.Session | None = None) -> None:
        self._session = session or requests.Session()
        self._policies: dict[str, RobotsPolicy] = {}
        self._origin_locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()  # guards the two dicts only, never held during a fetch

    def policy(self, url: str) -> RobotsPolicy:
        parts = urlsplit(url)
        key = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            policy = self._policies.get(key)
            if policy is not None:
                return policy
            origin_lock = self._origin_locks.setdefault(key, threading.Lock())
        # One fetch per origin; other origins are not blocked by a slow host.
        with origin_lock:
            with self._lock:
                policy = self._policies.get(key)
            if policy is None:
                policy = self._fetch(key)
                with self._lock:
                    self._policies[key] = policy
                    self._origin_locks.pop(key, None)
            return policy

    def _fetch(self, origin: str) -> RobotsPolicy:
        robots_url = f"{origin}/robots.txt"
        current = robots_url
        try:
            for _ in range(ROBOTS_MAX_REDIRECTS + 1):
                resp = self._session.get(
                    current,
                    headers={"User-Agent": USER_AGENT},
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=False,
                    stream=True,
                )
                if not (resp.is_redirect and resp.headers.get("Location")):
                    break
                resp.close()
                current = urljoin(current, resp.headers["Location"])
                check_public_url(current)
            else:
                raise requests.TooManyRedirects(f"more than {ROBOTS_MAX_REDIRECTS} redirects")
            if resp.status_code < 400:
                text, truncated = _read_capped(resp, ROBOTS_MAX_BYTES)
            else:
                resp.close()
        except requests.RequestException as exc:
            log_event(log, "robots.unreachable", logging.WARNING, url=robots_url, error=str(exc))
            return RobotsPolicy(None, disallow_all=True)
        if resp.status_code >= 500:
            log_event(log, "robots.unreachable", logging.WARNING, url=robots_url, status=resp.status_code)
            return RobotsPolicy(None, disallow_all=True)
        if resp.status_code >= 400:
            log_event(log, "robots.unavailable", url=robots_url, status=resp.status_code, rule="RFC 9309: allow")
            return RobotsPolicy(None, allow_all=True)
        if truncated:
            log_event(log, "robots.truncated", logging.WARNING, url=robots_url, limit=ROBOTS_MAX_BYTES)
        policy = RobotsPolicy(text)
        log_event(log, "robots.loaded", url=robots_url, rules=len(policy.rules), crawl_delay=policy.crawl_delay)
        return policy

    def can_fetch(self, url: str) -> bool:
        return self.policy(url).can_fetch(url)

    def crawl_delay(self, url: str) -> float | None:
        return self.policy(url).crawl_delay
