"""shadow doctor preflight checks; AWS-dependent checks are mocked at the function boundary."""
import argparse
import tempfile
from pathlib import Path

import pytest

from shadow import doctor


class _Args:
    def __init__(self, **kw):
        self.role_arn = kw.get("role_arn")
        self.region = kw.get("region")
        self.repo_root = kw.get("repo_root")


def test_check_role_arn_unset_fails(monkeypatch):
    monkeypatch.delenv("AWS_ROLE_ARN", raising=False)
    r = doctor._Result()
    out = doctor._check_role_arn(_Args(role_arn=None), r)
    assert out is None
    assert r.fails == 1


def test_check_role_arn_malformed_fails():
    r = doctor._Result()
    out = doctor._check_role_arn(_Args(role_arn="not-an-arn"), r)
    assert out is None
    assert r.fails == 1


def test_check_role_arn_well_formed_passes():
    r = doctor._Result()
    out = doctor._check_role_arn(
        _Args(role_arn="arn:aws:iam::123456789012:role/shadow-bot-ci"),
        r,
    )
    assert out == "arn:aws:iam::123456789012:role/shadow-bot-ci"
    assert r.fails == 0


def test_check_role_arn_env_fallback(monkeypatch):
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::123456789012:role/shadow-bot-ci")
    r = doctor._Result()
    out = doctor._check_role_arn(_Args(role_arn=None), r)
    assert out is not None
    assert r.fails == 0


def test_check_shadow_yml_missing_warns():
    with tempfile.TemporaryDirectory() as tmp:
        r = doctor._Result()
        doctor._check_shadow_yml(_Args(repo_root=tmp), r)
        assert r.fails == 0
        assert r.warns == 1


def test_check_shadow_yml_valid_passes(tmp_path):
    (tmp_path / ".shadow.yml").write_text(
        "codebase:\n  src_dir: src\n"
    )
    (tmp_path / "src").mkdir()
    r = doctor._Result()
    doctor._check_shadow_yml(_Args(repo_root=str(tmp_path)), r)
    assert r.fails == 0


def test_check_shadow_yml_bad_yaml_fails(tmp_path):
    (tmp_path / ".shadow.yml").write_text("codebase: {src_dir: [}")
    r = doctor._Result()
    doctor._check_shadow_yml(_Args(repo_root=str(tmp_path)), r)
    assert r.fails == 1


def test_check_shadow_yml_nonexistent_src_dir_fails(tmp_path):
    (tmp_path / ".shadow.yml").write_text(
        "codebase:\n  src_dir: nope/does/not/exist\n"
    )
    r = doctor._Result()
    doctor._check_shadow_yml(_Args(repo_root=str(tmp_path)), r)
    assert r.fails == 1


def test_check_prompts_loadable_passes_in_repo():
    r = doctor._Result()
    doctor._check_prompts_loadable(_Args(), r)
    assert r.fails == 0
    assert r.warns == 0


def test_check_prompts_validates_all_surfaces(capsys):
    # The doctor must validate every prompt the bot loads, not just the PR ones.
    from shadow import prompts
    r = doctor._Result()
    doctor._check_prompts_loadable(_Args(), r)
    assert r.fails == 0
    out = capsys.readouterr().out
    assert str(len(prompts._ACTIVE_PROMPTS)) in out
    assert len(prompts._ACTIVE_PROMPTS) == 8


def test_check_prompts_fails_when_issue_prompt_missing(monkeypatch, tmp_path):
    # A partial fork holding only the PR prompts must fail preflight.
    from shadow import prompts
    for _stage, _env, filename, _fb in prompts._ACTIVE_PROMPTS:
        if filename.startswith("pr-"):
            (tmp_path / filename).write_text("stub PR prompt")
    monkeypatch.setattr(prompts, "_PROMPTS_DIR", tmp_path)
    # Overrides would hide the missing disk file.
    for _stage, env_var, _filename, _fb in prompts._ACTIVE_PROMPTS:
        monkeypatch.delenv(env_var, raising=False)
        monkeypatch.delenv(f"SM_{env_var}", raising=False)
    r = doctor._Result()
    doctor._check_prompts_loadable(_Args(), r)
    assert r.fails == 1


def test_check_prompts_warns_on_silent_sm_fallback(monkeypatch):
    # A silent disk fallback loads fine, so only a WARN stops a misconfigured BYO setup passing as healthy.
    from shadow import prompts
    monkeypatch.setattr(prompts, "_read_from_sm", lambda name: "")
    monkeypatch.setenv("SM_PR_CRITIC_COMMIT_PROMPT", "my-bot/pr-critic-commit-prompt")
    r = doctor._Result()
    doctor._check_prompts_loadable(_Args(), r)
    assert r.fails == 0
    assert r.warns == 1


def test_check_prompts_no_warn_when_sm_hits(monkeypatch):
    from shadow import prompts
    monkeypatch.setattr(prompts, "_read_from_sm", lambda name: "CUSTOM COMMIT")
    monkeypatch.setenv("SM_PR_CRITIC_COMMIT_PROMPT", "my-bot/pr-critic-commit-prompt")
    r = doctor._Result()
    doctor._check_prompts_loadable(_Args(), r)
    assert r.fails == 0 and r.warns == 0


