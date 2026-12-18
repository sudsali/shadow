"""GitHub, Bedrock, KB and CloudWatch client fixes; each test fails if its fix is reverted."""
import logging
from unittest import mock

import threading

import pytest
import requests


class _Cfg:
    github_token, repo, github_api_timeout, dry_run = "x", "o/r", 1, False
    codebase_src_dir, codebase_file_ext = ".", ".py"


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv("GITHUB_WORKSPACE", "/tmp")
    from shadow.github_client import GitHubClient
    return GitHubClient(_Cfg())


@pytest.mark.parametrize("pages, expected", [
    ([None], None),
    ([[{"n": i} for i in range(100)], None], None),
    ([[]], []),
])
def test_paginate_failure_is_not_empty(monkeypatch, gh, pages, expected):
    monkeypatch.setattr(gh, "_get", mock.Mock(side_effect=pages))
    assert gh.get_comments(1) == expected
    monkeypatch.setattr(gh, "_get", mock.Mock(side_effect=pages))
    assert gh.get_pr_files(1) == expected
    monkeypatch.setattr(gh, "_get", mock.Mock(side_effect=pages))
    assert gh.get_pr_review_comments(1) == expected


def test_review_survives_pr_files_failure(monkeypatch, gh):
    monkeypatch.setattr(gh, "_get", lambda path: None)
    with mock.patch("shadow.github_client.requests.post", return_value=mock.Mock(status_code=201)) as post:
        assert gh.post_pr_review(1, "s", [{"file": "a.py", "line": 3, "comment": "c"}]) is True
    assert "a.py:3" in post.call_args.kwargs["json"]["body"]


