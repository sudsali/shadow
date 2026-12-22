"""End-to-end analyze() and act() for the issue and issue_comment (followup) surfaces.

All AWS/GitHub clients are faked; nothing hits the network.
"""
import json

import pytest

from shadow import main as main_mod
from shadow import prompts as prompts_mod


BOT_ACTOR = "github-actions[bot]"
HAIKU = "us.anthropic.claude-haiku"


def _comment(login, body=""):
    return {"user": {"login": login}, "body": body}


class _FakeGH:
    def __init__(self, item, comments, files=None):
        self._item = item
        self._comments = comments
        self._files = files or {}
    def get_issue(self, number):
        return self._item
    def get_pr(self, number):
        return self._item
    def get_comments(self, number, max_pages=10):
        return self._comments
    def count_recent_workflow_runs_for_item(self, number):
        return 0
    def get_codebase_map(self):
        return ""
    def read_local_file(self, path):
        return self._files.get(path, "")
    def get_file_content(self, path, repo=None):
        return self._files.get(path, "")


class _FakeBedrock:
    """Queued invoke() returns: a JSON string, or None for a failure. An empty queue raises so an unexpected Bedrock call fails loudly."""
    responses = []
    throttled = False
    failed_model = None

    def __init__(self, cfg):
        self._queue = list(type(self).responses)
    def last_failed_model(self):
        return type(self).failed_model
    def last_failure_was_throttle(self):
        return type(self).throttled
    def invoke(self, *a, **k):
        type(self).last_system = a[0] if a else k.get("system_prompt")
        if not self._queue:
            raise AssertionError("bedrock.invoke reached with no queued response")
        return self._queue.pop(0)


class _FakeKB:
    def __init__(self, cfg):
        pass
    def load(self):
        pass
    def build_context(self, text):
        return ""


@pytest.fixture
def _run(monkeypatch, tmp_path):
    """Drive analyze() with faked clients and return the written artifact dict."""
    def run(item, comments, *, event_type="issue_comment", event_action="created", files=None,
            bedrock_responses=None, throttled=False, failed_model=None, gh=None):
        artifact_path = tmp_path / "result.json"
        monkeypatch.setenv("ARTIFACT_PATH", str(artifact_path))
        # Module global read at import; setattr so pytest restores it.
        monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(artifact_path))
        monkeypatch.setenv("GITHUB_TOKEN", "fake")
        monkeypatch.setenv("EVENT_TYPE", event_type)
        monkeypatch.setenv("EVENT_ACTION", event_action)
        monkeypatch.setenv("ISSUE_NUMBER", "42")
        monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
        monkeypatch.setenv("BOT_REQUIRE_GUARDRAIL", "false")
        monkeypatch.setenv("SHADOW_REPO_ROOT", str(tmp_path))
        monkeypatch.setenv("SHADOW_CLOUDWATCH_DISABLED", "true")

        monkeypatch.setattr(_FakeBedrock, "responses", bedrock_responses or [])
        monkeypatch.setattr(_FakeBedrock, "throttled", throttled)
        monkeypatch.setattr(_FakeBedrock, "failed_model", failed_model)
        monkeypatch.setattr(main_mod, "GitHubClient",
                            lambda cfg: gh or _FakeGH(item, comments, files))
        monkeypatch.setattr(main_mod, "BedrockClient", _FakeBedrock)
        monkeypatch.setattr(main_mod, "KnowledgeBase", _FakeKB)

        main_mod.analyze()
        return json.loads(artifact_path.read_text())
    return run


def _item(labels=None, state="open", author="human"):
    return {
        "user": {"login": author},
        "state": state,
        "title": "Something broke",
        "body": "details",
        "html_url": "https://github.com/owner/repo/issues/42",
        "labels": [{"name": n} for n in (labels or [])],
    }


# Followup (issue_comment) guard chain


def test_bot_last_comment_skips(_run):
    art = _run(_item(), [_comment("human", "hi"), _comment(BOT_ACTOR, "reply")])
    assert art["action"] == "SKIP"
    assert art["reason"] == "bot_last_comment"


def test_max_replies_reached_escalates_once(_run):
    comments = [_comment(BOT_ACTOR, "r1"), _comment(BOT_ACTOR, "r2"), _comment("human", "again")]
    art = _run(_item(), comments)
    assert art["action"] == "ESCALATE"
    assert art["reason"] == "max_replies_reached"


