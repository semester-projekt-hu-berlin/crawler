"""python -m crawler check-stale: read-only, exit code 3 when a busy enabled source went quiet."""

from datetime import UTC, datetime, timedelta

import pytest

from crawler import cli
from crawler.sources import SOURCES


class ReadOnlyStore:
    def __init__(self, docs):
        self.docs = docs

    def batch_get(self, paths):
        return {p: self.docs.get(p) for p in paths}

    def batch_write(self, writes):
        raise AssertionError("check-stale must not write")


@pytest.fixture
def store(monkeypatch):
    holder = ReadOnlyStore({})
    monkeypatch.setattr("crawler.firestore.Firestore", lambda: holder)
    monkeypatch.setattr(cli, "source_limits", lambda: {sid: {"max_comments_per_run": 500} for sid in SOURCES})
    monkeypatch.setattr(cli, "DISABLED_SOURCES", set())
    monkeypatch.setattr(cli, "DEFAULT_DISABLED_SOURCES", set())
    return holder


def test_exits_with_stale_code_and_lists_the_source(store, capsys):
    now = datetime.now(UTC)
    fresh = {"lastNewCommentAt": now - timedelta(hours=1)}
    store.docs = {f"sources/{sid}": fresh for sid in SOURCES}
    store.docs["sources/taz"] = {"lastNewCommentAt": now - timedelta(hours=30)}
    assert cli.main(["check-stale", "--hours", "24"]) == cli.STALE_EXIT_CODE
    assert "- taz: last new comment" in capsys.readouterr().out


def test_missing_field_is_unknown_not_stale(store, capsys):
    store.docs = {f"sources/{sid}": {"lastCrawlAt": datetime.now(UTC)} for sid in SOURCES}
    assert cli.main(["check-stale", "--hours", "24"]) == 0
    out = capsys.readouterr().out
    assert "None." in out
    assert "Not checked yet" in out
