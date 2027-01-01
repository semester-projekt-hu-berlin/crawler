from datetime import UTC, datetime, timedelta

import pytest
import requests
import urllib3

from crawler import firestore
from crawler.firestore import Firestore
from crawler.models import ArticleRef, Comment, FetchResult
from crawler.pipeline import RunOptions, SourceRunner
from tests.test_pipeline import FakeSource


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else []
        self.text = ""
        self.content = b"x"

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, outcomes, store_ref):
        self.outcomes = list(outcomes)
        self.store_ref = store_ref
        self.calls = 0
        self.lock_held = []
        self.urls = []

    def request(self, method, url, **kwargs):
        self.calls += 1
        self.urls.append(url)
        self.lock_held.append(self.store_ref[0]._lock.locked())
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(firestore.time, "sleep", lambda s: None)


def make_store(outcomes):
    ref = []
    session = FakeSession(outcomes, ref)
    store = Firestore(project="p", database="d", session=session)
    ref.append(store)
    return store, session


def test_retries_connection_error_then_succeeds():
    payload = [{"missing": "projects/p/databases/d/documents/a/b"}]
    store, session = make_store([requests.ConnectionError("reset"), FakeResponse(payload=payload)])
    assert store.batch_get(["a/b"]) == {"a/b": None}
    assert session.calls == 2


def test_retries_timeout_and_raises_after_last_attempt():
    store, session = make_store([requests.Timeout("slow")] * 6)
    with pytest.raises(requests.Timeout):
        store.batch_get(["a/b"])
    assert session.calls == 6


def test_lock_not_held_during_request():
    store, session = make_store([FakeResponse(payload=[])])
    store.batch_get(["a/b"])
    assert session.lock_held == [False]


def increment_write(store):
    return store.update_write("meta/stats", {"lastCrawlAt": 1}, increments={"comments": 3})


def connect_refused():
    reason = urllib3.exceptions.NewConnectionError(None, "refused")
    return requests.ConnectionError(urllib3.exceptions.MaxRetryError(None, "/", reason))


def test_write_read_timeout_is_not_resent_and_reported_failed():
    # The server may have applied the increment before the response got lost: a resend would double-count.
    store, session = make_store([requests.ReadTimeout("slow"), FakeResponse(payload={"status": [{}]})])
    w = increment_write(store)
    res = store.batch_write([w])
    assert session.calls == 1
    assert res.ok == [] and [x for x, _ in res.failed] == [w]
    assert res.failed[0][1]["code"] == firestore.UNKNOWN


@pytest.mark.parametrize("status", [500, 502, 504])
def test_write_ambiguous_server_error_is_not_resent(status):
    store, session = make_store([FakeResponse(status), FakeResponse(payload={"status": [{}]})])
    res = store.batch_write([increment_write(store)])
    assert session.calls == 1
    assert len(res.failed) == 1 and res.ok == []


def test_write_connection_reset_after_send_is_not_resent():
    store, session = make_store([requests.ConnectionError("reset by peer"), FakeResponse(payload={"status": [{}]})])
    res = store.batch_write([increment_write(store)])
    assert session.calls == 1
    assert len(res.failed) == 1


@pytest.mark.parametrize(
    "first",
    [FakeResponse(429), FakeResponse(503), requests.ConnectTimeout("connect"), connect_refused()],
    ids=["429", "503", "connect-timeout", "connection-refused"],
)
def test_write_not_sent_is_still_retried(first):
    store, session = make_store([first, FakeResponse(payload={"status": [{}]})])
    w = increment_write(store)
    res = store.batch_write([w])
    assert session.calls == 2
    assert res.ok == [w] and res.failed == []


def test_reads_still_retry_500_and_read_timeout():
    payload = [{"missing": "projects/p/databases/d/documents/a/b"}]
    store, session = make_store([requests.ReadTimeout("slow"), FakeResponse(500), FakeResponse(payload=payload)])
    assert store.batch_get(["a/b"]) == {"a/b": None}
    assert session.calls == 3


def test_ambiguous_comment_insert_is_reported_failed_and_keeps_article_due():
    # Before the fix the insert was resent, came back ALREADY_EXISTS and the article's
    # lastCommentAt/commentCount were silently never advanced. Now the chunk is reported as failed,
    # so lastCommentCrawlAt stays put and the next run checks these comments again.
    now = datetime.now(UTC).replace(microsecond=0)
    already = {"status": [{"code": firestore.ALREADY_EXISTS}]}
    store, session = make_store([requests.ReadTimeout("slow"), FakeResponse(payload=already)])
    ref = ArticleRef(
        url="https://fake.example/a/1",
        source_id="fake",
        known=True,
        last_comment_crawl_at=now - timedelta(hours=2),
        comment_count=1,
    )
    comment = Comment("fake", "9", "Ein Text", now - timedelta(minutes=5), None, 1)
    runner = SourceRunner(FakeSource([[comment]]), store, RunOptions(), None)
    article_write = runner.store_result(FetchResult(ref, [comment], 2), now)
    assert session.calls == 1
    assert article_write is None
    assert runner.stats.comments_failed == 1
    assert runner.stats.comments_existing == 0 and runner.stats.comments_new == 0