def test_max_replies_already_escalated_skips(_run):
    # The human was already notified, so a capped thread must not re-ping.
    comments = [_comment(BOT_ACTOR, "r1"), _comment(BOT_ACTOR, "r2"), _comment("human", "again")]
    art = _run(_item(labels=["needs-human"]), comments)
    assert art["action"] == "SKIP"
    assert art["reason"] == "already_escalated"


def test_user_dissatisfied_escalates(_run):
    comments = [_comment(BOT_ACTOR, "here you go"), _comment("human", "this is wrong")]
    art = _run(_item(), comments)
    assert art["action"] == "ESCALATE"
    assert art["reason"] == "user_dissatisfied"


def test_followup_prompt_load_failed_escalates(_run, monkeypatch):
    monkeypatch.setattr(prompts_mod, "get_followup_prompt", lambda: "")
    art = _run(_item(), [_comment(BOT_ACTOR, "earlier reply"), _comment("human", "please help")])
    assert art["action"] == "ESCALATE"
    assert art["reason"] == "prompt_load_failed"
    # Attribution names the reply model (Haiku reporter), not the Investigator's Opus.
    assert art["model_id"].startswith(HAIKU)


# Issue-classification surface (EVENT_TYPE=issues) + issue-respond second pass


def test_issue_prompt_load_failed_escalates(_run, monkeypatch):
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "")
    art = _run(_item(), [], event_type="issues")
    assert art["action"] == "ESCALATE"
    assert art["reason"] == "prompt_load_failed"
    assert art["model_id"].startswith(HAIKU)


def test_issue_respond_second_pass_reattributes_prompt_id(_run, monkeypatch):
    # prompt_id must name the prompt that produced the posted answer, not the classify prompt.
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "CLASSIFY PROMPT")
    monkeypatch.setattr(prompts_mod, "get_issue_respond_prompt", lambda: "RESPOND PROMPT")
    first = json.dumps({"action": "RESPOND", "read_files": ["src/x.py"], "response": "draft"})
    second = json.dumps({"action": "RESPOND", "response": "cited answer", "labels": ["question"]})
    art = _run(_item(), [_comment("human", "why does x fail?")],
               event_type="issues", files={"src/x.py": "def x(): ..."},
               bedrock_responses=[first, second])
    assert art["action"] == "RESPOND"
    assert art["response"] == "cited answer"
    assert art["prompt_id"] == prompts_mod.prompt_version("RESPOND PROMPT")
    assert art["prompt_id"] != prompts_mod.prompt_version("CLASSIFY PROMPT")


def test_issue_respond_empty_prompt_fails_closed(_run, monkeypatch):
    # An empty respond prompt must not fall back to posting the weaker first-pass draft.
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "CLASSIFY PROMPT")
    monkeypatch.setattr(prompts_mod, "get_issue_respond_prompt", lambda: "")
    first = json.dumps({"action": "RESPOND", "read_files": ["src/x.py"], "response": "draft"})
    art = _run(_item(), [_comment("human", "why?")],
               event_type="issues", files={"src/x.py": "code"},
               bedrock_responses=[first])
    assert art["action"] == "ESCALATE"
    assert art["reason"] == "prompt_load_failed: issue_respond"


def test_issue_respond_second_pass_invoke_failure_escalates(_run, monkeypatch):
    # The first-pass draft was flagged insufficient by the file request, so it must not be posted.
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "CLASSIFY PROMPT")
    monkeypatch.setattr(prompts_mod, "get_issue_respond_prompt", lambda: "RESPOND PROMPT")
    first = json.dumps({"action": "RESPOND", "read_files": ["src/x.py"], "response": "draft"})
    art = _run(_item(), [_comment("human", "why?")],
               event_type="issues", files={"src/x.py": "code"},
               bedrock_responses=[first, None],
               failed_model=("us.anthropic.claude-haiku-4-5-20251001-v1:0", "ModelErrorException"))
    assert art["action"] == "ESCALATE"
    assert art["response"] == ""
    assert "draft" not in json.dumps(art)


def test_issue_respond_second_pass_throttle_skips(_run, monkeypatch):
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "CLASSIFY PROMPT")
    monkeypatch.setattr(prompts_mod, "get_issue_respond_prompt", lambda: "RESPOND PROMPT")
    first = json.dumps({"action": "RESPOND", "read_files": ["src/x.py"], "response": "draft"})
    art = _run(_item(), [_comment("human", "why?")],
               event_type="issues", files={"src/x.py": "code"},
               bedrock_responses=[first, None], throttled=True)
    assert art["action"] == "SKIP"
    assert art["reason"] == "throttled"


# act() Slack delivery-failure metric wiring


