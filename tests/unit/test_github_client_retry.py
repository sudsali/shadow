"""GitHub client retry and rate-limit handling for _get and _post."""
from unittest import mock

import pytest
import requests


class _FakeResp:
    def __init__(self, status_code, headers=None, json_data=None, text=""):
        self.status_code = status_code
        self.headers = headers or {}
        self._json = json_data
        self.text = text

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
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
    return GitHubClient(_FakeCfg())


def test_5xx_then_200_retries_and_succeeds(monkeypatch, gh):
    """Transient 5xx must retry; never silently drop a posted comment."""
    from shadow import github_client as gc
    sleeps = []
    monkeypatch.setattr(gc.time, "sleep", lambda s: sleeps.append(s))
    responses = [
        _FakeResp(503),
        _FakeResp(200, json_data={"ok": True}),
    ]
    with mock.patch.object(gc.requests, "get", side_effect=responses) as get:
        result = gh._get("/repos/x/y/issues/1")
    assert result == {"ok": True}
    assert get.call_count == 2
    assert len(sleeps) == 1


def test_three_5xx_returns_none(monkeypatch, gh):
    """After max_attempts of 5xx the request fails."""
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    responses = [_FakeResp(503), _FakeResp(503), _FakeResp(503)]
    with mock.patch.object(gc.requests, "get", side_effect=responses) as get:
        result = gh._get("/repos/x/y/issues/1")
    assert result is None
    assert get.call_count == 3


def test_403_rate_limit_respects_reset(monkeypatch, gh):
    """A 403 with X-RateLimit-Remaining=0 honors X-RateLimit-Reset."""
    from shadow import github_client as gc
    sleeps = []
    monkeypatch.setattr(gc.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(gc.time, "time", lambda: 1000.0)
    responses = [
        _FakeResp(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1003"},
        ),
        _FakeResp(200, json_data={"ok": True}),
    ]
    with mock.patch.object(gc.requests, "get", side_effect=responses):
        result = gh._get("/repos/x/y/issues/1")
    assert result == {"ok": True}
    assert sleeps and sleeps[0] >= 1.0


def test_403_without_rate_limit_does_not_retry(monkeypatch, gh):
    """A 403 without X-RateLimit-Remaining=0 is a permission failure and is not retried."""
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    responses = [_FakeResp(403)]
    with mock.patch.object(gc.requests, "get", side_effect=responses) as get:
        result = gh._get("/repos/x/y/issues/1")
    assert result is None
    assert get.call_count == 1


def test_403_with_remaining_nonzero_no_retry(monkeypatch, gh):
    """A 403 with X-RateLimit-Remaining>0 is a permission failure and is not retried."""
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    responses = [_FakeResp(403, headers={"X-RateLimit-Remaining": "10"})]
    with mock.patch.object(gc.requests, "get", side_effect=responses) as get:
        result = gh._get("/repos/x/y/issues/1")
    assert result is None
    assert get.call_count == 1


def test_connection_error_retries(monkeypatch, gh):
    """ConnectionError retries up to max_attempts."""
    from shadow import github_client as gc
    sleeps = []
    monkeypatch.setattr(gc.time, "sleep", lambda s: sleeps.append(s))
    err = requests.exceptions.ConnectionError("network down")
    side_effects = [err, err, _FakeResp(200, json_data={"ok": True})]
    with mock.patch.object(gc.requests, "get", side_effect=side_effects) as get:
        result = gh._get("/repos/x/y/issues/1")
    assert result == {"ok": True}
    assert get.call_count == 3


def test_connection_error_exhausts_propagates(monkeypatch, gh):
    """Exhausted ConnectionErrors surface from _get as None."""
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    err = requests.exceptions.ConnectionError("network down")
    with mock.patch.object(gc.requests, "get", side_effect=[err, err, err]) as get:
        result = gh._get("/repos/x/y/issues/1")
    assert result is None
    assert get.call_count == 3


def test_post_5xx_is_not_resent(monkeypatch, gh):
    """A 5xx after a POST may mean the comment landed; resending would duplicate it."""
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    responses = [_FakeResp(502), _FakeResp(201, json_data={"ok": True})]
    with mock.patch.object(gc.requests, "post", side_effect=responses) as post:
        result = gh._post("/repos/x/y/issues/1/comments", {"body": "hi"})
    assert result is False
    assert post.call_count == 1


def test_max_retry_wait_is_capped(monkeypatch, gh):
    """A Reset beyond _MAX_RETRY_WAIT_SECONDS must not block act(); the failure surfaces without sleeping."""
    from shadow import github_client as gc
    sleeps = []
    monkeypatch.setattr(gc.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(gc.time, "time", lambda: 1000.0)
    responses = [
        _FakeResp(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "4600"},
        ),
        _FakeResp(200, json_data={"ok": True}),
    ]
    with mock.patch.object(gc.requests, "get", side_effect=responses):
        assert gh._get("/repos/x/y/issues/1") is None
    assert sleeps == []


def test_get_pr_files_paginates(monkeypatch, gh):
    """get_pr_files paginates at per_page=100 so PRs over 30 files are not cut to the first page."""
    page1 = [{"filename": f"f{i}.py"} for i in range(100)]
    page2 = [{"filename": f"g{i}.py"} for i in range(50)]
    calls = []

    def fake_get(path):
        calls.append(path)
        if "&page=1" in path:
            return page1
        if "&page=2" in path:
            return page2
        return []

    monkeypatch.setattr(gh, "_get", fake_get)
    files = gh.get_pr_files(42)
    assert len(files) == 150
    assert any("&page=1" in c for c in calls)
    assert any("&page=2" in c for c in calls)


def test_get_pr_files_stops_at_short_page(monkeypatch, gh):
    """A page shorter than per_page ends pagination."""
    short_page = [{"filename": "f.py"}]
    calls = []

    def fake_get(path):
        calls.append(path)
        return short_page

    monkeypatch.setattr(gh, "_get", fake_get)
    files = gh.get_pr_files(42)
    assert len(files) == 1
    assert len(calls) == 1
