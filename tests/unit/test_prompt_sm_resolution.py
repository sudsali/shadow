"""Prompt resolution: inline env text > SM secret name > bundled disk default.

SM fetches are mocked; no test touches real AWS.
"""
import logging

import pytest

from shadow import prompts as prompts_mod


@pytest.fixture(autouse=True)
def _clear_sm_cache():
    prompts_mod._sm_cache.clear()
    yield
    prompts_mod._sm_cache.clear()


def _stub_sm(monkeypatch, mapping):
    """Replace _read_from_sm with a dict-backed stub; '' models a miss."""
    def fake(name):
        return mapping.get(name, "")
    monkeypatch.setattr(prompts_mod, "_read_from_sm", fake)


def test_disk_default_when_nothing_set(monkeypatch):
    monkeypatch.delenv("PR_INVESTIGATOR_PROMPT", raising=False)
    monkeypatch.delenv("SM_PR_INVESTIGATOR_PROMPT", raising=False)
    text, source = prompts_mod._resolve_prompt(
        "PR_INVESTIGATOR_PROMPT", "pr-investigator.txt")
    assert source == "file:prompts/pr-investigator.txt"
    assert text


def test_sm_name_used_when_set(monkeypatch):
    monkeypatch.delenv("PR_CRITIC_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_CRITIC_PROMPT", "deequ-bot/pr-critic-prompt")
    _stub_sm(monkeypatch, {"deequ-bot/pr-critic-prompt": "SCALA CRITIC PROMPT"})
    text, source = prompts_mod._resolve_prompt(
        "PR_CRITIC_PROMPT", "pr-critic.txt")
    assert text == "SCALA CRITIC PROMPT"
    assert source == "sm:deequ-bot/pr-critic-prompt"


def test_inline_env_beats_sm(monkeypatch):
    monkeypatch.setenv("PR_REPORTER_PROMPT", "INLINE REPORTER")
    monkeypatch.setenv("SM_PR_REPORTER_PROMPT", "deequ-bot/pr-reporter-prompt")
    _stub_sm(monkeypatch, {"deequ-bot/pr-reporter-prompt": "SM REPORTER"})
    text, source = prompts_mod._resolve_prompt(
        "PR_REPORTER_PROMPT", "pr-reporter.txt")
    assert text == "INLINE REPORTER"
    assert source == "env:PR_REPORTER_PROMPT"


def test_sm_miss_fails_closed_not_disk_fallback(monkeypatch):
    # Falling back to disk would mask a misconfigured secret as a working (wrong) prompt.
    monkeypatch.delenv("PR_INVESTIGATOR_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_INVESTIGATOR_PROMPT", "deequ-bot/typo-name")
    _stub_sm(monkeypatch, {})
    text, source = prompts_mod._resolve_prompt(
        "PR_INVESTIGATOR_PROMPT", "pr-investigator.txt")
    assert text == ""
    assert source == "sm:deequ-bot/typo-name"


def test_read_from_sm_returns_empty_on_boto_failure(monkeypatch):
    prompts_mod._sm_cache.clear()

    class _Boom:
        def client(self, *a, **k):
            raise RuntimeError("no creds")
    monkeypatch.setitem(__import__("sys").modules, "boto3", _Boom())
    assert prompts_mod._read_from_sm("deequ-bot/whatever") == ""


def test_commit_prompt_sm_miss_falls_back_to_disk(monkeypatch):
    # An adopter with only the core secrets must not lose the commit phase.
    monkeypatch.delenv("PR_INVESTIGATOR_COMMIT_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_INVESTIGATOR_COMMIT_PROMPT", "deequ-bot/missing")
    _stub_sm(monkeypatch, {})
    text, source = prompts_mod._resolve_prompt(
        "PR_INVESTIGATOR_COMMIT_PROMPT", "pr-investigator-commit.txt",
        sm_fallback_to_disk=True)
    assert text
    assert source == "file:prompts/pr-investigator-commit.txt"


