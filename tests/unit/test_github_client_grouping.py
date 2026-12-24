"""Grouped review comments preserve the standalone GitHub delivery paths."""
from copy import deepcopy

import pytest


class _Cfg:
    github_token, repo, github_api_timeout, dry_run = "x", "o/r", 1, False
    codebase_src_dir, codebase_file_ext = ".", ".py"


class _Resp:
    text = "rejected"

    def __init__(self, status_code):
        self.status_code = status_code


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv("GITHUB_WORKSPACE", "/tmp")
    from shadow.github_client import GitHubClient
    return GitHubClient(_Cfg())


def _post(monkeypatch, gh, comments, valid_lines, status=201):
    from shadow import github_client as gc

    captured = {}
    monkeypatch.setattr(gh, "_get_valid_diff_lines", lambda _number: valid_lines)
    monkeypatch.setattr(gc, "_retry_request", lambda fn, **_kwargs: fn())

    def post_review(_url, headers=None, json=None, timeout=None):
        captured["review"] = json
        return _Resp(status)

    monkeypatch.setattr(gc.requests, "post", post_review)
    monkeypatch.setattr(
        gh,
        "_post",
        lambda _path, payload: captured.update(fallback=payload) or True,
    )
    assert gh.post_pr_review(7, "summary", deepcopy(comments)) is True
    return captured


def _entries():
    a = {"file": "a.py", "line": 1, "comment": "A", "order": 0}
    b = {"file": "b.py", "line": 2, "comment": "B", "order": 1}
    c = {"file": "c.py", "line": 3, "comment": "C", "order": 2}
    group = {
        "file": "a.py",
        "line": 1,
        "comment": "A and C",
        "order": 0,
        "standalone": [a, c],
    }
    return a, b, c, group


def test_grouped_and_ungrouped_delivery_are_equivalent(monkeypatch, gh):
    a, b, c, group = _entries()
    valid = {"a.py": {1}, "b.py": {2}, "c.py": {3}}

    plain = _post(monkeypatch, gh, [a, b, c], valid)
    grouped = _post(monkeypatch, gh, [group, b], valid)
    assert grouped["review"]["body"] == plain["review"]["body"]
    assert [item["body"] for item in grouped["review"]["comments"]] == ["A and C", "B"]
    assert grouped["review"]["comments"][1:] == plain["review"]["comments"][1:2]

    plain_fallback = _post(monkeypatch, gh, [a, b, c], valid, status=422)
    grouped_fallback = _post(monkeypatch, gh, [group, b], valid, status=422)
    assert grouped_fallback["fallback"]["body"] == plain_fallback["fallback"]["body"]


def test_one_invalid_member_splits_the_whole_group(monkeypatch, gh):
    a, b, c, group = _entries()
    valid = {"a.py": {1}, "b.py": {2}}

    plain = _post(monkeypatch, gh, [a, b, c], valid)
    grouped = _post(monkeypatch, gh, [group, b], valid)
    assert grouped["review"] == plain["review"]
    assert [item["body"] for item in grouped["review"]["comments"]] == ["A", "B"]
    assert "`c.py:3` — C" in grouped["review"]["body"]
    assert "A and C" not in grouped["review"]["body"]


def test_invalid_group_location_splits_valid_members(monkeypatch, gh):
    a, b, c, group = _entries()
    group.update(file="not-in-diff.py", line=99)
    valid = {"a.py": {1}, "b.py": {2}, "c.py": {3}}

    plain = _post(monkeypatch, gh, [a, b, c], valid)
    grouped = _post(monkeypatch, gh, [group, b], valid)
    assert grouped["review"] == plain["review"]


def test_interleaved_group_members_keep_projection_order_in_bodies(monkeypatch, gh):
    _a, b, _c, group = _entries()
    captured = _post(monkeypatch, gh, [group, b], {}, status=422)

    review_body = captured["review"]["body"]
    fallback_body = captured["fallback"]["body"]
    for body in (review_body, fallback_body):
        assert body.index("`a.py:1` — A") < body.index("`b.py:2` — B")
        assert body.index("`b.py:2` — B") < body.index("`c.py:3` — C")


def test_text_mode_payload_and_bodies_match_current_output(monkeypatch, gh):
    comments = [
        {"file": "a.py", "line": 3, "start_line": 2, "comment": "valid"},
        {"file": "b.py", "line": None, "comment": "invalid"},
    ]
    expected_review = {
        "body": "summary\n\n**Additional feedback:**\n\n`b.py` — invalid\n",
        "event": "COMMENT",
        "comments": [{
            "path": "a.py",
            "body": "valid",
            "line": 3,
            "side": "RIGHT",
            "start_line": 2,
            "start_side": "RIGHT",
        }],
    }
    success = _post(monkeypatch, gh, comments, {"a.py": {2, 3}})
    assert success["review"] == expected_review

    fallback = _post(monkeypatch, gh, comments, {"a.py": {2, 3}}, status=422)
    assert fallback["review"] == expected_review
    assert fallback["fallback"]["body"] == (
        "summary\n\n**Inline feedback:**\n"
        "\n`a.py:3` — valid\n"
        "\n`b.py` — invalid\n"
    )