def test_check_prompts_warns_lists_all_fallen_back_stages(monkeypatch, capsys):
    # The single WARN must name every fallen-back stage, not just the first.
    from shadow import prompts
    monkeypatch.setattr(prompts, "_read_from_sm", lambda name: "")
    monkeypatch.setenv("SM_PR_INVESTIGATOR_COMMIT_PROMPT", "my-bot/pr-investigator-commit-prompt")
    monkeypatch.setenv("SM_PR_CRITIC_COMMIT_PROMPT", "my-bot/pr-critic-commit-prompt")
    r = doctor._Result()
    doctor._check_prompts_loadable(_Args(), r)
    assert r.fails == 0 and r.warns == 1
    out = capsys.readouterr().out
    assert "investigator_commit" in out and "critic_commit" in out


def test_check_slack_unset_passes(monkeypatch):
    # Slack is optional, so an unset webhook is a PASS.
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    r = doctor._Result()
    doctor._check_slack(_Args(), r)
    assert r.fails == 0 and r.warns == 0


def test_check_slack_wellformed_passes(monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/tok")
    r = doctor._Result()
    doctor._check_slack(_Args(), r)
    assert r.fails == 0 and r.warns == 0


def test_check_slack_malformed_warns_without_leaking_url(monkeypatch, capsys):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://evil.example.com/hook/SECRETTOKEN")
    r = doctor._Result()
    doctor._check_slack(_Args(), r)
    assert r.warns == 1 and r.fails == 0
    # The URL is a credential.
    assert "SECRETTOKEN" not in capsys.readouterr().out


def test_main_returns_nonzero_on_fails(monkeypatch, capsys):
    monkeypatch.delenv("AWS_ROLE_ARN", raising=False)
    # The bedrock and STS checks fail without creds.
    rc = doctor.main(["--region", "us-east-1", "--repo-root", "/tmp/nonexistent-repo-xyz"])
    assert rc == 1


def test_main_passes_when_no_fails(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(doctor, "_check_sts_caller", lambda a, r, arn: None)
    monkeypatch.setattr(doctor, "_check_bedrock_access", lambda a, r: None)
    monkeypatch.setattr(doctor, "_check_guardrail", lambda a, r: None)
    (tmp_path / ".shadow.yml").write_text("codebase:\n  src_dir: .\n")
    rc = doctor.main([
        "--role-arn", "arn:aws:iam::123456789012:role/shadow-bot-ci",
        "--region", "us-east-1",
        "--repo-root", str(tmp_path),
    ])
    assert rc == 0


def test_check_guardrail_unset_warns_with_actionable_fix(monkeypatch):
    """An unset GUARDRAIL_ID is a WARN, not a FAIL, once the require check is opted out."""
    monkeypatch.delenv("GUARDRAIL_ID", raising=False)
    monkeypatch.setenv("BOT_REQUIRE_GUARDRAIL", "false")
    r = doctor._Result()
    doctor._check_guardrail(_Args(region="us-east-1"), r)
    assert r.warns == 1
    assert r.fails == 0


def test_check_guardrail_set_calls_get_guardrail(monkeypatch):
    """A set GUARDRAIL_ID makes doctor call bedrock:GetGuardrail and PASS on success."""
    monkeypatch.setenv("GUARDRAIL_ID", "gr-abc123")
    monkeypatch.setenv("GUARDRAIL_VERSION", "1")
    calls = []

    class _MockBedrock:
        def get_guardrail(self, **kw):
            calls.append(kw)
            return {"name": "shadow-guardrail", "status": "READY"}

    class _MockBoto3:
        @staticmethod
        def client(name, region_name, **_kw):
            assert name == "bedrock"
            return _MockBedrock()

    import sys as _sys
    monkeypatch.setitem(_sys.modules, "boto3", _MockBoto3)
    r = doctor._Result()
    doctor._check_guardrail(_Args(region="us-east-1"), r)
    assert r.fails == 0
    assert r.warns == 0
    assert calls == [{
        "guardrailIdentifier": "gr-abc123",
        "guardrailVersion": "1",
    }]


def test_check_guardrail_failed_get_call_reports_failure(monkeypatch):
    """A GetGuardrail error (typo'd ID, permission, region) is a FAIL."""
    monkeypatch.setenv("GUARDRAIL_ID", "gr-typo")
    monkeypatch.delenv("GUARDRAIL_VERSION", raising=False)

    from botocore.exceptions import ClientError

    class _MockBedrock:
        def get_guardrail(self, **kw):
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException",
                           "Message": "guardrail not found"}},
                "GetGuardrail",
            )

    class _MockBoto3:
        @staticmethod
        def client(name, region_name, **_kw):
            return _MockBedrock()

    import sys as _sys
    monkeypatch.setitem(_sys.modules, "boto3", _MockBoto3)
    r = doctor._Result()
    doctor._check_guardrail(_Args(region="us-east-1"), r)
    assert r.fails == 1


