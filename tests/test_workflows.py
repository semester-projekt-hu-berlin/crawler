"""Crawl workflow: keyless auth only, and no credentials while untrusted install/build code runs."""

import re
from pathlib import Path

CRAWL_YML = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "crawl.yml"


def _crawl_steps():
    text = CRAWL_YML.read_text(encoding="utf-8")
    job = text.split("\n  crawl:\n", 1)[1]
    # each step starts with "      - " at the steps' indentation
    return re.split(r"\n      - ", job.split("\n    steps:\n", 1)[1])[1:]


def _index(steps, needle):
    hits = [i for i, step in enumerate(steps) if needle in step]
    assert len(hits) == 1, f"expected one step containing {needle!r}, found {len(hits)}"
    return hits[0]


def test_auth_runs_after_every_pip_install_and_before_crawl():
    steps = _crawl_steps()
    auth = _index(steps, "google-github-actions/auth@")
    installs = [i for i, step in enumerate(steps) if "pip install" in step]
    assert installs
    assert auth > max(installs)
    assert auth < _index(steps, "python -m crawler run")


def test_keyless_auth_is_mandatory():
    assert "FIREBASE_SERVICE_ACCOUNT" not in CRAWL_YML.read_text(encoding="utf-8")
    steps = _crawl_steps()
    auth = _index(steps, "google-github-actions/auth@")
    assert not re.search(r"^\s*if:", steps[auth], re.MULTILINE)

    check = _index(steps, "::error::")
    assert check < auth
    script = steps[check]
    assert "${{ vars.GCP_WIF_PROVIDER }}" in script
    assert "${{ vars.GCP_SERVICE_ACCOUNT }}" in script
    assert '[ -n "$GCP_WIF_PROVIDER" ]' in script
    assert '[ -n "$GCP_SERVICE_ACCOUNT" ]' in script
    assert "exit 1" in script
    assert not re.search(r"^\s*(if|continue-on-error):", script, re.MULTILINE)
