"""Structured mode end to end, analyze() then act(): a group posts as one inline comment only when every member's line is
on the diff, and GitHub's review body and fallback comment are byte-identical to the review with no grouping."""
import json

import pytest
import requests

from shadow import github_client, main as main_mod
from tests.integration.test_text_mode_parity import _checkout

FILES = [{"filename": "src/new.py", "status": "added", "patch": "@@ -0,0 +1,2 @@\n+def g():\n+    return 1 / 0"}]
FINDINGS = [  # C3's line is not in the diff's hunks, so GitHub cannot take it as an inline comment
    {"id": "C1", "file": "src/new.py", "line": 2, "comment": "g() divides by zero", "trigger": "g()"},
    {"id": "C2", "file": "src/new.py", "line": 1, "comment": "g has no guard for the zero case"},
    {"id": "C3", "file": "src/new.py", "line": 40, "comment": "a later caller now reaches g()"}]


class _Bedrock:
    grouping = '{"groups": []}'

    def __init__(self, cfg):
        pass

    def converse_with_tools(self, system_prompt, messages, tool_specs, model_id=None, **k):
        critic = "<investigator_notes>" in messages[0]["content"][0]["text"]
        results = [b for m in messages for b in m["content"] if "toolResult" in b]
        if critic:
            if not results:
                return _tool_use([("read_file", {"path": "src/old.py"})])
            ids = [line[4:] for line in messages[0]["content"][0]["text"].splitlines() if line.startswith("ID: ")]
            return _text("\n".join(f"VERDICT: {i} | UPHELD | read src/new.py" for i in ids))
        if not results:
            return _tool_use([("read_file", {"path": "src/new.py"})] + [("record_finding", {
                "status": "CONFIRMED", "severity": "BUG", "confidence": 9, "hypothesis": f"{f['id']} hypothesis",
                "falsification_attempt": "read it", "evidence": f"{f['file']}:{f['line']}", **f}) for f in FINDINGS])
        return _text("All findings are recorded.")

    def invoke_with_usage(self, system_prompt, user_prompt, **k):
        return type(self).grouping, {"inputTokens": 10, "outputTokens": 5}

    def last_failed_model(self):
        return None

    def last_failure_was_throttle(self):
        return False

    this_thread_was_throttled = last_failure_was_throttle

    def is_model_available(self, model_id):
        return True


def _tool_use(calls):
    return {"stopReason": "tool_use", "output": {"message": {"role": "assistant", "content": [
        {"toolUse": {"toolUseId": f"t{n}", "name": name, "input": args}} for n, (name, args) in enumerate(calls)]}}}


def _text(text):
    return {"stopReason": "end_turn", "output": {"message": {"role": "assistant", "content": [{"text": text}]}}}


def _review(monkeypatch, tmp_path, grouping, review_status=201):
    repo, diff = _checkout(tmp_path)
    for key, value in {"GITHUB_WORKSPACE": str(repo), "SHADOW_REPO_ROOT": str(repo), "GITHUB_REPOSITORY": "o/r",
                       "GITHUB_TOKEN": "t", "EVENT_TYPE": "pull_request", "EVENT_ACTION": "opened", "ISSUE_NUMBER": "7",
                       "BOT_REQUIRE_GUARDRAIL": "false", "BOT_MAX_RUNS_PER_HOUR": "0", "SHADOW_CLOUDWATCH_DISABLED": "true",
                       "BOT_REVIEW_DEPTH": "fixed", "DRY_RUN": "false"}.items():
        monkeypatch.setenv(key, value)
    for key in ("BEDROCK_CRITIC_MODEL_ID", "BOT_NAME", "CODEBASE_SRC_DIR", "BOT_TOOLS_READ_PR", "BOT_REVIEW_PROFILE",
                "PR_INVESTIGATOR_PROMPT"):
        monkeypatch.delenv(key, raising=False)
    artifact = tmp_path / "result.json"
    monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(artifact))
    item = {"number": 7, "title": "t", "body": "b", "user": {"login": "dev"}, "state": "open", "html_url": "u",
            "head": {"sha": "f" * 40}, "changed_files": 1}
    gh = main_mod.GitHubClient
    for name, value in {"get_pr": item, "get_issue": {"pull_request": {}, "title": "t"}, "get_comments": [],
                        "get_pr_diff": diff, "get_pr_files": FILES, "get_pr_review_comments": [],
                        "get_ci_status": (True, "CI passed"), "add_labels": True}.items():
        monkeypatch.setattr(gh, name, lambda self, *a, _v=value, **k: _v)
    monkeypatch.setattr(_Bedrock, "grouping", grouping)
    monkeypatch.setattr(main_mod, "BedrockClient", _Bedrock)
    monkeypatch.setattr(main_mod.KnowledgeBase, "load", lambda self: None)
    monkeypatch.setattr(main_mod.KnowledgeBase, "build_context", lambda self, text: "")
    main_mod.analyze()
    posts = []

    def post(url, json=None, **k):
        posts.append({"url": url, "json": json})
        return type("R", (), {"status_code": review_status if url.endswith("/reviews") else 201, "text": "", "headers": {}})()

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(github_client.requests, "post", post)
    main_mod.act()
    return json.loads(artifact.read_text()), posts


