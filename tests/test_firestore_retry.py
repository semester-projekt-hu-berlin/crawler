import pytest
import requests

from crawler import firestore
from crawler.firestore import Firestore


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

    def request(self, method, url, **kwargs):
        self.calls += 1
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