class _FakeGHAct:
    """act()-side GitHub client: records posts, all succeed."""
    def __init__(self):
        self.comments = []
        self.labels = []
        self.reviews = []
        self.live_issue = {"title": "Real title"}
        self.live_head = "a" * 40
    def get_issue(self, number):
        return self.live_issue
    def get_pr(self, number):
        return {"head": {"sha": self.live_head}}
    def post_comment(self, number, body):
        self.comments.append((number, body)); return True
    def add_labels(self, number, labels):
        self.labels.append((number, labels)); return True
    def post_pr_review(self, number, summary, inline_comments, event="COMMENT", commit_id=""):
        self.reviews.append({"number": number, "commit_id": commit_id,
                             "summary": summary, "inline_comments": inline_comments}); return True


class _FailingSlack:
    def __init__(self, cfg):
        pass
    def send_escalation(self, number, title, url, labels):
        return False


def test_act_escalate_emits_slack_failure_metric(monkeypatch, tmp_path):
    # A Slack-only team learns the channel went dark only via the SlackDeliveryFailures metric.
    artifact = {
        "action": "ESCALATE", "labels": [], "response": "",
        "reason": "user_dissatisfied", "title": "t",
        "html_url": "https://github.com/owner/repo/issues/42",
        "number": 42, "is_pr": False, "prompt_id": "n/a",
        "model_id": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(artifact))
    monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(path))
    monkeypatch.setenv("ARTIFACT_PATH", str(path))
    monkeypatch.setenv("GITHUB_TOKEN", "fake")
    monkeypatch.setenv("EVENT_TYPE", "issues")
    monkeypatch.setenv("EVENT_ACTION", "created")
    monkeypatch.setenv("ISSUE_NUMBER", "42")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("BOT_REQUIRE_GUARDRAIL", "false")
    monkeypatch.setenv("SHADOW_REPO_ROOT", str(tmp_path))
    # Hand-built artifact has no integrity stamp.
    monkeypatch.setenv("SHADOW_VERIFY_ARTIFACT", "false")

    emitted = []
    monkeypatch.setattr(main_mod, "GitHubClient", lambda cfg: _FakeGHAct())
    monkeypatch.setattr(main_mod, "SlackClient", _FailingSlack)

    def fake_emit(**kw):
        emitted.append(kw)
        return True, "ok"
    from shadow import cloudwatch
    monkeypatch.setattr(cloudwatch, "emit_metrics", fake_emit)

    main_mod.act()

    slack_emits = [e for e in emitted if e.get("slack_failure_count")]
    assert len(slack_emits) == 1
    assert slack_emits[0]["slack_failure_count"] == 1
    assert slack_emits[0]["pipeline"] == "issue"


def test_act_clean_pr_review_pins_commit_id(monkeypatch, tmp_path):
    # An auto-approve gate keys on commit_id, so the review must pin the analyzed SHA, not a moved head.
    sha = "d70885e0befc1f30eb77620fd563376093e85cea"
    artifact = {
        "action": "RESPOND", "labels": [],
        "response": "No issues found.\n<!-- deequ-bot:clean -->",
        "inline_comments": [],
        "title": "t", "html_url": "https://github.com/owner/repo/pull/722",
        "number": 722, "is_pr": True, "prompt_id": "abc",
        "model_id": "us.anthropic.claude-opus-4-7",
        "head_sha": sha,
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(artifact))
    monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(path))
    monkeypatch.setenv("ARTIFACT_PATH", str(path))
    monkeypatch.setenv("GITHUB_TOKEN", "fake")
    monkeypatch.setenv("EVENT_TYPE", "pull_request_target")
    monkeypatch.setenv("EVENT_ACTION", "opened")
    monkeypatch.setenv("ISSUE_NUMBER", "722")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("BOT_REQUIRE_GUARDRAIL", "false")
    monkeypatch.setenv("SHADOW_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("SHADOW_VERIFY_ARTIFACT", "false")
    monkeypatch.setenv("SHADOW_CLOUDWATCH_DISABLED", "true")

    gh = _FakeGHAct()
    gh.live_issue = {"title": "t", "pull_request": {}}
    monkeypatch.setattr(main_mod, "GitHubClient", lambda cfg: gh)
    monkeypatch.setattr(main_mod, "SlackClient", lambda cfg: _FailingSlack(cfg))

    main_mod.act()

    assert len(gh.reviews) == 1
    assert gh.reviews[0]["commit_id"] == sha
    assert "deequ-bot:clean" in gh.reviews[0]["summary"]


def _run_act_respond(monkeypatch, tmp_path, *, attribution=None):
    """Drive act() on a clean-PR RESPOND artifact; return the posted review summary."""
    artifact = {
        "action": "RESPOND", "labels": [], "response": "No issues found.",
        "inline_comments": [], "title": "t",
        "html_url": "https://github.com/owner/repo/pull/1", "number": 1,
        "is_pr": True, "prompt_id": "abc", "model_id": "us.anthropic.claude-opus-4-7",
        "head_sha": "abc123",
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(artifact))
    monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(path))
    for k, v in {
        "ARTIFACT_PATH": str(path), "GITHUB_TOKEN": "fake",
        "EVENT_TYPE": "pull_request_target", "EVENT_ACTION": "opened",
        "ISSUE_NUMBER": "1", "GITHUB_REPOSITORY": "owner/repo",
        "BOT_REQUIRE_GUARDRAIL": "false", "SHADOW_REPO_ROOT": str(tmp_path),
        "SHADOW_VERIFY_ARTIFACT": "false", "SHADOW_CLOUDWATCH_DISABLED": "true",
    }.items():
        monkeypatch.setenv(k, v)
    if attribution is not None:
        monkeypatch.setenv("BOT_ATTRIBUTION", attribution)
    else:
        monkeypatch.delenv("BOT_ATTRIBUTION", raising=False)
    gh = _FakeGHAct()
    gh.live_issue = {"title": "t", "pull_request": {}}
    monkeypatch.setattr(main_mod, "GitHubClient", lambda cfg: gh)
    monkeypatch.setattr(main_mod, "SlackClient", lambda cfg: _FailingSlack(cfg))
    main_mod.act()
    return gh.reviews[0]["summary"]