def test_core_prompt_sm_miss_does_NOT_fall_back(monkeypatch):
    # A missing core secret is a misconfig that must escalate, not silently run the default.
    monkeypatch.delenv("PR_CRITIC_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_CRITIC_PROMPT", "deequ-bot/missing")
    _stub_sm(monkeypatch, {})
    text, source = prompts_mod._resolve_prompt(
        "PR_CRITIC_PROMPT", "pr-critic.txt")
    assert text == ""
    assert source == "sm:deequ-bot/missing"


def test_commit_prompt_sm_hit_returns_sm_text_not_disk(monkeypatch):
    # Enabling disk fallback must not make disk win over an SM hit.
    monkeypatch.delenv("PR_CRITIC_COMMIT_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_CRITIC_COMMIT_PROMPT", "deequ-bot/pr-critic-commit-prompt")
    _stub_sm(monkeypatch, {"deequ-bot/pr-critic-commit-prompt": "CUSTOM COMMIT NUDGE"})
    text, source = prompts_mod._resolve_prompt(
        "PR_CRITIC_COMMIT_PROMPT", "pr-critic-commit.txt", sm_fallback_to_disk=True)
    assert text == "CUSTOM COMMIT NUDGE"
    assert source == "sm:deequ-bot/pr-critic-commit-prompt"


def test_read_from_sm_binary_only_secret_returns_empty(monkeypatch):
    # Covers both a missing SecretString key and SecretString present-but-None.
    prompts_mod._sm_cache.clear()

    class _Client:
        def __init__(self, resp):
            self._resp = resp
        def get_secret_value(self, SecretId):
            return self._resp

    class _Boto:
        def __init__(self, resp):
            self._resp = resp
        def client(self, *a, **k):
            return _Client(self._resp)

    import sys
    monkeypatch.setitem(sys.modules, "boto3", _Boto({"SecretBinary": b"\x00"}))
    assert prompts_mod._read_from_sm("deequ-bot/binary") == ""
    prompts_mod._sm_cache.clear()
    monkeypatch.setitem(sys.modules, "boto3", _Boto({"SecretString": None}))
    assert prompts_mod._read_from_sm("deequ-bot/nullstr") == ""


def test_sm_cache_memoizes_hit_but_not_miss(monkeypatch):
    # A miss is not cached, so a transient error cannot poison later reads.
    prompts_mod._sm_cache.clear()
    calls = {"n": 0}

    class _Client:
        def __init__(self, outer):
            self.outer = outer
        def get_secret_value(self, SecretId):
            calls["n"] += 1
            return {"SecretString": self.outer.mode}

    class _Boto:
        mode = ""
        def client(self, *a, **k):
            return _Client(self)

    boto = _Boto()
    import sys
    monkeypatch.setitem(sys.modules, "boto3", boto)

    assert prompts_mod._read_from_sm("deequ-bot/x") == ""
    assert calls["n"] == 1
    boto.mode = "RECOVERED"
    assert prompts_mod._read_from_sm("deequ-bot/x") == "RECOVERED"
    assert calls["n"] == 2
    assert prompts_mod._read_from_sm("deequ-bot/x") == "RECOVERED"
    assert calls["n"] == 2


def test_provenance_commit_sm_miss_labeled_file_not_sm(monkeypatch):
    # A commit-prompt SM miss runs on the disk prompt, so provenance must say file:, not sm:.
    monkeypatch.delenv("PR_CRITIC_COMMIT_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_CRITIC_COMMIT_PROMPT", "deequ-bot/missing-commit")
    _stub_sm(monkeypatch, {})
    prov = prompts_mod.compute_prompt_provenance()
    cc = next(e for e in prov["prompts"] if e["stage"] == "critic_commit")
    assert cc["source"] == "file:prompts/pr-critic-commit.txt"
    assert cc["loaded"] is True


