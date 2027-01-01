"""Crawl orchestration: discovery -> revisit selection -> comment fetching -> Firestore."""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import IO, Any

from crawler import quality
from crawler.budget import RESERVE_WRITES, Budget, commit_usage
from crawler.config import (
    COMMENT_OVERLAP,
    DAILY_SLOT_END_HOUR_UTC,
    FRESH_HOURS,
    MIN_REVISIT_MINUTES,
    REVISIT_DAYS,
    RUN_DEADLINE_GRACE_S,
)
from crawler.firestore import Firestore, Write
from crawler.http import PoliteSession, RobotsDisallowed
from crawler.ids import BERLIN, berlin_day
from crawler.logging_setup import log_event
from crawler.models import ArticleRef, Comment, FetchResult
from crawler.sources import SOURCES, Source
from crawler.sources.base import StreamItem, StreamSource

log = logging.getLogger(__name__)


class BudgetExhausted(Exception):
    """Raised inside a runner when the daily Firestore budget is used up."""


# Pre-moderated comments can appear this long after their timestamp (see comments_to_store).
LATE_WINDOW = timedelta(hours=3)

# Article fields the revisit logic needs (the query reads only these).
ARTICLE_STATE_FIELDS = [
    "url",
    "title",
    "publishedAt",
    "topics",
    "lastCommentCrawlAt",
    "commentCount",
    "lastCommentAt",
    "knownCommentCount",
    "commentThreadId",
]


@dataclass
class SourceStats:
    source: str
    discovered: int = 0
    revisit_candidates: int = 0
    articles_crawled: int = 0
    articles_new: int = 0
    articles_skipped_recent: int = 0
    articles_unchanged: int = 0
    articles_partial: int = 0
    articles_capped: int = 0
    articles_failed: int = 0
    comments_seen: int = 0
    comments_new: int = 0
    comments_existing: int = 0
    comments_failed: int = 0
    # Dropped before storing: too short, not German, repeated link headline, duplicate, … (see quality.py).
    comments_filtered: int = 0
    duration_s: float = 0.0
    error: str | None = None


@dataclass
class RunOptions:
    max_articles: int = 500
    # Stream sources: max posts/comments per source and run.
    max_items: int = 3000
    # Daily Firestore budget (set by run(); None in dry runs).
    budget: Budget | None = None
    # Per-source caps, see config.SOURCE_LIMITS.
    source_limits: dict[str, dict[str, int]] = field(default_factory=dict)
    since_hours: float = 48.0
    dry_run: bool = False
    time_budget_s: float | None = None
    out: IO[str] | None = None  # dry-run JSONL output (comments incl. text)
    # Drop comments that cannot carry an opinion before storing them (quality.reject_reason).
    quality_filter: bool = True


@dataclass
class RunSummary:
    started_at: str
    finished_at: str = ""
    dry_run: bool = False
    sources: list[SourceStats] = field(default_factory=list)
    http_requests: int = 0
    http_bytes: int = 0
    firestore_writes: int = 0
    firestore_reads: int = 0
    budget: dict[str, Any] = field(default_factory=dict)
    skipped_budget: bool = False

    def totals(self) -> dict[str, int]:
        keys = (
            "articles_crawled",
            "articles_new",
            "articles_unchanged",
            "comments_new",
            "comments_existing",
            "comments_filtered",
            "articles_failed",
        )
        return {k: sum(getattr(s, k) for s in self.sources) for k in keys}

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["totals"] = self.totals()
        return d

    def to_markdown(self) -> str:
        head = (
            "| source | discovered | revisit | crawled | new articles | unchanged | capped | comments seen "
            "| new comments | filtered | failed | seconds | error |\n"
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
        )
        rows = "".join(
            f"| {s.source} | {s.discovered} | {s.revisit_candidates} | {s.articles_crawled} "
            f"| {s.articles_new} | {s.articles_unchanged} | {s.articles_capped} "
            f"| {s.comments_seen} | {s.comments_new} | {s.comments_filtered} "
            f"| {s.articles_failed + s.comments_failed} "
            f"| {s.duration_s:.0f} | {s.error or ''} |\n"
            for s in self.sources
        )
        mode = " (dry run)" if self.dry_run else ""
        return (
            f"### Crawl run {self.started_at}{mode}\n\n{head}{rows}\n"
            f"HTTP requests: {self.http_requests} ({self.http_bytes / 1e6:.1f} MB on the wire), "
            f"Firestore writes: {self.firestore_writes}, Firestore document reads: {self.firestore_reads}\n"
            + (f"\nDaily budget: {json.dumps(self.budget)}\n" if self.budget else "")
            + ("\n**Skipped: daily Firestore budget exhausted.**\n" if self.skipped_budget else "")
        )