def test_act_footer_includes_attribution_when_set(monkeypatch, tmp_path):
    summary = _run_act_respond(monkeypatch, tmp_path,
                               attribution="Reviewed by Shadow · github.com/sudsali/shadow")
    assert "Reviewed by Shadow" in summary
    assert "github.com/sudsali/shadow" in summary


def test_act_footer_omits_attribution_when_unset(monkeypatch, tmp_path):
    summary = _run_act_respond(monkeypatch, tmp_path, attribution=None)
    assert "Reviewed by" not in summary
    assert "Generated by AI" in summary


@pytest.mark.parametrize("bad_head_sha", [None, 12345, ["x"], {"a": 1}, True])
def test_act_corrupted_head_sha_degrades_safely(monkeypatch, tmp_path, bad_head_sha):
    # A non-str head_sha must coerce to "" (commit_id omitted), not crash act().
    artifact = {
        "action": "RESPOND", "labels": [],
        "response": "No issues found.\n<!-- deequ-bot:clean -->",
        "inline_comments": [],
        "title": "t", "html_url": "https://github.com/owner/repo/pull/9",
        "number": 9, "is_pr": True, "prompt_id": "abc",
        "model_id": "us.anthropic.claude-opus-4-7",
        "head_sha": bad_head_sha,
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(artifact))
    monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(path))
    monkeypatch.setenv("ARTIFACT_PATH", str(path))
    monkeypatch.setenv("GITHUB_TOKEN", "fake")
    monkeypatch.setenv("EVENT_TYPE", "pull_request_target")
    monkeypatch.setenv("EVENT_ACTION", "opened")
    monkeypatch.setenv("ISSUE_NUMBER", "9")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("BOT_REQUIRE_GUARDRAIL", "false")
    monkeypatch.setenv("SHADOW_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("SHADOW_VERIFY_ARTIFACT", "false")
    monkeypatch.setenv("SHADOW_CLOUDWATCH_DISABLED", "true")

    gh = _FakeGHAct()
    gh.live_issue = {"title": "t", "pull_request": {}}
    monkeypatch.setattr(main_mod, "GitHubClient", lambda cfg: gh)
    monkeypatch.setattr(main_mod, "SlackClient", lambda cfg: _FailingSlack(cfg))

    main_mod.act()

    assert len(gh.reviews) == 1
    assert gh.reviews[0]["commit_id"] == ""


def test_answered_bug_report_still_escalates_with_the_answer(_run, monkeypatch):
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "CLASSIFY PROMPT")
    answer = json.dumps({"action": "RESPOND", "response": "the cause is X", "labels": ["bug"]})
    art = _run(_item(), [], event_type="issues", bedrock_responses=[answer])
    assert (art["action"], art["reason"], art["response"], art["labels"]) == ("ESCALATE", "bug_reported", "the cause is X", ["bug"])


