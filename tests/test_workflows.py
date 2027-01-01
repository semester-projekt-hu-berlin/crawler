"""Crawl workflow: keyless auth only, and no credentials while untrusted install/build code runs."""

import re
from pathlib import Path

CRAWL_YML = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "crawl.yml"


def _crawl_steps():
    text = CRAWL_YML.read_text(encoding="utf-8")
    job = text.split("\n  crawl:\n", 1)[1]
    # each step starts with "      - " at the steps' indentation
    return re.split(r"\n      - ", job.split("\n    steps:\n", 1)[1])[1:]


def _alert_job():
    text = CRAWL_YML.read_text(encoding="utf-8")
    assert "\n  alert:\n" in text, "crawl.yml has no alert job"
    job = text.split("\n  alert:\n", 1)[1]
    # the job ends where the next top-level job starts
    return re.split(r"\n  \S", job, maxsplit=1)[0]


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


def test_alert_opens_one_issue_only_when_the_crawl_fails():
    job = _alert_job()
    assert re.search(r"^    needs: crawl$", job, re.MULTILINE)
    assert "if: ${{ always() && (needs.crawl.result == 'failure' || needs.crawl.outputs.stale == 'true') }}" in job
    assert re.search(r"^    permissions:\n      issues: write$", job, re.MULTILINE)
    # reuses the open issue instead of opening one per failure
    assert "gh issue list --state open" in job
    assert 'gh issue comment "$number"' in job
    assert 'gh issue create --title "$TITLE"' in job


def test_stale_check_runs_after_the_crawl_and_feeds_the_alert_issue():
    steps = _crawl_steps()
    check = _index(steps, "python -m crawler check-stale")
    assert check > _index(steps, "python -m crawler run")
    assert check > _index(steps, "google-github-actions/auth@")
    script = steps[check]
    assert re.search(r"^        id: stale$", script, re.MULTILINE)
    assert '--hours "$STALE_HOURS"' in script
    # exit 3 (stale) marks the output, any other failure of the check fails the job
    assert (
        '3) echo "::warning title=Stale sources::See the job summary." ; echo "stale=true" >> "$GITHUB_OUTPUT"'
        in script
    )
    assert '*) exit "$code"' in script
    assert not re.search(r"^\s*continue-on-error:", script, re.MULTILINE)

    text = CRAWL_YML.read_text(encoding="utf-8")
    assert "    outputs:\n      stale: ${{ steps.stale.outputs.stale }}\n" in text.split("\n  crawl:\n", 1)[1]
    job = _alert_job()
    # a stale source opens its own issue, separate from the failed-run issue
    assert (
        "TITLE: ${{ needs.crawl.result == 'failure' && 'Crawl run failed' "
        "|| 'Crawl sources stopped delivering new comments' }}" in job
    )


def test_alert_issue_body_holds_only_the_run_url():
    job = _alert_job()
    bodies = re.findall(r'^\s*body="([^"]*)"$', job, re.MULTILINE)
    assert len(bodies) == 1
    body = bodies[0]
    assert "$run_url" in body
    # only the run link is interpolated: no log output, step outputs or other variables
    assert re.findall(r"\$\{?\w+", body) == ["$run_url"]
    assert "${{" not in body
    assert re.search(
        r'^\s*run_url="\$GITHUB_SERVER_URL/\$GITHUB_REPOSITORY/actions/runs/\$GITHUB_RUN_ID"$',
        job,
        re.MULTILINE,
    )
    assert not re.search(r"--body-file|gh run view|--log", job)