# A source whose own per-run comment cap is at least this high usually delivers many comments, so a
# run with no new comment from it hints at broken parsing (e.g. changed markup).
MANY_COMMENTS_PER_RUN = 100


def _annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def run_health(
    summary: RunSummary, off_by_default: set[str], limits: dict[str, dict[str, int]]
) -> tuple[list[str], int]:
    """GitHub warning annotations for a partly broken run, and the exit code.

    Flags sources that errored and sources whose own per-run cap is at least MANY_COMMENTS_PER_RUN
    but that stored no new comment. Sources that are off by default are ignored (also for the exit
    code). The exit code is 1 when more than a third of the remaining sources errored.
    """
    checked = [s for s in summary.sources if s.source not in off_by_default]
    lines: list[str] = []
    for s in checked:
        if s.error:
            lines.append(f"::warning title=Source failed: {s.source}::{_annotation(s.error)}")
        elif s.comments_new == 0 and limits.get(s.source, {}).get("max_comments_per_run", 0) >= MANY_COMMENTS_PER_RUN:
            lines.append(
                f"::warning title=No new comments: {s.source}::{s.source} stored no new comment "
                f"({s.articles_crawled} articles crawled, {s.comments_seen} comments seen) although it usually "
                f"delivers up to {limits[s.source]['max_comments_per_run']} per run"
            )
    failed = sum(1 for s in checked if s.error)
    return lines, 1 if failed * 3 > len(checked) else 0


def stale_sources(
    docs: dict[str, dict[str, Any] | None],
    off: set[str],
    limits: dict[str, dict[str, int]],
    now: datetime,
    hours: float,
) -> tuple[list[tuple[str, datetime]], list[str]]:
    """Sources without a new comment for more than ``hours``, and sources whose state is unknown.

    ``docs`` maps source ids to their ``sources/{id}`` documents. Checked are only sources that are
    switched on (not in ``off``, not ``enabled: false``) and whose per-run cap is at least
    MANY_COMMENTS_PER_RUN (for small sources an empty day is normal). A source without
    ``lastNewCommentAt`` (field added later, or no comment stored yet) is unknown, never stale.
    Returns ``([(id, lastNewCommentAt)], [unknown ids])``, the stale ones oldest first.
    """
    stale: list[tuple[str, datetime]] = []
    unknown: list[str] = []
    for sid, doc in docs.items():
        if sid in off or (doc is not None and doc.get("enabled", True) is False):
            continue
        if limits.get(sid, {}).get("max_comments_per_run", 0) < MANY_COMMENTS_PER_RUN:
            continue
        last = (doc or {}).get("lastNewCommentAt")
        if not isinstance(last, datetime):
            unknown.append(sid)
        elif now - last > timedelta(hours=hours):
            stale.append((sid, last))
    return sorted(stale, key=lambda item: item[1]), sorted(unknown)


def revisit_due(ref: ArticleRef, now: datetime) -> bool:
    """Back off revisits as articles age: most comments arrive in the first hours.

    * never crawled: always
    * older than REVISIT_DAYS: never
    * up to FRESH_HOURS old: if the last crawl is at least MIN_REVISIT_MINUTES ago
    * older: only in the daily slot (runs starting before DAILY_SLOT_END_HOUR_UTC) and at most
      once per day. The slot also bounds articles whose last crawl found no change (their
      ``lastCommentCrawlAt`` is not rewritten, to save writes) to one cheap count check a day.
    """
    if not ref.known or ref.last_comment_crawl_at is None:
        return True
    age = now - (ref.published_at or now)
    if age > timedelta(days=REVISIT_DAYS):
        return False
    gap = now - ref.last_comment_crawl_at
    if age <= timedelta(hours=FRESH_HOURS):
        return gap >= timedelta(minutes=MIN_REVISIT_MINUTES - 5)
    return now.hour < DAILY_SLOT_END_HOUR_UTC and gap >= timedelta(hours=12)


