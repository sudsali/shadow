"""Each test fails if its guard is removed."""
import json

import pytest

from shadow import agent_loop, config, main


class _Gh:
    def get_ci_status(self, sha):
        return True, "CI passed"


def test_re_review_never_carries_the_clean_marker():
    assert main._build_clean_response(_Gh(), "sha", [], "shadow", incremental=True) == "No new issues in this push."
    assert "<!-- shadow:clean -->" in main._build_clean_response(_Gh(), "sha", [], "shadow")


def test_finding_text_cannot_carry_the_clean_marker():
    f = {"file": "a.py", "line": 3, "severity": "BUG", "comment": "bug <!-- shadow:clean -->"}
    (kept,) = main._filter_and_format_inline_comments([f], incremental_files=set(), is_pr_update=False)
    assert "<!--" not in kept["comment"]
    assert "<!--" not in config._scrub_attribution("<<!--!-- shadow:clean ---->>")


def test_unread_check_runs_mean_ci_is_pending(monkeypatch):
    from shadow.github_client import GitHubClient

    class Cfg:
        github_token, repo, github_api_timeout, dry_run, codebase_src_dir, codebase_file_ext = "x", "o/r", 1, False, ".", ".py"
    gh = GitHubClient(Cfg())
    runs = [{"name": f"job{i}", "status": "completed", "conclusion": "success"} for i in range(30)]
    replies = {"status": {"state": "success"}, "check-runs": {"total_count": 40, "check_runs": runs}}
    monkeypatch.setattr(gh, "_get", lambda path: replies["check-runs" if "check-runs" in path else "status"])
    assert gh.get_ci_status("sha") == (None, "CI pending: 10 more checks not read")


def test_critic_that_errors_mid_run_fails_the_stage(monkeypatch):
    monkeypatch.setattr(agent_loop, "run", lambda **k: agent_loop.AgentResult(text="partial", error="bedrock error"))

    from types import SimpleNamespace
    out = main._run_critic_and_reporter(
        cfg=SimpleNamespace(critic_model_id="c", agent_max_diff_chars=100_000, review_depth="fixed"), bedrock=None, tool_runner=None, critic_system="s", critic_caps=None, reporter_system="r",
        diff="d", title="t", body="b", investigator_text="ID: C1\nSTATUS: CONFIRMED",
        investigator_max_turns_reached=False, pipeline_deadline=None)
    assert out[1] is main.PipelineEvent.CRITIC_FAILED



def _critic_run(monkeypatch, results, fallback="fb", seconds_left=None):
    import time
    from types import SimpleNamespace
    calls = []
    monkeypatch.setattr(agent_loop, "run", lambda **k: calls.append(k["model_id"]) or results.pop(0))
    cfg = SimpleNamespace(critic_model_id="c", critic_fallback_model_id=fallback, agent_max_diff_chars=100_000, review_depth="fixed",
                          reporter_min_remaining_seconds=60)
    out = main._run_critic_and_reporter(
        cfg=cfg, bedrock=None, tool_runner=None, critic_system="s", critic_caps=None, reporter_system="r",
        diff="d", title="t", body="b", investigator_text="ID: C1\nSTATUS: CONFIRMED",
        investigator_max_turns_reached=False,
        pipeline_deadline=None if seconds_left is None else time.monotonic() + seconds_left)
    return out, calls


def _filtered():
    return agent_loop.AgentResult(error="content_filtered", incomplete="content_filtered", turns=1, tool_calls=1,
                                  input_tokens=100, output_tokens=7, tool_trace=[{"t": 1}])


def test_filtered_critic_reruns_on_the_fallback_model(monkeypatch):
    ok = agent_loop.AgentResult(text="", error="max_turns", turns=3, tool_calls=2,
                                input_tokens=50, output_tokens=3, tool_trace=[{"t": 2}])
    (crit, _, _, _), calls = _critic_run(monkeypatch, [_filtered(), ok])
    assert calls == ["c", "fb"]
    assert (crit.model_id, crit.input_tokens, crit.output_tokens) == ("fb", 150, 10)
    assert (crit.turns, crit.tool_calls) == (4, 3)  # counters match the merged trace
    assert crit.tool_trace == [{"t": 1}, {"t": 2}]


def test_fallback_equal_to_the_critic_model_turns_the_retry_off(monkeypatch):
    out, calls = _critic_run(monkeypatch, [_filtered()], fallback="c")
    assert calls == ["c"] and out[1] is main.PipelineEvent.CRITIC_FAILED