def test_answered_question_is_not_escalated(_run, monkeypatch):
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "CLASSIFY PROMPT")
    answer = json.dumps({"action": "RESPOND", "response": "use X", "labels": ["question"]})
    art = _run(_item(), [], event_type="issues", bedrock_responses=[answer])
    assert art["action"] == "RESPOND" and "reason" not in art


def test_bug_escalation_can_be_turned_off(_run, monkeypatch):
    monkeypatch.setattr(prompts_mod, "get_issue_prompt", lambda: "CLASSIFY PROMPT")
    monkeypatch.setenv("BOT_ESCALATE_BUG_REPORTS", "false")
    answer = json.dumps({"action": "RESPOND", "response": "the cause is X", "labels": ["bug"]})
    art = _run(_item(), [], event_type="issues", bedrock_responses=[answer])
    assert art["action"] == "RESPOND"


def test_followup_skips_threads_shadow_never_joined(_run):
    art = _run(_item(), [_comment("human", "question")])
    assert (art["action"], art["reason"]) == ("SKIP", "not_in_thread")


def test_followup_skips_comments_from_other_bots(_run):
    art = _run(_item(), [_comment(BOT_ACTOR, "earlier reply"), _comment("stale[bot]", "This issue is stale")])
    assert (art["action"], art["reason"]) == ("SKIP", "comment_from_bot")


def test_issue_prompt_lists_configured_labels(monkeypatch):
    from shadow import main as m

    class Cfg:
        allowed_labels = {"python", "bug"}
    assert m._allowed_labels_block(Cfg()) == "\n<allowed_labels>bug, python</allowed_labels>"


def test_reopen_of_escalated_issue_skips(_run):
    # A close/reopen loop must not re-post the ack and re-page Slack each time.
    art = _run(_item(labels=["needs-human"]), [], event_type="issues", event_action="reopened")
    assert (art["action"], art["reason"]) == ("SKIP", "already_escalated")


def test_manual_run_on_a_pr_fetches_the_pr(_run):
    # The issue payload has no head SHA; a dispatch on a PR must fetch the PR itself.
    class GH(_FakeGH):
        def get_pr(self, number):
            return None
    item = dict(_item(), pull_request={"url": "x"})
    art = _run(item, [], event_type="workflow_dispatch", event_action="", gh=GH(item, []))
    assert (art["action"], art["reason"]) == ("SKIP", "fetch_failed")


def test_issue_classify_prompt_receives_allowed_labels(_run):
    reply = json.dumps({"action": "ESCALATE", "labels": [], "read_files": [], "response": ""})
    _run(_item(), [], event_type="issues", event_action="opened", bedrock_responses=[reply])
    assert "<allowed_labels>bug, documentation, enhancement, help-wanted, question</allowed_labels>" in _FakeBedrock.last_system


def _over_the_hourly_cap(item):
    gh = _FakeGH(item, [])
    gh.count_recent_workflow_runs_for_item = lambda number: 20
    return gh


def test_hourly_run_cap_escalates(_run):
    art = _run(_item(), [], event_type="issues", event_action="opened", gh=_over_the_hourly_cap(_item()))
    assert (art["action"], art["reason"]) == ("ESCALATE", "rate_limited")


def test_hourly_run_cap_does_not_re_page_an_escalated_item(_run):
    item = _item(labels=["needs-human"])
    art = _run(item, [], event_type="issues", event_action="opened", gh=_over_the_hourly_cap(item))
    assert (art["action"], art["reason"]) == ("SKIP", "already_escalated")


@pytest.mark.parametrize("on_pr", [True, False])
@pytest.mark.parametrize("case", ["rate_limited", "prompt_load_failed", "no_model_reply", "model_hand_off"])
def test_a_comment_run_records_whether_the_item_is_a_pr(_run, monkeypatch, case, on_pr):
    # act() decides from this whether it may comment when its own lookup fails; is_pr stays False on this surface.
    item = dict(_item(), pull_request={"url": "x"}) if on_pr else _item()
    comments = [_comment(BOT_ACTOR, "earlier reply"), _comment("human", "please help")]
    if case == "prompt_load_failed":
        monkeypatch.setattr(prompts_mod, "get_followup_prompt", lambda: "")
    replies = {"model_hand_off": [json.dumps({"action": "ESCALATE", "response": "x"})], "no_model_reply": [None]}.get(case)
    art = _run(item, comments, bedrock_responses=replies, gh=_over_the_hourly_cap(item) if case == "rate_limited" else None)
    assert art["action"] == "ESCALATE" and (art["is_pr"], art["on_pr"]) == (False, on_pr)