def revisit_window_start(now: datetime) -> datetime:
    """Oldest ``publishedAt`` the revisit query reads. Outside the daily slot only articles up to
    FRESH_HOURS old can be due (see revisit_due), so older ones are not read at all."""
    if now.hour < DAILY_SLOT_END_HOUR_UTC:
        return now - timedelta(days=REVISIT_DAYS)
    return now - timedelta(hours=FRESH_HOURS)


def priority(ref: ArticleRef, now: datetime) -> datetime:
    """Most recent activity first: the newer of publication and newest stored comment."""
    times = [t for t in (ref.published_at, ref.last_comment_at) if t is not None]
    return max(times) if times else now


def comments_to_store(result: FetchResult) -> tuple[list[Comment], list[Comment]]:
    """Split fetched comments into ``(write, check)``.

    ``write``: not stored yet for sure. First crawl: all. Revisit: those published after
    the previous crawl minus a small overlap.

    ``check``: comments that may have been released late from pre-moderation (they keep
    their original timestamp). Only when the complete list was fetched and fewer new
    comments turned up than the source's count grew: the comments of the LATE_WINDOW
    before the cutoff. The caller checks them with a Firestore read and writes only the
    missing ones, so stored comments are never re-sent.
    """
    ref = result.article
    since = ref.since(COMMENT_OVERLAP)
    if result.unchanged:
        return [], []
    if since is None:
        return result.comments, []
    if result.day_resolution:
        # Only dates are known: everything from the day of the cutoff on may be new; check by reading.
        day_start = datetime.strptime(berlin_day(since), "%Y-%m-%d").replace(tzinfo=BERLIN).astimezone(UTC)
        return [], [c for c in result.comments if c.published_at >= day_start]
    fresh = [c for c in result.comments if c.published_at >= since]
    expected = ref.expected_new(result.reported_total)
    if result.complete and expected is not None:
        found = sum(1 for c in fresh if ref.is_new_comment(c.published_at))
        if found < expected:
            late = [c for c in result.comments if since - LATE_WINDOW <= c.published_at < since]
            return fresh, late
    return fresh, []


def worth_storing(comments: list[Comment], reasons: Counter[str]) -> list[Comment]:
    """Comments that pass the content filters; the reasons of the dropped ones are counted."""
    kept = []
    for c in comments:
        reason = quality.reject_reason(c.text)
        if reason is None:
            kept.append(c)
        else:
            reasons[reason] += 1
    return kept


_FINGERPRINT_NOISE = re.compile(r"https?://\S+|[\W\d_]+")
# Shorter texts ("Guten Morgen zusammen") are legitimately posted by many people.
FINGERPRINT_MIN_CHARS = 40


def fingerprint(text: str) -> str | None:
    """Key that is equal for reposts of the same text (links, digits and punctuation ignored)."""
    key = _FINGERPRINT_NOISE.sub(" ", text.lower()).strip()
    return key if len(key) >= FINGERPRINT_MIN_CHARS else None


# Comment text is kept this long after publication; Firestore's TTL policy on comments.expiresAt deletes it.
COMMENT_RETENTION = timedelta(days=90)


def comment_doc(c: Comment, article_id: str, crawled_at: datetime) -> dict[str, Any]:
    """Firestore document for a new comment (SCHEMA.md ``comments``). No author fields."""
    return {
        "articleId": article_id,
        "sourceId": c.source_id,
        "text": c.text,
        "publishedAt": c.published_at,
        "crawledAt": crawled_at,
        "day": c.day,
        "parentId": c.parent_id,
        "upvotes": c.upvotes,
        "analyzed": False,
        "analyzedAt": None,
        "analysisVersion": None,
        "expiresAt": c.published_at + COMMENT_RETENTION,
    }


def article_doc(
    ref: ArticleRef,
    crawled_at: datetime,
    comment_count: int,
    result: FetchResult,
    last_comment_at: datetime | None,
    source_type: str = "news",
) -> dict[str, Any]:
    doc = {
        "url": ref.url,
        "sourceId": ref.source_id,
        "title": ref.title,
        "publishedAt": ref.published_at or crawled_at,
        "crawledAt": crawled_at,
        "lastCommentCrawlAt": crawled_at,
        "commentCount": comment_count,
        "topics": ref.topics[:20],
        "lastCommentAt": last_comment_at,
        "knownCommentCount": result.reported_total,
        "sourceType": source_type,
    }
    if result.thread_id:
        doc["commentThreadId"] = result.thread_id
    return doc