def test_whitespace_only_sm_content_normalized_to_empty_fails_closed(monkeypatch):
    # A blank secret must not become a blank system prompt.
    monkeypatch.delenv("PR_INVESTIGATOR_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_INVESTIGATOR_PROMPT", "deequ-bot/pr-investigator-prompt")
    _stub_sm(monkeypatch, {"deequ-bot/pr-investigator-prompt": "   \n\t  "})
    text, source = prompts_mod._resolve_prompt(
        "PR_INVESTIGATOR_PROMPT", "pr-investigator.txt")
    assert text == ""
    assert source == "sm:deequ-bot/pr-investigator-prompt"


def test_whitespace_only_inline_env_ignored(monkeypatch):
    monkeypatch.setenv("PR_CRITIC_PROMPT", "   ")
    monkeypatch.delenv("SM_PR_CRITIC_PROMPT", raising=False)
    text, source = prompts_mod._resolve_prompt("PR_CRITIC_PROMPT", "pr-critic.txt")
    assert text and text.strip()
    assert source == "file:prompts/pr-critic.txt"


def test_whitespace_only_sm_name_treated_as_unset(monkeypatch):
    # A whitespace prompt_sm_prefix must mean "no SM configured", not a guaranteed miss.
    monkeypatch.delenv("PR_REPORTER_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_REPORTER_PROMPT", "   ")
    text, source = prompts_mod._resolve_prompt("PR_REPORTER_PROMPT", "pr-reporter.txt")
    assert text and text.strip()
    assert source == "file:prompts/pr-reporter.txt"


def test_real_prompt_returned_byte_for_byte(monkeypatch):
    # Provenance hashes what ran, so the unstripped text must come back.
    monkeypatch.setenv("PR_CRITIC_PROMPT", "REAL PROMPT\n")
    monkeypatch.delenv("SM_PR_CRITIC_PROMPT", raising=False)
    text, _ = prompts_mod._resolve_prompt("PR_CRITIC_PROMPT", "pr-critic.txt")
    assert text == "REAL PROMPT\n"


class _ExcWithResponse(Exception):
    def __init__(self, response):
        self.response = response


class _ExcResponseRaises(Exception):
    @property
    def response(self):
        raise RuntimeError("boom accessing .response")


@pytest.mark.parametrize("exc, expected", [
    (RuntimeError("no response attr"), ""),
    (_ExcWithResponse(None), ""),
    (_ExcWithResponse(["not", "a", "dict"]), ""),
    (_ExcWithResponse({}), ""),
    (_ExcWithResponse({"Error": "boom"}), ""),
    (_ExcWithResponse({"Error": {}}), ""),
    (_ExcWithResponse({"Error": {"Code": 500}}), ""),
    (_ExcWithResponse({"Error": {"Code": "AccessDeniedException"}}), "AccessDeniedException"),
    (_ExcResponseRaises(), ""),
])
def test_clienterror_code_is_total(exc, expected):
    # A raise here would fire inside _read_from_sm's fail-closed except and defeat it.
    assert prompts_mod._clienterror_code(exc) == expected


def test_read_from_sm_logs_error_code_on_clienterror(monkeypatch, caplog):
    # The logged Code lets an operator tell AccessDenied from NotFound.
    prompts_mod._sm_cache.clear()

    class _Client:
        def get_secret_value(self, SecretId):
            raise _ExcWithResponse({"Error": {"Code": "ResourceNotFoundException"}})

    class _Boto:
        def client(self, *a, **k):
            return _Client()

    import sys
    monkeypatch.setitem(sys.modules, "boto3", _Boto())
    import types
    monkeypatch.setitem(sys.modules, "botocore.config",
                        types.SimpleNamespace(Config=lambda **k: None))
    with caplog.at_level(logging.ERROR, logger="shadow"):
        assert prompts_mod._read_from_sm("my-bot/x") == ""
    assert "ResourceNotFoundException" in caplog.text


def test_whitespace_only_disk_prompt_normalized_to_empty(monkeypatch):
    # A clobbered install must not run the reviewer with a blank prompt.
    monkeypatch.delenv("PR_INVESTIGATOR_PROMPT", raising=False)
    monkeypatch.delenv("SM_PR_INVESTIGATOR_PROMPT", raising=False)
    monkeypatch.setattr(prompts_mod, "_read_from_disk", lambda fn: "   \n\t ")
    text, source = prompts_mod._resolve_prompt(
        "PR_INVESTIGATOR_PROMPT", "pr-investigator.txt")
    assert text == ""
    assert source == "file:prompts/pr-investigator.txt"