@pytest.mark.parametrize("headers", [
    {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2800"},
    {"Retry-After": "1800"},
])
def test_far_rate_limit_reset_fails_fast(monkeypatch, gh, headers):
    from shadow import github_client as gc
    sleeps = []
    monkeypatch.setattr(gc.time, "sleep", sleeps.append)
    monkeypatch.setattr(gc.time, "time", lambda: 1000.0)
    resp = mock.Mock(status_code=403, headers=headers)
    with mock.patch.object(gc.requests, "get", return_value=resp) as get:
        assert gh._get("/x") is None
    assert get.call_count == 1 and sleeps == []


def test_5xx_retry_after_sleep_is_capped(monkeypatch, gh):
    # A 503 is not rate-limited, so a long Retry-After skips the fail-fast path and needs the sleep cap.
    from shadow import github_client as gc
    sleeps = []
    monkeypatch.setattr(gc.time, "sleep", sleeps.append)
    responses = [mock.Mock(status_code=503, headers={"Retry-After": "120"}),
                 mock.Mock(status_code=200, headers={}, json=lambda: {"ok": True})]
    with mock.patch.object(gc.requests, "get", side_effect=responses):
        assert gh._get("/x") == {"ok": True}
    assert sleeps == [gc._MAX_RETRY_WAIT_SECONDS]


@pytest.mark.parametrize("exc", [requests.exceptions.ConnectionError(), requests.exceptions.ReadTimeout()])
def test_review_connection_error_does_not_post_twice(monkeypatch, gh, exc):
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    monkeypatch.setattr(gh, "_get_valid_diff_lines", lambda n: {})
    with mock.patch.object(gc.requests, "post", side_effect=[exc, mock.Mock(status_code=201)]) as post:
        assert gh.post_pr_review(1, "summary", []) is False
    assert post.call_count == 1


def test_review_connect_timeout_falls_back_to_comment(monkeypatch, gh):
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    monkeypatch.setattr(gh, "_get_valid_diff_lines", lambda n: {})
    ct = requests.exceptions.ConnectTimeout()
    with mock.patch.object(gc.requests, "post", side_effect=[ct, ct, ct, mock.Mock(status_code=201)]) as post:
        assert gh.post_pr_review(1, "summary", []) is True
    assert post.call_args.args[0].endswith("/issues/1/comments")


@pytest.mark.parametrize("status, expected", [
    ({"state": "pending", "total_count": 0}, (True, "CI passed")),
    ({"state": "pending"}, (None, "CI pending (status checks)")),
])
def test_actions_only_commit_can_pass(monkeypatch, gh, status, expected):
    runs = {"total_count": 1, "check_runs": [{"name": "build", "status": "completed", "conclusion": "success"}]}
    monkeypatch.setattr(gh, "_get", lambda path: runs if "check-runs" in path else status)
    assert gh.get_ci_status("sha") == expected


def test_codebase_map_is_capped_at_a_line(tmp_path, gh):
    from shadow import github_client as gc
    (tmp_path / "src").mkdir()
    for i in range(3000):
        (tmp_path / "src" / f"module_with_a_long_name_{i:05d}.py").write_text("")
    gh._repo_root = str(tmp_path)
    out = gh.get_codebase_map()
    assert 0 < len(out) <= gc._MAX_CODEBASE_MAP_CHARS
    assert all(line.endswith(".py") for line in out.split("\n"))


@pytest.fixture
def guarded_bedrock():
    from shadow import bedrock_client as bc

    class Cfg:
        bedrock_model_id, bedrock_timeout, guardrail_id, guardrail_version = "m", 240, "gr", "1"
    with mock.patch.object(bc.boto3, "client"):
        b = bc.BedrockClient(Cfg())
    b._client = mock.Mock()
    b._client.converse.return_value = {
        "stopReason": "guardrail_intervened",
        "trace": {"guardrail": {"match": "AKIAFAKESECRET0000000"}},
    }
    return b


def test_guardrail_trace_never_logged(guarded_bedrock, caplog):
    caplog.set_level(logging.DEBUG, logger="shadow")
    assert guarded_bedrock.invoke_with_usage("s", "u")[0] is None
    assert guarded_bedrock.converse_with_tools("s", [{"role": "user", "content": [{"text": "u"}]}], []) is None
    assert "Guardrail intervened" in caplog.text
    assert "AKIAFAKESECRET" not in caplog.text
    for call in guarded_bedrock._client.converse.call_args_list:
        assert "trace" not in call.kwargs["guardrailConfig"]


def test_kb_relevance_truncation_keeps_the_relevant_section():
    from shadow.knowledge_base import KnowledgeBase

    class Cfg:
        kb_s3_bucket = kb_s3_key = ""
        max_context_chars = 60
    kb = KnowledgeBase(Cfg())
    kb._content = "intro\n## Alpha\n" + "a" * 40 + "\n## Beta Widget\nwidget\n## Gamma\n" + "g" * 40
    assert kb.build_context("widget") == "intro\n## Beta Widget\nwidget"
    kb._content = "short"
    assert kb.build_context("x") == "short"


def _assert_short_timeouts(config):
    assert (config.connect_timeout, config.read_timeout, config.retries["max_attempts"]) == (5, 10, 2)


def test_kb_s3_client_has_short_timeouts():
    import boto3
    from shadow.knowledge_base import KnowledgeBase

    class Cfg:
        kb_s3_bucket, kb_s3_key, max_context_chars = "b", "k", 100
    with mock.patch.object(boto3, "client") as client:
        client.return_value.get_object.return_value = {"Body": mock.Mock(read=lambda: b"kb")}
        KnowledgeBase(Cfg()).load()
    _assert_short_timeouts(client.call_args.kwargs["config"])


def test_cloudwatch_client_has_short_timeouts(monkeypatch):
    import boto3
    from shadow import cloudwatch
    monkeypatch.delenv("SHADOW_CLOUDWATCH_DISABLED", raising=False)
    monkeypatch.delenv("SHADOW_CLOUDWATCH_NAMESPACE", raising=False)
    with mock.patch.object(boto3, "client") as client:
        cloudwatch.emit_metrics(repository="o/r", metrics={}, action="SKIP")
    _assert_short_timeouts(client.call_args.kwargs["config"])


def _breaker_client():
    from shadow import bedrock_client as bc
    c = bc.BedrockClient.__new__(bc.BedrockClient)
    c._model_id, c._failures, c._open_models, c._last_failure = "m", {}, {}, None
    c._lock, c._thread = threading.Lock(), threading.local()
    return bc, c


def test_open_breaker_probes_after_the_cooldown_and_closes_on_success(monkeypatch):
    bc, c = _breaker_client()
    now = [1000.0]
    monkeypatch.setattr(bc.time, "monotonic", lambda: now[0])
    for _ in range(3):
        c._record_failure("m", RuntimeError("x"))
    assert not c.is_model_available("m")
    now[0] += bc._CIRCUIT_BREAKER_COOLDOWN_SECONDS
    assert c.is_model_available("m")  # half-open: one probe may go through
    c._record_failure("m", RuntimeError("x"))
    assert not c.is_model_available("m")  # a failed probe re-opens it for a full cooldown
    now[0] += bc._CIRCUIT_BREAKER_COOLDOWN_SECONDS
    c._record_success("m")
    assert c.is_model_available("m") and "m" not in c._open_models


def test_breaker_stays_open_inside_the_cooldown(monkeypatch):
    bc, c = _breaker_client()
    now = [1000.0]
    monkeypatch.setattr(bc.time, "monotonic", lambda: now[0])
    for _ in range(3):
        c._record_failure("m", RuntimeError("x"))
    now[0] += bc._CIRCUIT_BREAKER_COOLDOWN_SECONDS - 1
    assert not c.is_model_available("m")


@pytest.mark.parametrize("tokens", [True, "abc", None, [1], {"a": 1}])
def test_bad_token_counts_emit_zero_instead_of_raising(tokens):
    from datetime import datetime
    from shadow import cloudwatch as cw
    data = list(cw._build_metric_data({"totals": {"input_tokens": tokens, "output_tokens": tokens}},
                                      "RESPOND", [], datetime.utcnow()))
    values = {d["MetricName"]: d["Value"] for d in data}
    assert values["InputTokens"] == 0 and values["OutputTokens"] == 0


def _client_error(message):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "ValidationException", "Message": message}}, "Converse")