class SourceRunner:
    def __init__(self, source: Source, store: Firestore | None, opts: RunOptions, deadline: float | None) -> None:
        self.source = source
        self.store = store
        self.opts = opts
        self.deadline = deadline
        self.stats = SourceStats(source.id)
        self.log = logging.getLogger(f"crawler.run.{source.id}")
        self.limits = opts.source_limits.get(source.id, {})
        self.filtered: Counter[str] = Counter()

    def _ev(self, event: str, level: int = logging.INFO, **fields: Any) -> None:
        log_event(self.log, event, level, source=self.source.id, **fields)

    def budget_hit(self) -> bool:
        budget, store = self.opts.budget, self.store
        return bool(budget and store is not None and budget.should_stop(store.write_count, store.read_count))

    # -- candidate selection

    def candidates(self, now: datetime) -> list[ArticleRef]:
        src = self.source
        discovered = src.discover(now - timedelta(hours=self.opts.since_hours), now + timedelta(minutes=15))
        self.stats.discovered = len(discovered)
        by_id: dict[str, ArticleRef] = {r.id: r for r in discovered}
        if self.store is not None:
            since = revisit_window_start(now)
            try:
                rows = self.store.run_query(
                    "articles",
                    [("sourceId", "EQUAL", src.id), ("publishedAt", "GREATER_THAN_OR_EQUAL", since)],
                    order_by=[("publishedAt", "DESCENDING")],
                    limit=2000,
                    select=ARTICLE_STATE_FIELDS,
                )
            except RuntimeError as exc:  # e.g. missing composite index
                self._ev("revisit.query_failed", logging.WARNING, error=str(exc)[:300])
                rows = []
            self.stats.revisit_candidates = len(rows)
            for doc_id, fields in rows:
                ref = by_id.get(doc_id) or ArticleRef(url=fields.get("url", ""), source_id=src.id)
                self._mark_known(ref, fields)
                if ref.url and ref.id == doc_id:
                    by_id[doc_id] = ref
        refs = sorted(by_id.values(), key=lambda r: priority(r, now), reverse=True)
        due = [r for r in refs if revisit_due(r, now)]
        self.stats.articles_skipped_recent = len(refs) - len(due)
        max_new = self.limits.get("max_new_articles_per_run")
        if max_new:
            # Capped source: keep revisiting what is already tracked (complete threads), take only
            # the most relevant new articles.
            known = [r for r in due if r.known]
            new = self.source.rank_new([r for r in due if not r.known], max_new)
            self.stats.articles_capped += max(0, len(new) - max_new)
            due = known + self._confirm_new(new[:max_new], now)
        else:
            due = self._confirm_new(due, now)
        return due[: self.opts.max_articles]

    def _confirm_new(self, refs: list[ArticleRef], now: datetime) -> list[ArticleRef]:
        """Look up the articles of ``refs`` the revisit query did not return (normally the genuinely
        new ones; an article can also be older in Firestore than the feed says) and drop those that
        turn out to be tracked and not due. Only articles that are about to be crawled are read:
        a capped source discovers hundreds of articles per run and takes a handful.
        """
        unseen = {r.id: r for r in refs if not r.known}
        if self.store is None or not unseen:
            return refs
        for path, fields in self.store.batch_get([f"articles/{aid}" for aid in unseen]).items():
            if fields:
                self._mark_known(unseen[path.split("/", 1)[1]], fields)
        due = [r for r in refs if revisit_due(r, now)]
        self.stats.articles_skipped_recent += len(refs) - len(due)
        return due

    @staticmethod
    def _mark_known(ref: ArticleRef, fields: dict[str, Any]) -> None:
        ref.known = True
        ref.title = fields.get("title") or ref.title
        ref.published_at = fields.get("publishedAt") or ref.published_at
        ref.topics = fields.get("topics") or ref.topics
        ref.last_comment_crawl_at = fields.get("lastCommentCrawlAt")
        ref.comment_count = int(fields.get("commentCount") or 0)
        ref.last_comment_at = fields.get("lastCommentAt")
        known_count = fields.get("knownCommentCount")
        ref.known_comment_count = int(known_count) if known_count is not None else None
        ref.comment_thread_id = fields.get("commentThreadId")

    # -- storing

    def store_result(self, result: FetchResult, crawled_at: datetime, room: int | None = None) -> Write | None:
        """Write new comments; return the article write if anything changed (None in dry-run)."""
        ref = result.article
        fresh, check = comments_to_store(result)
        if self.opts.quality_filter:
            reasons: Counter[str] = Counter()
            fresh, check = worth_storing(fresh, reasons), worth_storing(check, reasons)
            self.filtered.update(reasons)
            self.stats.comments_filtered += sum(reasons.values())
        if check and self.store is not None:
            found = self.store.batch_get([f"comments/{c.id}" for c in check])
            missing = [c for c in check if found.get(f"comments/{c.id}") is None]
            self.stats.comments_existing += len(check) - len(missing)
            fresh = fresh + missing
        # One batch must not contain the same document twice (paged APIs can repeat items).
        to_write = list({c.id: c for c in fresh}.values())
        if room is not None and len(to_write) > room:
            # Strict cap: keep only the newest comments of this article; the older ones are skipped
            # for good (lastCommentAt moves past them), so a big thread can't blow the daily cap.
            to_write = sorted(to_write, key=lambda c: c.published_at, reverse=True)[: max(room, 0)]
            self.stats.articles_capped += 1
        if result.unchanged:
            self.stats.articles_unchanged += 1
        if not result.complete:
            self.stats.articles_partial += 1
        if self.store is None:
            if self.opts.out is not None:
                for c in to_write:
                    row = comment_doc(c, ref.id, crawled_at) | {"id": c.id, "articleUrl": ref.url}
                    self.opts.out.write(json.dumps(row, default=str, ensure_ascii=False) + "\n")
            self.stats.comments_new += len(to_write)
            self.stats.articles_new += 0 if ref.known else 1
            return None
        writes = [
            self.store.create_write(f"comments/{c.id}", comment_doc(c, ref.id, crawled_at), tag=c) for c in to_write
        ]
        res = self.store.batch_write(writes) if writes else None
        inserted = [w.tag for w in res.ok] if res else []
        existing = len(res.already_exists) if res else 0
        if res:
            self.stats.comments_new += len(inserted)
            self.stats.comments_existing += existing
            self.stats.comments_failed += len(res.failed)
            if res.failed:
                self._ev(
                    "comments.write_failed",
                    logging.ERROR,
                    article=ref.id,
                    failed=len(res.failed),
                    example=str(res.failed[0][1])[:200],
                )
                # Do not advance lastCommentCrawlAt, so the failed comments are retried next run.
                return None
        newest = max([c.published_at for c in inserted], default=None)
        last_comment_at = max([t for t in (ref.last_comment_at, newest) if t is not None], default=None)
        if not ref.known:
            # (existing > 0 only if an earlier run stored comments but died before the article write.)
            return self.store.create_write(
                f"articles/{ref.id}",
                article_doc(
                    ref, crawled_at, len(inserted) + existing, result, last_comment_at, self.source.source_type
                ),
                tag=("article", True),
            )
        # Known article: write only if something changed.
        update: dict[str, Any] = {}
        if result.reported_total is not None and result.reported_total != ref.known_comment_count:
            update["knownCommentCount"] = result.reported_total
        if inserted:
            update["lastCommentAt"] = last_comment_at
        if result.thread_id and result.thread_id != ref.comment_thread_id:
            update["commentThreadId"] = result.thread_id
        if not update:
            return None
        update["lastCommentCrawlAt"] = crawled_at
        return self.store.update_write(
            f"articles/{ref.id}",
            update,
            increments={"commentCount": len(inserted)} if inserted else None,
            tag=("article", False),
        )

    def flush_articles(self, writes: list[Write]) -> None:
        if not writes or self.store is None:
            return
        res = self.store.batch_write(writes)
        self.stats.articles_new += sum(1 for w in res.ok if w.tag == ("article", True))
        for _, status in res.failed:
            self._ev("article.write_failed", logging.ERROR, status=str(status)[:200])
        writes.clear()

    # -- main loop

    def run(self) -> SourceStats:
        t0 = time.monotonic()
        try:
            now = datetime.now(UTC)
            refs = self.candidates(now)
            log_event(
                self.log,
                "source.start",
                articles=len(refs),
                discovered=self.stats.discovered,
                revisit=self.stats.revisit_candidates,
                skipped_recent=self.stats.articles_skipped_recent,
            )
            pending: list[Write] = []
            for i, ref in enumerate(refs, 1):
                if self.deadline and time.monotonic() > self.deadline:
                    self._ev("source.time_budget_exhausted", logging.WARNING, done=i - 1)
                    break
                if self.budget_hit():
                    self._ev("budget.stop", logging.WARNING, done=i - 1, of=len(refs))
                    break
                max_comments = self.limits.get("max_comments_per_run")
                strict = bool(self.limits.get("strict"))
                if max_comments and (strict or not ref.known) and self.stats.comments_new >= max_comments:
                    self.stats.articles_capped += 1
                    continue
                crawled_at = datetime.now(UTC)
                try:
                    result = self.source.fetch(ref)
                except RobotsDisallowed:
                    self.stats.articles_failed += 1
                    continue
                except Exception as exc:  # noqa: BLE001 - one broken article must not stop the run
                    self.stats.articles_failed += 1
                    log_event(
                        self.log,
                        "article.fetch_failed",
                        logging.WARNING,
                        url=ref.url,
                        error=f"{type(exc).__name__}: {exc}"[:300],
                    )
                    continue
                self.stats.articles_crawled += 1
                self.stats.comments_seen += len(result.comments)
                room = max_comments - self.stats.comments_new if (max_comments and strict) else None
                write = self.store_result(result, crawled_at, room)
                if write is not None:
                    pending.append(write)
                if len(pending) >= 100:
                    self.flush_articles(pending)
                log_event(
                    self.log,
                    "article.done",
                    logging.DEBUG,
                    n=i,
                    url=ref.url,
                    known=ref.known,
                    comments=len(result.comments),
                    reported=result.reported_total,
                )
                if i % 25 == 0:
                    self._ev("source.progress", done=i, of=len(refs), comments_new=self.stats.comments_new)
            self.flush_articles(pending)
        except Exception as exc:  # noqa: BLE001
            self.stats.error = f"{type(exc).__name__}: {exc}"[:300]
            self._ev("source.failed", logging.ERROR, error=self.stats.error)
        self.stats.duration_s = time.monotonic() - t0
        if self.filtered:
            self._ev("comments.filtered", **self.filtered)
        self._ev("source.done", **{k: v for k, v in asdict(self.stats).items() if k != "source"})
        return self.stats