def _bodies(posts):
    return [p["json"]["body"] for p in posts]


def test_a_group_on_valid_lines_posts_once_and_the_off_diff_finding_stays_in_the_body(monkeypatch, tmp_path):
    art, posts = _review(monkeypatch, tmp_path, '{"groups": [["C1", "C2"]]}')
    assert art["protocol"] == "structured" and [f["outcome"] for f in art["findings"]] == ["posted", "grouped", "posted"]
    [review] = posts
    [inline] = review["json"]["comments"]
    assert inline["line"] == 2 and "g() divides by zero" in inline["body"] and "g has no guard" in inline["body"]
    assert "Same defect at `src/new.py:1`" in inline["body"] and "> Trigger: g()" in inline["body"]
    assert "`src/new.py:40`" in review["json"]["body"] and "g() divides" not in review["json"]["body"]


@pytest.mark.parametrize("grouping", ['{"groups": [["C1", "C3"]]}', '{"groups": [["C3", "C1", "C2"]]}'])
def test_a_group_with_a_member_off_the_diff_posts_exactly_like_no_grouping(monkeypatch, tmp_path, grouping):
    _, ungrouped = _review(monkeypatch, tmp_path / "plain", '{"groups": []}')
    art, grouped = _review(monkeypatch, tmp_path / "grouped", grouping)
    assert any(c.get("members") for c in art["inline_comments"])  # analyze grouped them; act split them back
    assert grouped == ungrouped


@pytest.mark.parametrize("grouping", ['{"groups": [["C1", "C2"]]}', '{"groups": [["C2", "C3", "C1"]]}'])
def test_the_fallback_comment_is_byte_identical_to_no_grouping(monkeypatch, tmp_path, grouping):
    _, ungrouped = _review(monkeypatch, tmp_path / "plain", '{"groups": []}', review_status=422)
    art, grouped = _review(monkeypatch, tmp_path / "grouped", grouping, review_status=422)
    assert any(c.get("members") for c in art["inline_comments"])
    assert _bodies(grouped)[1] == _bodies(ungrouped)[1] and "g has no guard" in _bodies(grouped)[1]


def test_act_rebuilds_and_sanitizes_every_standalone_entry_like_a_comment(monkeypatch):
    monkeypatch.setattr(main_mod, "sanitize", lambda text: None if "SECRET" in text else text)
    entry = {"file": "src/a.py", "line": 3, "comment": "<!-- x --> group", "order": 0, "finding_id": "C1", "standalone": [
        {"file": "src/a.py", "line": 3, "comment": "ok", "order": 0, "extra": "dropped"},
        {"file": "../../etc/passwd", "line": True, "comment": "SECRET here", "order": "1"},
        {"file": "src/b.py", "line": 5, "comment": 7}, "not a dict"]}
    got = main_mod._act_comment(entry)
    parts = [p for p in map(main_mod._act_comment, entry["standalone"]) if p]
    assert got == {"file": "src/a.py", "line": 3, "comment": "&lt;!-- x --> group", "order": 0}
    assert parts == [{"file": "src/a.py", "line": 3, "comment": "ok", "order": 0},
                     {"file": "unknown", "line": None, "comment": main_mod._WITHHELD}]


def test_act_posts_only_sanitized_rebuilt_standalone_entries(monkeypatch, tmp_path):
    """A forged artifact: act() must rebuild and sanitize each standalone entry before GitHubClient sees it."""
    art = {"action": "RESPOND", "response": "", "labels": [], "number": 7, "is_pr": True, "title": "t", "html_url": "u",
           "prompt_id": "p", "model_id": "m", "head_sha": "", "inline_comments": [
               {"file": "src/a.py", "line": 3, "comment": "group", "order": True, "finding_id": "C1", "standalone": [
                   {"file": "src/a.py", "line": 3, "comment": "ok", "order": 0, "extra": "dropped"},
                   {"file": "../../etc/passwd", "line": True, "comment": "AKIAABCDEFGHIJKLMNOP leaked", "order": 1}]}]}
    path = tmp_path / "result.json"
    path.write_text(json.dumps(art))
    for key, value in {"GITHUB_TOKEN": "t", "EVENT_TYPE": "pull_request", "ISSUE_NUMBER": "7", "GITHUB_REPOSITORY": "o/r",
                       "BOT_REQUIRE_GUARDRAIL": "false", "SHADOW_REPO_ROOT": str(tmp_path), "SHADOW_VERIFY_ARTIFACT": "false",
                       "SHADOW_CLOUDWATCH_DISABLED": "true", "DRY_RUN": "false"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(path))
    seen = []
    gh = main_mod.GitHubClient
    monkeypatch.setattr(gh, "get_issue", lambda self, n: {"pull_request": {}, "title": "t"})
    monkeypatch.setattr(gh, "add_labels", lambda self, *a: True)
    monkeypatch.setattr(gh, "post_pr_review", lambda self, number, summary, comments, **k: seen.append(comments) or True)
    main_mod.act()
    [[entry]] = seen
    assert entry == {"file": "src/a.py", "line": 3, "comment": "group", "standalone": [
        {"file": "src/a.py", "line": 3, "comment": "ok", "order": 0},
        {"file": "unknown", "line": None, "comment": main_mod._WITHHELD, "order": 1}]}

