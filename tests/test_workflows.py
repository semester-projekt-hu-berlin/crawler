"""CI workflows authenticate keyless only (Workload Identity Federation), never with the long-lived JSON key."""

from pathlib import Path

WORKFLOWS = sorted((Path(__file__).resolve().parent.parent / ".github" / "workflows").glob("*.yml"))


def test_no_workflow_uses_the_json_key_secret():
    assert WORKFLOWS
    for path in WORKFLOWS:
        assert "FIREBASE_SERVICE_ACCOUNT" not in path.read_text(encoding="utf-8"), path.name


def test_crawl_always_authenticates_keyless():
    text = (Path(WORKFLOWS[0]).parent / "crawl.yml").read_text(encoding="utf-8")
    step = text.split("uses: google-github-actions/auth@", 1)[0].rsplit("- name:", 1)[1]
    assert "if:" not in step
    assert "id-token: write" in text
    assert "workload_identity_provider: ${{ vars.GCP_WIF_PROVIDER }}" in text
    assert "service_account: ${{ vars.GCP_SERVICE_ACCOUNT }}" in text