class StreamRunner:
    """Runs a :class:`StreamSource`: everything since the previous run, grouped by (pseudo-)article."""

    def __init__(self, source: StreamSource, store: Firestore | None, opts: RunOptions,
                 last_crawl_at: datetime | None) -> None:  # fmt: skip
        self.source = source
        self.store = store
        self.opts = opts
        self.last_crawl_at = last_crawl_at
        self.stats = SourceStats(source.id)
        self.log = logging.getLogger(f"crawler.run.{source.id}")

    def _ev(self, event: str, level: int = logging.INFO, **fields: Any) -> None:
        log_event(self.log, event, level, source=self.source.id, **fields)

    def window(self, now: datetime) -> datetime:
        since = now - timedelta(hours=self.opts.since_hours)
        if self.last_crawl_at is not None:
            since = max(since, self.last_crawl_at - self.source.overlap)
        return since

    def drop_noise(self, items: list[StreamItem]) -> list[StreamItem]:
        """Content filters (quality.py); social sources also lose reposts of a text already in this run."""
        reasons: Counter[str] = Counter(self.source.filtered)  # dropped by the adapter itself
        kept: list[StreamItem] = []
        seen: set[str] = set()
        social = self.source.source_type == "social"
        for item in items:
            reason = quality.reject_reason(item.comment.text) if self.opts.quality_filter else None
            key = fingerprint(item.comment.text) if social and self.opts.quality_filter and reason is None else None
            if key is not None and key in seen:
                reason = "duplicate"
            if reason is not None:
                reasons[reason] += 1
                continue
            if key is not None:
                seen.add(key)
            kept.append(item)
        self.stats.comments_filtered = sum(reasons.values())
        if reasons:
            self._ev("comments.filtered", **reasons)
        return kept

    def drop_stored(self, items: list[StreamItem]) -> list[StreamItem]:
        """Items from the overlap window may already be stored: check with a read, never re-insert."""
        if self.store is None or self.last_crawl_at is None:
            return items
        old = [i for i in items if i.comment.published_at <= self.last_crawl_at]
        if not old:
            return items
        found = self.store.batch_get([f"comments/{i.comment.id}" for i in old])
        stored = {path.split("/", 1)[1] for path, doc in found.items() if doc is not None}
        self.stats.comments_existing += len(stored)
        return [i for i in items if i.comment.id not in stored]

    def run(self) -> SourceStats:
        t0 = time.monotonic()
        try:
            now = datetime.now(UTC)
            since = self.window(now)
            max_items = self.opts.max_items
            cap = self.opts.source_limits.get(self.source.id, {}).get("max_comments_per_run")
            if cap:
                max_items = min(max_items, cap)
            budget, store = self.opts.budget, self.store
            if budget and store is not None:
                if budget.should_stop(store.write_count, store.read_count):
                    self._ev("budget.stop", logging.WARNING)
                    raise BudgetExhausted
                # roughly one write per item; keep the reserve for the article writes
                max_items = max(0, min(max_items, budget.writes_left - RESERVE_WRITES - store.write_count))
            if self.store is not None:
                self.source.prepare(self.store)
            items = self.source.fetch_since(since, now, max_items)
            self.stats.comments_seen = len(items)
            self._ev("source.start", since=since.isoformat(timespec="seconds"), items=len(items))
            self.store_items(self.drop_stored(self.drop_noise(items)), now)
        except BudgetExhausted:
            pass
        except Exception as exc:  # noqa: BLE001
            self.stats.error = f"{type(exc).__name__}: {exc}"[:300]
            self._ev("source.failed", logging.ERROR, error=self.stats.error)
        self.stats.duration_s = time.monotonic() - t0
        self._ev("source.done", **{k: v for k, v in asdict(self.stats).items() if k != "source"})
        return self.stats

    def store_items(self, items: list[StreamItem], crawled_at: datetime) -> None:
        by_article: dict[str, tuple[ArticleRef, list[Comment]]] = {}
        seen: set[str] = set()
        for item in items:
            # Paged feeds can return an item twice when new items shift the pages.
            if item.comment.id in seen:
                continue
            seen.add(item.comment.id)
            ref, comments = by_article.setdefault(item.article.id, (item.article, []))
            comments.append(item.comment)
        self.stats.articles_crawled = len(by_article)
        if self.store is None:
            for ref, comments in by_article.values():
                if self.opts.out is not None:
                    for c in comments:
                        row = comment_doc(c, ref.id, crawled_at) | {"id": c.id, "articleUrl": ref.url}
                        self.opts.out.write(json.dumps(row, default=str, ensure_ascii=False) + "\n")
                self.stats.comments_new += len(comments)
            return
        existing = self.store.batch_get([f"articles/{aid}" for aid in by_article])
        article_writes: list[Write] = []
        for aid, (ref, comments) in by_article.items():
            res = self.store.batch_write(
                [self.store.create_write(f"comments/{c.id}", comment_doc(c, aid, crawled_at), tag=c) for c in comments]
            )
            inserted = [w.tag for w in res.ok]
            self.stats.comments_new += len(inserted)
            self.stats.comments_existing += len(res.already_exists)
            self.stats.comments_failed += len(res.failed)
            if res.failed:
                self._ev("comments.write_failed", logging.ERROR, article=aid, failed=len(res.failed))
            doc = existing.get(f"articles/{aid}")
            if not inserted and doc is not None:
                continue
            newest = max(c.published_at for c in comments)
            if doc is None:
                # already_exists > 0 only if an earlier run stored comments but failed before the article write
                fake = FetchResult(ref, comments, None)
                count = len(inserted) + len(res.already_exists)
                article_writes.append(self.store.create_write(
                    f"articles/{aid}",
                    article_doc(ref, crawled_at, count, fake, newest, self.source.source_type),
                    tag=("article", True),
                ))  # fmt: skip
            else:
                newest = max(c.published_at for c in inserted)
                last = max(t for t in (doc.get("lastCommentAt"), newest) if t is not None)
                article_writes.append(self.store.update_write(
                    f"articles/{aid}", {"lastCommentCrawlAt": crawled_at, "lastCommentAt": last},
                    increments={"commentCount": len(inserted)}, tag=("article", False),
                ))  # fmt: skip
        if article_writes:
            res = self.store.batch_write(article_writes)
            self.stats.articles_new += sum(1 for w in res.ok if w.tag == ("article", True))