def test_breaker_log_names_the_error_not_its_message(caplog):
    bc, c = _breaker_client()
    with caplog.at_level(logging.ERROR, logger="shadow"):
        c._record_failure("m", _client_error("echoed prompt text and secret-bucket/key"))
    assert "ValidationException" in caplog.text and "secret-bucket" not in caplog.text


def test_kb_failure_log_names_the_error_not_the_bucket(caplog, monkeypatch):
    from shadow import knowledge_base as kb

    class _Cfg2:
        kb_s3_bucket, kb_s3_key, max_context_chars = "secret-bucket", "private/key.md", 1000

    def boom(*a, **k):
        raise _client_error("Access Denied for secret-bucket/private/key.md")
    monkeypatch.setattr(kb.boto3, "client", boom)
    with caplog.at_level(logging.WARNING, logger="shadow"):
        kb.KnowledgeBase(_Cfg2()).load()
    assert "ValidationException" in caplog.text and "secret-bucket" not in caplog.text


def _guarded_client(seen):
    from shadow import bedrock_client as bc

    class Client:
        def converse(self, **k):
            seen.update(k)
            return {"output": {"message": {"content": [{"text": "{}"}]}}, "usage": {}}
    c = bc.BedrockClient.__new__(bc.BedrockClient)
    c._model_id, c._guardrail_id, c._guardrail_version = "m", "gr", "1"
    c._client, c._failures, c._open_models, c._last_failure = Client(), {}, {}, None
    c._timeout_clients, c._default_timeout, c._lock = {}, 240, threading.Lock()
    c._thread = threading.local()
    return bc, c


def test_long_prompt_without_an_untrusted_slice_fits_the_guardrail_cap():
    seen = {}
    bc, c = _guarded_client(seen)
    prompt = "HEAD" + "x" * 60_000 + "TAIL"
    c.invoke_with_usage("sys", prompt, json_schema={})
    guarded = seen["messages"][0]["content"][0]["guardContent"]["text"]["text"]
    assert len(guarded) < 25_000  # Bedrock's guardContent limit
    assert guarded.startswith("HEAD") and guarded.endswith("TAIL")  # the title and the newest comment survive


def test_short_prompt_is_guarded_unchanged():
    seen = {}
    _, c = _guarded_client(seen)
    c.invoke_with_usage("sys", "a short issue", json_schema={})
    assert seen["messages"][0]["content"][0]["guardContent"]["text"]["text"] == "a short issue"