def test_check_prompts_warns_when_maintainer_profile_bypasses_custom_prompts(monkeypatch, tmp_path):
    # Only base secrets exist; under the maintainer profile three stages load bundled files instead.
    from shadow import prompts
    (tmp_path / ".shadow.yml").write_text("review:\n  profile: maintainer\n")
    monkeypatch.delenv("BOT_REVIEW_PROFILE", raising=False)
    for _stage, env_var, filename, _fb in prompts._ACTIVE_PROMPTS:
        monkeypatch.setenv(f"SM_{env_var}", f"acme/{filename[:-4]}-prompt")
    monkeypatch.setattr(prompts, "_read_from_sm", lambda name: "" if "maintainer" in name else "custom")
    r = doctor._Result()
    try:
        doctor._check_prompts_loadable(_Args(repo_root=str(tmp_path)), r)
    finally:
        prompts.set_profile("precise")
    # Core critic/reporter fail closed on the maintainer-secret miss; the commit prompt only warns.
    assert (r.fails, r.warns) == (1, 0)


def test_check_shadow_yml_fails_on_src_dir_runtime_rejects(tmp_path):
    (tmp_path / ".shadow.yml").write_text("codebase:\n  src_dir: ../..\n")
    r = doctor._Result()
    doctor._check_shadow_yml(_Args(repo_root=str(tmp_path)), r)
    assert r.fails == 1


@pytest.mark.parametrize("body", ["codebase: src\n", "- a\n- b\n", "codebase:\n  src_dir: 5\n"])
def test_check_shadow_yml_survives_odd_yaml(tmp_path, body):
    (tmp_path / ".shadow.yml").write_text(body)
    doctor._check_shadow_yml(_Args(repo_root=str(tmp_path)), doctor._Result())


def test_doctor_aws_clients_fail_fast(monkeypatch):
    # botocore's default 60s timeout with retries would stall a preflight check for minutes.
    import boto3
    from botocore.exceptions import BotoCoreError
    seen = {}

    def _client(name, **kw):
        seen[name] = kw.get("config")
        raise BotoCoreError()
    monkeypatch.setattr(boto3, "client", _client)
    monkeypatch.setenv("GUARDRAIL_ID", "gr-x")
    args = _Args(region="us-east-1", repo_root="/nonexistent")
    doctor._check_sts_caller(args, doctor._Result(), "arn")
    doctor._check_guardrail(args, doctor._Result())
    monkeypatch.setattr(boto3, "client", lambda name, **kw: seen.__setitem__(name, kw.get("config")) or _Never())
    doctor._check_bedrock_access(args, doctor._Result())
    assert set(seen) == {"sts", "bedrock", "bedrock-runtime"}
    for cfg in seen.values():
        assert cfg.connect_timeout <= 5 and cfg.read_timeout <= 30 and cfg.retries["max_attempts"] <= 2


def _bedrock_probe_calls(monkeypatch, tmp_path, critic_model):
    import boto3

    calls = []

    class _Bedrock:
        def converse(self, **kwargs):
            calls.append(kwargs)
            return {}

    monkeypatch.setattr(boto3, "client", lambda name, **_kwargs: _Bedrock())
    monkeypatch.setenv("BEDROCK_MODEL_ID", "same-model")
    monkeypatch.setenv("BEDROCK_CRITIC_MODEL_ID", critic_model)
    monkeypatch.setenv("BEDROCK_CRITIC_FALLBACK_MODEL_ID", critic_model)
    monkeypatch.setenv("BEDROCK_REPORTER_MODEL_ID", "reporter-model")
    monkeypatch.setenv("BEDROCK_ISSUE_MODEL_ID", "reporter-model")

    result = doctor._Result()
    doctor._check_bedrock_access(
        _Args(region="us-east-1", repo_root=str(tmp_path)), result,
    )
    assert result.fails == 0
    return calls


def test_critic_equal_to_investigator_is_probed_once_with_schema(monkeypatch, tmp_path):
    calls = _bedrock_probe_calls(monkeypatch, tmp_path, "same-model")

    critic_calls = [call for call in calls if call["modelId"] == "same-model"]
    assert len(critic_calls) == 1
    assert "outputConfig" in critic_calls[0]


def test_distinct_critic_is_probed_with_schema(monkeypatch, tmp_path):
    calls = _bedrock_probe_calls(monkeypatch, tmp_path, "critic-model")

    critic_calls = [call for call in calls if call["modelId"] == "critic-model"]
    assert len(critic_calls) == 1
    assert "outputConfig" in critic_calls[0]


class _Never:
    def converse(self, **_kw):
        return {}


def test_bedrock_client_construction_error_is_a_fail_not_a_crash():
    r = doctor._Result()
    doctor._check_bedrock_access(_Args(region="bad region!", repo_root="/nonexistent"), r)
    assert r.fails == 1