def sync_sources(
    store: Firestore, sources: list[Source | StreamSource]
) -> tuple[list[Source | StreamSource], dict[str, dict[str, Any] | None]]:
    """Create/refresh ``sources/{id}`` docs; return the enabled sources and the docs."""
    docs = store.batch_get([f"sources/{s.id}" for s in sources])
    writes: list[Write] = []
    enabled: list[Source] = []
    for s in sources:
        doc = docs.get(f"sources/{s.id}")
        if doc is None:
            writes.append(
                store.create_write(
                    f"sources/{s.id}", s.source_doc() | {"enabled": True, "commentCount": 0, "lastCrawlAt": None}
                )
            )
            enabled.append(s)
        else:
            changed = {k: v for k, v in s.source_doc().items() if doc.get(k) != v}
            if changed:
                writes.append(store.update_write(f"sources/{s.id}", changed))
            if doc.get("enabled", True):
                enabled.append(s)
            else:
                log_event(log, "source.disabled", source=s.id)
    if writes:
        store.batch_write(writes)
    return enabled, docs


def finalize(store: Firestore, stats: list[SourceStats], all_source_count: int) -> None:
    now = datetime.now(UTC)
    writes = [
        store.update_write(
            f"sources/{s.source}",
            {"lastCrawlAt": now} | ({"lastNewCommentAt": now} if s.comments_new else {}),
            increments={"commentCount": s.comments_new} if s.comments_new else None,
        )
        for s in stats
        if s.error is None
    ]
    writes.append(
        store.update_write(
            "meta/stats",
            {"lastCrawlAt": now, "sources": all_source_count},
            increments={"comments": sum(s.comments_new for s in stats), "articles": sum(s.articles_new for s in stats)},
        )
    )
    res = store.batch_write(writes)
    for _, status in res.failed:
        log_event(log, "finalize.write_failed", logging.ERROR, status=str(status)[:200])


