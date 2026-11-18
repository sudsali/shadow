"""post_pr_review pins the review to the analyzed commit via commit_id.

Without it GitHub stamps the current head, so a push between analyze and act mismatches review and commit.
"""
from unittest import mock

import pytest
import requests


class _FakeResp:
    def __init__(self, status_code, json_data=None):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = ""
    def json(self):
        return self._json


class _FakeCfg:
    github_token = "x"
    repo = "owner/repo"
    github_api_timeout = 1
    dry_run = False
    codebase_src_dir = "."
    codebase_file_ext = ".py"


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv("GITHUB_WORKSPACE", "/tmp")
    from shadow.github_client import GitHubClient
    g = GitHubClient(_FakeCfg())
    # Stubbed so the test sees only the POST payload.
    monkeypatch.setattr(g, "_get_valid_diff_lines", lambda number: {})
    return g


def _capture_post(monkeypatch):
    """Patch requests.post to capture the payload and return 201."""
    captured = {}
    from shadow import github_client as gc

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["payload"] = json
        return _FakeResp(201, {"id": 1})

    monkeypatch.setattr(gc, "_retry_request", lambda fn, **_: fn())
    monkeypatch.setattr(gc.requests, "post", fake_post)
    return captured


def test_commit_id_included_when_provided(monkeypatch, gh):
    captured = _capture_post(monkeypatch)
    sha = "d70885e0befc1f30eb77620fd563376093e85cea"
    gh.post_pr_review(722, "No issues found.\n<!-- deequ-bot:clean -->", [],
                      event="COMMENT", commit_id=sha)
    assert captured["payload"]["commit_id"] == sha
    assert "/pulls/722/reviews" in captured["url"]


def test_commit_id_omitted_when_empty(monkeypatch, gh):
    # Sending "" would be rejected; omitting the key makes GitHub use the current head.
    captured = _capture_post(monkeypatch)
    gh.post_pr_review(722, "body", [], event="COMMENT", commit_id="")
    assert "commit_id" not in captured["payload"]


def test_commit_id_default_is_omitted(monkeypatch, gh):
    captured = _capture_post(monkeypatch)
    gh.post_pr_review(722, "body", [], event="COMMENT")
    assert "commit_id" not in captured["payload"]


def test_dry_run_skips_post_entirely(monkeypatch):
    monkeypatch.setenv("GITHUB_WORKSPACE", "/tmp")
    from shadow.github_client import GitHubClient
    cfg = _FakeCfg()
    cfg.dry_run = True
    g = GitHubClient(cfg)
    from shadow import github_client as gc
    with mock.patch.object(gc.requests, "post") as post:
        assert g.post_pr_review(1, "b", [], commit_id="abc") is True
        post.assert_not_called()


def test_422_falls_back_to_comment(monkeypatch, gh):
    # A force-push can strand the analyzed SHA, so GitHub 422s; the feedback must still land.
    from shadow import github_client as gc
    monkeypatch.setattr(gc, "_retry_request", lambda fn, **_: fn())
    monkeypatch.setattr(gc.requests, "post",
                        lambda *a, **k: _FakeResp(422, {"message": "Commit is not part of the pull request"}))
    posted = {}
    monkeypatch.setattr(gh, "_post",
                        lambda path, payload: posted.update(path=path, body=payload.get("body")) or True)
    ok = gh.post_pr_review(722, "No issues found.\n<!-- deequ-bot:clean -->", [],
                           event="COMMENT", commit_id="staleSHA")
    assert ok is True
    assert "/issues/722/comments" in posted["path"]
    assert "deequ-bot:clean" in posted["body"]