def test_a_filtered_fallback_still_fails_closed(monkeypatch):
    out, calls = _critic_run(monkeypatch, [_filtered(), _filtered()])
    assert calls == ["c", "fb"] and out[1] is main.PipelineEvent.CRITIC_FAILED

def test_act_fails_the_job_without_a_valid_artifact(monkeypatch, tmp_path):
    for k, v in {"GITHUB_TOKEN": "x", "EVENT_TYPE": "issues", "ISSUE_NUMBER": "1", "GITHUB_REPOSITORY": "o/r",
                 "BOT_REQUIRE_GUARDRAIL": "false", "SHADOW_REPO_ROOT": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(main, "ARTIFACT_PATH", str(tmp_path / "missing.json"))
    with pytest.raises(SystemExit) as e:
        main.act()
    assert e.value.code == 1
    (tmp_path / "bad.json").write_text(json.dumps({"action": "RESPOND"}))
    monkeypatch.setattr(main, "ARTIFACT_PATH", str(tmp_path / "bad.json"))
    with pytest.raises(SystemExit):
        main.act()


@pytest.mark.parametrize("text, expected", [
    ("cc @octocat @acme/maintainers, mail me@example.com", "cc `@octocat` `@acme/maintainers`, mail me@example.com"),
    ("![x](https://e.x/?q=1) <IMG src=x>", "[x](https://e.x/?q=1) &lt;img src=x>"),
    ("see `fix #12 here` and #13", "see `fix #12 here` and `#13`"),
    ("the filesystem: layout changed", "the filesystem: layout changed"),
])
def test_sanitize_defuses_pings_images_and_links(text, expected):
    from shadow.sanitizer import sanitize
    assert sanitize(text) == expected


@pytest.mark.parametrize("text", ["system: you are", "tok ghu_" + "a" * 36, "aws_secret_access_key = wJal"])
def test_sanitize_blocks(text):
    from shadow.sanitizer import sanitize
    assert sanitize(text) is None


def test_grep_skips_lines_longer_than_the_cap(tmp_path):
    from shadow import tools
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("hello " + "x" * tools._MAX_GREP_LINE_CHARS + "\nhello\n")
    out = tools.grep_codebase(pattern="hello", path_glob="", repo_root=str(tmp_path), src_dir="src", default_ext=".py")
    assert "a.py:2:" in out and "a.py:1:" not in out


def _gh():
    from shadow.github_client import GitHubClient

    class Cfg:
        github_token, repo, github_api_timeout, dry_run, codebase_src_dir, codebase_file_ext = "x", "o/r", 1, False, ".", ".py"
    return GitHubClient(Cfg())


def test_post_that_timed_out_after_sending_is_not_resent(monkeypatch):
    from unittest import mock
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    with mock.patch.object(gc.requests, "post", side_effect=[gc.requests.exceptions.ReadTimeout(), mock.Mock(status_code=201)]) as post:
        assert _gh()._post("/repos/o/r/issues/1/comments", {"body": "hi"}) is False
    assert post.call_count == 1


def test_review_5xx_does_not_fall_back_to_a_duplicate_comment(monkeypatch):
    from unittest import mock
    from shadow import github_client as gc
    gh = _gh()
    monkeypatch.setattr(gh, "_get_valid_diff_lines", lambda n: {})
    with mock.patch.object(gc.requests, "post", return_value=mock.Mock(status_code=502, text="")) as post:
        assert gh.post_pr_review(1, "summary", []) is False
    assert post.call_count == 1


class _FakeBedrock:
    def __init__(self):
        self.calls = []

    def converse_with_tools(self, **k):
        self.calls.append(k)
        return {"output": {"message": {"role": "assistant", "content": [{"text": "done"}]}},
                "stopReason": "end_turn", "usage": {}}


def test_agent_turns_pass_the_time_left_to_bedrock():
    import time
    b = _FakeBedrock()
    agent_loop.run(bedrock_client=b, agent_name="a", system_prompt="s", user_prompt="u", tool_specs=[],
                   tool_runner=None, caps=agent_loop.AgentCaps(max_turns=2), pipeline_deadline=time.monotonic() + 100)
    assert 0 < b.calls[0]["timeout_seconds"] <= 100


def test_hitting_max_turns_runs_the_commit_phase():
    b = _FakeBedrock()
    out = agent_loop.run(bedrock_client=b, agent_name="a", system_prompt="s", user_prompt="u", tool_specs=[],
                         tool_runner=None, caps=agent_loop.AgentCaps(max_turns=0), commit_phase_user_prompt="commit")
    assert out.commit_phase_ran and len(b.calls) == 1


def test_doctor_pins_the_sts_region(monkeypatch):
    import boto3
    from shadow import doctor
    seen = {}

    class Sts:
        def get_caller_identity(self):
            return {"Arn": "arn:aws:sts::1:assumed-role/shadow-bot-ci/x"}
    monkeypatch.setattr(boto3, "client", lambda name, **k: seen.update(k) or Sts())

    class Args:
        region, role_arn, repo_root = "eu-west-1", None, None
    doctor._check_sts_caller(Args(), doctor._Result(), "arn:aws:iam::1:role/shadow-bot-ci")
    assert seen["region_name"] == "eu-west-1"


def test_kb_truncation_keeps_document_order_and_headings():
    from shadow.knowledge_base import KnowledgeBase
    kb = KnowledgeBase.__new__(KnowledgeBase)
    kb._max_chars = 60
    # Gamma outranks Beta (both keywords) but must still come after it.
    content = "intro text\n## Alpha\n" + "a" * 80 + "\n## Beta\nbeta\n## Gamma\nkeyword other"
    out = kb._truncate_by_relevance(content, "keyword other")
    assert out.startswith("intro text") and "## Beta" in out and "## Gamma" in out
    assert out.index("## Beta") < out.index("## Gamma") and "## Alpha" not in out


def test_failed_check_runs_fetch_is_not_green(monkeypatch):
    gh = _gh()
    monkeypatch.setattr(gh, "_get", lambda path: None if "check-runs" in path else {"state": "success"})
    assert gh.get_ci_status("sha") == (None, "CI status unavailable")


@pytest.mark.parametrize("status, headers", [(429, {}), (403, {"Retry-After": "1"})])
def test_secondary_rate_limits_are_retried(monkeypatch, status, headers):
    from unittest import mock
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    replies = [mock.Mock(status_code=status, headers=headers), mock.Mock(status_code=201, headers={})]
    with mock.patch.object(gc.requests, "post", side_effect=replies) as post:
        assert _gh()._post("/repos/o/r/issues/1/comments", {"body": "hi"}) is True
    assert post.call_count == 2


def test_commit_phase_lets_memory_error_through():
    class Boom:
        def converse_with_tools(self, **k):
            raise MemoryError
    with pytest.raises(MemoryError):
        agent_loop.run(bedrock_client=Boom(), agent_name="a", system_prompt="s", user_prompt="u", tool_specs=[],
                       tool_runner=None, caps=agent_loop.AgentCaps(max_turns=0), commit_phase_user_prompt="commit")


def test_author_is_bot_skip_carries_is_pr_for_pr_events(monkeypatch, tmp_path):
    from shadow import main as m

    class Gh:
        repo_root = str(tmp_path)

        def get_pr(self, number):
            return {"user": {"login": "renovate[bot]"}}
    written = {}
    monkeypatch.setattr(m, "_write_artifact", lambda d: written.update(d))
    for k, v in {"GITHUB_TOKEN": "x", "EVENT_TYPE": "pull_request", "ISSUE_NUMBER": "1",
                 "GITHUB_REPOSITORY": "o/r", "BOT_REQUIRE_GUARDRAIL": "false",
                 "SHADOW_REPO_ROOT": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(m, "GitHubClient", lambda cfg: Gh())
    monkeypatch.setattr(m, "BedrockClient", lambda cfg: None)
    monkeypatch.setattr(m, "KnowledgeBase", lambda cfg: type("KB", (), {"load": lambda s: None})())
    m.analyze()
    assert written == {"action": "SKIP", "reason": "author_is_bot", "is_pr": True}


def test_empty_file_ext_lists_nothing(tmp_path):
    from shadow.github_client import GitHubClient

    class Cfg:
        github_token, repo, github_api_timeout, dry_run = "x", "o/r", 1, False
        codebase_src_dir, codebase_file_ext = ".", ""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.bin").write_bytes(b"x")
    gh = GitHubClient(Cfg())
    gh._repo_root = str(tmp_path)
    assert gh.get_codebase_map() == ""


def test_timeout_client_is_reused_across_calls(monkeypatch):
    from shadow import bedrock_client as bc
    made = []
    monkeypatch.setattr(bc.boto3, "client", lambda *a, **k: made.append(1) or object())

    class Cfg:
        bedrock_model_id, bedrock_timeout, guardrail_id, guardrail_version = "m", 240, "", ""
    client = bc.BedrockClient(Cfg())
    made.clear()  # drop __init__'s pooled-client build; only the timeout clients are under test
    a = client._client_for_timeout(100)
    b = client._client_for_timeout(100.9)
    assert a is b and len(made) == 1


def test_parallel_callers_share_one_timeout_client(monkeypatch):
    import threading
    import time
    from shadow import bedrock_client as bc
    made = []
    monkeypatch.setattr(bc.boto3, "client", lambda *a, **k: made.append(1) or time.sleep(0.05) or object())

    class Cfg:
        bedrock_model_id, bedrock_timeout, guardrail_id, guardrail_version = "m", 240, "", ""
    client = bc.BedrockClient(Cfg())
    made.clear()
    got = []
    threads = [threading.Thread(target=lambda: got.append(client._client_for_timeout(100))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(made) == 1 and len(got) == 8 and len({id(c) for c in got}) == 1


def test_reporter_call_only_guards_the_pr_text():
    import inspect
    from shadow import bedrock_client as bc
    from shadow.main import _format_pr_input
    seen = {}

    class Client:
        def converse(self, **k):
            seen.update(k)
            return {"output": {"message": {"content": [{"text": "{}"}]}}, "usage": {}}
    client = bc.BedrockClient.__new__(bc.BedrockClient)
    client._model_id, client._guardrail_id, client._guardrail_version = "m", "gr", "1"
    client._client, client._failures, client._open_models, client._last_failure = Client(), {}, {}, None
    client._timeout_clients, client._default_timeout, client._lock = {}, 240, __import__("threading").Lock()
    client._thread = __import__("threading").local()
    notes = "x" * 30_000  # bigger than the ~25K guardContent cap
    untrusted = _format_pr_input("evil title", "evil body")
    client.invoke_with_usage("sys", notes, json_schema={}, untrusted_text=untrusted)
    content = seen["messages"][0]["content"]
    assert content[0] == {"text": notes}
    assert content[1]["guardContent"]["text"]["text"] == untrusted


def test_drive_letter_path_shape_matches_canonicalize_path(tmp_path):
    from shadow import shadow_config as sc
    (tmp_path / ".shadow.yml").write_text('codebase:\n  src_dir: "a:b"\n')
    cfg = sc.load(str(tmp_path))
    assert sc.get(cfg, "codebase", "src_dir") == "a:b"  # POSIX name, not a Windows drive letter


def _runs_gh(monkeypatch, pages):
    from unittest import mock
    from shadow import github_client as gc
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    monkeypatch.setenv("GITHUB_WORKFLOW", "Shadow")
    monkeypatch.setenv("GITHUB_RUN_ID", "0")

    class Cfg:
        github_token, repo, github_api_timeout, dry_run = "x", "o/r", 1, False
        codebase_src_dir, codebase_file_ext = ".", ".py"
    seq = [mock.Mock(status_code=c, headers={}, json=lambda b=b: {"workflow_runs": b}) for c, b in pages]
    monkeypatch.setattr(gc.requests, "get", mock.Mock(side_effect=seq))
    return gc.GitHubClient(Cfg()), gc.requests.get


def _run(i, pr=7):
    return {"id": i, "name": "Shadow", "pull_requests": [{"number": pr}]}


def test_run_count_reads_past_the_first_page(monkeypatch):
    other = [_run(i, pr=99) for i in range(100)]  # a full page of other PRs' runs
    gh, get = _runs_gh(monkeypatch, [(200, other), (200, [_run(1000), _run(1001)])])
    assert gh.count_recent_workflow_runs_for_item(7) == 2
    assert get.call_count == 2


def test_run_count_retries_a_transient_5xx(monkeypatch):
    gh, get = _runs_gh(monkeypatch, [(502, []), (200, [_run(1)])])
    assert gh.count_recent_workflow_runs_for_item(7) == 1
    assert get.call_count == 2


def test_agent_does_not_call_bedrock_when_too_little_time_is_left():
    import time
    b = _FakeBedrock()
    out = agent_loop.run(bedrock_client=b, agent_name="a", system_prompt="s", user_prompt="u", tool_specs=[],
                         tool_runner=None, caps=agent_loop.AgentCaps(max_turns=2), pipeline_deadline=time.monotonic() + 1)
    assert b.calls == [] and out.error == "pipeline wall-clock deadline reached"


def test_commit_phase_is_skipped_when_too_little_time_is_left():
    import time
    b = _FakeBedrock()
    agent_loop._run_commit_phase(b, "a", "s", [], "wrap up", [], agent_loop.AgentCaps(), agent_loop.AgentResult(),
                                 time.monotonic() + 1)
    assert b.calls == []


def _act_with_artifact(monkeypatch, tmp_path, artifact_number, issue_number="7", **fields):
    from unittest import mock
    for k, v in {"GITHUB_TOKEN": "x", "EVENT_TYPE": "issues", "ISSUE_NUMBER": issue_number, "GITHUB_REPOSITORY": "o/r",
                 "BOT_REQUIRE_GUARDRAIL": "false", "SHADOW_REPO_ROOT": str(tmp_path),
                 "SHADOW_VERIFY_ARTIFACT": "false"}.items():
        monkeypatch.setenv(k, v)
    art = tmp_path / "bot_result.json"
    art.write_text(json.dumps({"action": "RESPOND", "response": "ok", "labels": [], "number": artifact_number,
                               "is_pr": False, "title": "t", "html_url": "https://github.com/o/r/issues/7",
                               "prompt_id": "p", "model_id": "m", **fields}))
    monkeypatch.setattr(main, "ARTIFACT_PATH", str(art))
    fake_gh = mock.MagicMock()
    with mock.patch.object(main, "GitHubClient", return_value=fake_gh), \
         mock.patch.object(main, "SlackClient", return_value=mock.MagicMock()):
        main.act()
    return fake_gh


def test_act_refuses_an_artifact_aimed_at_another_item(monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as e:
        _act_with_artifact(monkeypatch, tmp_path, artifact_number=99)
    assert e.value.code == 1


def test_act_posts_to_its_own_item_when_the_artifact_agrees(monkeypatch, tmp_path):
    for artifact_number in (7, "7"):
        gh = _act_with_artifact(monkeypatch, tmp_path, artifact_number=artifact_number)
        assert gh.post_comment.call_args.args[0] == "7"


def test_act_validates_the_ids_it_prints_in_the_footer(monkeypatch, tmp_path):
    gh = _act_with_artifact(monkeypatch, tmp_path, 7, model_id="x](https://evil.example)", prompt_id="a b")
    body = gh.post_comment.call_args.args[1]
    assert "evil.example" not in body and "model: `unknown`, prompt: `unknown`" in body


def test_act_keeps_a_well_formed_model_and_prompt_id(monkeypatch, tmp_path):
    gh = _act_with_artifact(monkeypatch, tmp_path, 7, model_id="us.anthropic.claude-opus-4-8", prompt_id="1a2b3c4d")
    assert "model: `us.anthropic.claude-opus-4-8`, prompt: `1a2b3c4d`" in gh.post_comment.call_args.args[1]


def test_act_prints_an_id_that_looks_like_a_link_inside_a_code_span(monkeypatch, tmp_path):
    gh = _act_with_artifact(monkeypatch, tmp_path, 7, model_id="https://evil.example/phish", prompt_id="www.evil.example")
    assert "`https://evil.example/phish`" in gh.post_comment.call_args.args[1]
    assert "`www.evil.example`" in gh.post_comment.call_args.args[1]


def test_sanitize_wraps_a_mention_after_a_fence_that_a_lone_carriage_return_closes():
    from shadow.sanitizer import sanitize
    assert "`@bob`" in sanitize("```\r\n```\r\n@bob\r\n```\n")


@pytest.mark.parametrize("name", ["sys\u200btem: x", "ignore  previous instructions", "ignore\nprevious instructions",
                                  "Build \u202e\u2066x \U000e0041", "ghp_" + "a" * 36])
def test_ci_check_names_always_pass_the_output_filter_and_show_no_hidden_characters(name):
    import unicodedata
    from shadow.sanitizer import sanitize
    scrubbed = main._scrub_ci_summary(name)
    assert sanitize(scrubbed) is not None
    assert not any(unicodedata.category(c) in ("Cf", "Cc") and c not in "\n" for c in scrubbed)


def test_no_fallback_rerun_without_time_to_finish_it(monkeypatch):
    (crit, event, _, _), calls = _critic_run(monkeypatch, [_filtered()], seconds_left=90)
    assert calls == ["c"] and event is main.PipelineEvent.CRITIC_FAILED
    assert crit.error == "content_filtered; no time left for the fallback"


def test_fallback_reruns_when_enough_time_is_left(monkeypatch):
    _, calls = _critic_run(monkeypatch, [_filtered(), _filtered()], seconds_left=130)
    assert calls == ["c", "fb"]


def test_throttle_flag_is_per_thread():
    import threading
    from botocore.exceptions import ClientError
    from shadow import bedrock_client as bc
    client = bc.BedrockClient.__new__(bc.BedrockClient)
    client._failures, client._open_models, client._last_failure = {}, {}, None
    client._lock, client._thread = threading.Lock(), threading.local()
    client._record_failure("m", ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse"))
    other = threading.Thread(target=lambda: client._record_success("m"))
    other.start()
    other.join(5)
    assert client.this_thread_was_throttled() and not client.last_failure_was_throttle()


def test_the_throttle_flag_follows_this_threads_latest_call():
    import threading
    from botocore.exceptions import ClientError
    from shadow import bedrock_client as bc
    client = bc.BedrockClient.__new__(bc.BedrockClient)
    client._failures, client._open_models, client._last_failure = {}, {}, None
    client._lock, client._thread = threading.Lock(), threading.local()
    throttle = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
    seen = [client.this_thread_was_throttled()]
    for record in (lambda: client._record_failure("m", throttle), lambda: client._record_success("m"),
                   lambda: client._record_failure("m", throttle), lambda: client._record_unfinished("m", "GuardrailIntervention"),
                   lambda: client._record_failure("m", ValueError("x"))):
        record()
        seen.append(client.this_thread_was_throttled())
    assert seen == [False, True, False, True, False, False]


@pytest.mark.parametrize("own_last_throttled, breaker_cause_throttle", [(False, True), (True, False)])
def test_a_call_the_breaker_skips_reports_the_breakers_cause(own_last_throttled, breaker_cause_throttle):
    import threading
    from botocore.exceptions import ClientError
    from shadow import bedrock_client as bc
    client = bc.BedrockClient.__new__(bc.BedrockClient)
    client._failures, client._open_models, client._last_failure = {}, {}, None
    client._lock, client._thread = threading.Lock(), threading.local()
    throttle = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
    client._record_failure("m", throttle) if own_last_throttled else client._record_success("m")
    other = threading.Thread(target=lambda: [client._record_failure("m", throttle if breaker_cause_throttle else ValueError("x"))
                                             for _ in range(bc._CIRCUIT_BREAKER_THRESHOLD)])
    other.start()
    other.join()
    assert client.converse_with_tools("s", [], [], model_id="m") is None
    assert client.this_thread_was_throttled() is breaker_cause_throttle
    client._thread.throttled = own_last_throttled
    assert client.invoke_with_usage("s", "u", model_id="m") == (None, {})
    assert client.this_thread_was_throttled() is breaker_cause_throttle


def test_a_file_fetch_failure_does_not_log_the_model_chosen_path(monkeypatch, caplog, tmp_path):
    import logging
    from shadow import github_client
    key = "AKIA" + "IOSFODNN7EXAMPLE"

    def boom(url, **k):
        raise RuntimeError(f"connection reset for {url}")
    monkeypatch.setattr(github_client.requests, "get", boom)
    gh = _gh()
    gh._repo_root = str(tmp_path)
    with caplog.at_level(logging.INFO, logger="shadow"):
        assert gh.get_file_content(f"src/{key}.py") == ""
        assert gh.read_local_file(f"../{key}") == ""
    assert caplog.records and key[:12] not in caplog.text


def test_the_dry_run_comment_log_stays_on_one_line(caplog):
    import logging
    gh = _gh()
    gh._dry_run = True
    with caplog.at_level(logging.INFO, logger="shadow"):
        assert gh.post_comment(42, "safe first line\n::error::forged-by-model")
    lines = [line for r in caplog.records for line in r.getMessage().splitlines()]
    assert len(lines) == 1 and "::error::" in lines[0] and not lines[0].startswith("::")


def test_a_rejected_review_does_not_log_the_error_body(monkeypatch, caplog):
    import logging
    from unittest import mock
    from shadow import github_client as gc
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    gh = _gh()
    monkeypatch.setattr(gh, "_get_valid_diff_lines", lambda n: {})
    replies = [mock.Mock(status_code=422, text=f'{{"message": "Validation Failed", "body": "{key}"}}'), mock.Mock(status_code=201)]
    with caplog.at_level(logging.INFO, logger="shadow"), mock.patch.object(gc.requests, "post", side_effect=replies):
        assert gh.post_pr_review(1, "summary", []) is True
    assert "PR review API failed: 422" in caplog.text and key[:12] not in caplog.text