def run(source_ids: list[str], opts: RunOptions, store: Firestore | None) -> RunSummary:
    summary = RunSummary(started_at=datetime.now(UTC).isoformat(timespec="seconds"), dry_run=opts.dry_run)
    http = PoliteSession()
    sources = [SOURCES[sid](http) for sid in source_ids]
    docs: dict[str, dict[str, Any] | None] = {}
    if store is not None:
        opts.budget = Budget.load(store)
        if opts.budget.exhausted:
            log_event(log, "budget.exhausted", logging.WARNING, **opts.budget.summary(0, 0),
                      message="daily Firestore budget used up, skipping this run")  # fmt: skip
            summary.skipped_budget = True
            summary.budget = opts.budget.summary(store.write_count, store.read_count)
            summary.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
            return summary
        sources, docs = sync_sources(store, sources)
    deadline = time.monotonic() + opts.time_budget_s if opts.time_budget_s else None
    if deadline is not None:
        http.deadline = deadline + RUN_DEADLINE_GRACE_S
    runners: list[SourceRunner | StreamRunner] = []
    for s in sources:
        if isinstance(s, StreamSource):
            doc = docs.get(f"sources/{s.id}") or {}
            runners.append(StreamRunner(s, store, opts, doc.get("lastCrawlAt")))
        else:
            runners.append(SourceRunner(s, store, opts, deadline))
    try:
        # One worker per source: sources live on different hosts, each host is still rate limited.
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(runners)))) as pool:
            summary.sources = list(pool.map(lambda r: r.run(), runners))
        if store is not None:
            try:
                finalize(store, summary.sources, len(SOURCES))
            except Exception as e:
                log_event(log, "finalize.failed", logging.ERROR, error=str(e)[:200])
    finally:
        # The budget is the cost guard: record this run's usage even if the run or finalize failed.
        if store is not None:
            # +1 write and +1 read for the budget update itself
            run_writes, run_reads = store.write_count + 1, store.read_count + 1
            try:
                commit_usage(store, run_writes, run_reads)
            except Exception as e:
                log_event(log, "budget.update_failed", logging.ERROR, writes=run_writes, reads=run_reads,
                          error=str(e)[:200])  # fmt: skip
            summary.firestore_writes = store.write_count
            summary.firestore_reads = store.read_count
            if opts.budget is not None:
                summary.budget = opts.budget.summary(run_writes, run_reads)
    summary.http_requests = http.request_count
    summary.http_bytes = http.bytes_received
    summary.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
    return summary