def test_untrusted_slice_also_fits_the_guardrail_cap():
    seen = {}
    bc, c = _guarded_client(seen)
    untrusted = "<pr>" + "x" * 60_000 + "</pr>"
    c.invoke_with_usage("sys", "trusted notes", json_schema={}, untrusted_text=untrusted)
    guarded = seen["messages"][0]["content"][1]["guardContent"]["text"]["text"]
    assert len(guarded) < 25_000 and guarded.startswith("<pr>") and guarded.endswith("</pr>")


def test_agent_loop_untrusted_slice_fits_the_guardrail_cap():
    from shadow import agent_loop
    content = agent_loop._build_user_content("trusted", "<pr>" + "x" * 60_000 + "</pr>", has_guardrail=True)
    guarded = content[1]["guardContent"]["text"]["text"]
    assert len(guarded) < 25_000 and guarded.startswith("<pr>") and guarded.endswith("</pr>")
    assert agent_loop._build_user_content("trusted", "short", has_guardrail=True)[1]["guardContent"]["text"]["text"] == "short"


def test_untrusted_slice_already_in_the_prompt_is_sent_once():
    seen = {}
    _, c = _guarded_client(seen)
    c.invoke_with_usage("sys", "notes\n\n<pr>evil</pr>", json_schema={}, untrusted_text="<pr>evil</pr>")
    content = seen["messages"][0]["content"]
    assert content[0] == {"text": "notes"} and content[1]["guardContent"]["text"]["text"] == "<pr>evil</pr>"
    assert str(content).count("evil") == 1


def test_prompt_that_is_only_the_untrusted_slice_sends_no_empty_text_block():
    seen = {}
    _, c = _guarded_client(seen)
    c.invoke_with_usage("sys", "<pr>evil</pr>", json_schema={}, untrusted_text="<pr>evil</pr>")
    assert [list(b) for b in seen["messages"][0]["content"]] == [["guardContent"]]


def test_comment_list_cut_at_the_page_cap_is_a_failure_but_file_list_is_not(monkeypatch, gh):
    full = lambda *a, **k: [{"n": i} for i in range(100)]  # noqa: E731
    monkeypatch.setattr(gh, "_get", mock.Mock(side_effect=full))
    assert gh.get_comments(1) is None  # the newest comments are the ones cut, and guards read the last one
    monkeypatch.setattr(gh, "_get", mock.Mock(side_effect=full))
    assert len(gh.get_pr_files(1)) == 1000


def test_reasoning_block_before_the_answer_is_skipped():
    _, c = _guarded_client({})
    c._client.converse = lambda **k: {"output": {"message": {"content": [
        {"reasoningContent": {"reasoningText": {"text": "thinking"}}}, {"text": '{"a": 1}'}]}}, "stopReason": "end_turn", "usage": {}}
    assert c.invoke_with_usage("sys", "p", json_schema={})[0] == '{"a": 1}'


@pytest.mark.parametrize("stop", ["content_filtered", "max_tokens"])
def test_unfinished_turn_returns_no_answer(stop):
    _, c = _guarded_client({})
    c._client.converse = lambda **k: {"output": {"message": {"content": [{"text": "{}"}]}}, "stopReason": stop, "usage": {}}
    assert c.invoke_with_usage("sys", "p", json_schema={}, model_id="m")[0] is None
    assert c.last_failed_model() == ("m", f"stopReason={stop}") and not c._failures.get("m")
    from shadow.main import _bedrock_unavailable_reason
    assert _bedrock_unavailable_reason(c) == f"model_incomplete: m:stopReason={stop}"


class _CountingLock:
    def __init__(self):
        self.entered = 0

    def __enter__(self):
        self.entered += 1

    def __exit__(self, *a):
        return False


def test_breaker_bookkeeping_runs_under_the_lock():
    # Parallel Critic runs share one client; the failure count is a read-modify-write.
    bc, c = _breaker_client()
    c._lock, c._thread = _CountingLock(), threading.local()
    c._record_failure("m", ValueError("x"))
    c._record_success("m")
    c._record_unfinished("m", "GuardrailIntervention")
    assert c._lock.entered == 3