def test_provenance_labels_sm_source(monkeypatch):
    monkeypatch.delenv("PR_CRITIC_PROMPT", raising=False)
    monkeypatch.setenv("SM_PR_CRITIC_PROMPT", "deequ-bot/pr-critic-prompt")
    _stub_sm(monkeypatch, {"deequ-bot/pr-critic-prompt": "SCALA CRITIC"})
    prov = prompts_mod.compute_prompt_provenance()
    critic = next(e for e in prov["prompts"] if e["stage"] == "critic")
    assert critic["source"] == "sm:deequ-bot/pr-critic-prompt"
    assert critic["loaded"] is True


# Issue/followup getters are fail-closed: a miss must not run the default on a customer-visible reply.
@pytest.mark.parametrize("getter, env_var, sm_name, filename", [
    ("get_issue_prompt", "ISSUE_CLASSIFY_PROMPT",
     "deequ-bot/issue-classify-prompt", "issue-classify.txt"),
    ("get_issue_respond_prompt", "ISSUE_RESPOND_PROMPT",
     "deequ-bot/issue-respond-prompt", "issue-respond.txt"),
    ("get_followup_prompt", "FOLLOWUP_PROMPT",
     "deequ-bot/followup-prompt", "followup.txt"),
])
def test_issue_followup_sm_hit_used(monkeypatch, getter, env_var, sm_name, filename):
    monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv(f"SM_{env_var}", sm_name)
    _stub_sm(monkeypatch, {sm_name: "CUSTOM ISSUE-PATH PROMPT"})
    assert getattr(prompts_mod, getter)() == "CUSTOM ISSUE-PATH PROMPT"


@pytest.mark.parametrize("getter, env_var, sm_name", [
    ("get_issue_prompt", "ISSUE_CLASSIFY_PROMPT", "deequ-bot/issue-classify-prompt"),
    ("get_issue_respond_prompt", "ISSUE_RESPOND_PROMPT", "deequ-bot/issue-respond-prompt"),
    ("get_followup_prompt", "FOLLOWUP_PROMPT", "deequ-bot/followup-prompt"),
])
def test_issue_followup_sm_miss_fails_closed(monkeypatch, getter, env_var, sm_name):
    monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv(f"SM_{env_var}", sm_name)
    _stub_sm(monkeypatch, {})
    assert getattr(prompts_mod, getter)() == ""


@pytest.mark.parametrize("env_var, filename", [
    ("ISSUE_CLASSIFY_PROMPT", "issue-classify.txt"),
    ("ISSUE_RESPOND_PROMPT", "issue-respond.txt"),
    ("FOLLOWUP_PROMPT", "followup.txt"),
])
def test_issue_followup_disk_default_when_unset(monkeypatch, env_var, filename):
    monkeypatch.delenv(env_var, raising=False)
    monkeypatch.delenv(f"SM_{env_var}", raising=False)
    text, source = prompts_mod._resolve_prompt(env_var, filename)
    assert text and text.strip()
    assert source == f"file:prompts/{filename}"


def test_issue_followup_provenance_sm_source(monkeypatch):
    monkeypatch.delenv("ISSUE_CLASSIFY_PROMPT", raising=False)
    monkeypatch.setenv("SM_ISSUE_CLASSIFY_PROMPT", "deequ-bot/issue-classify-prompt")
    _stub_sm(monkeypatch, {"deequ-bot/issue-classify-prompt": "SCALA ISSUE TRIAGE"})
    prov = prompts_mod.compute_prompt_provenance()
    ic = next(e for e in prov["prompts"] if e["stage"] == "issue_classify")
    assert ic["source"] == "sm:deequ-bot/issue-classify-prompt"
    assert ic["loaded"] is True
