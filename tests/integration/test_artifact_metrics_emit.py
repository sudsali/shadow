"""Every _write_artifact call emits CloudWatch metrics, including SKIP and ESCALATE paths outside the agent pipeline."""
import importlib
import json
import os
from unittest import mock

import pytest


@pytest.fixture(autouse=True)
def _run_context(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_REPOSITORY", "sudsali/shadow")
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("ISSUE_NUMBER", "42")
    artifact = tmp_path / "bot_result.json"
    monkeypatch.setenv("ARTIFACT_PATH", str(artifact))
    yield


def _import():
    from shadow import main as shadow_main
    importlib.reload(shadow_main)
    return shadow_main


def test_skip_artifact_emits_cloudwatch():
    """A SKIP write reaches the CloudWatch emitter so Invocations counts every run."""
    m = _import()
    with mock.patch.object(m, "_emit_cloudwatch_for_artifact") as emit:
        m._write_artifact({"action": "SKIP", "reason": "author_is_bot"})
    emit.assert_called_once()
    args, _ = emit.call_args
    assert args[0]["action"] == "SKIP"
    assert args[0]["reason"] == "author_is_bot"


def test_escalate_artifact_emits_cloudwatch():
    """ESCALATE writes from non-pipeline paths also emit."""
    m = _import()
    with mock.patch.object(m, "_emit_cloudwatch_for_artifact") as emit:
        m._write_artifact({
            "action": "ESCALATE", "reason": "prompt_load_failed",
            "labels": [], "response": "",
        })
    emit.assert_called_once()
    args, _ = emit.call_args
    assert args[0]["reason"] == "prompt_load_failed"


def test_emit_cloudwatch_for_artifact_uses_reason_dim(monkeypatch):
    """The artifact's reason propagates to the Reason dimension."""
    m = _import()
    captured = {}

    def fake_emit(*, repository, metrics, action, pipeline, reason):
        captured["reason"] = reason
        captured["action"] = action
        return True, "ok"

    # Patch the module attribute; sys.modules mocking fails once shadow.cloudwatch is imported.
    from shadow import cloudwatch as cw
    with mock.patch.object(cw, "emit_metrics", fake_emit):
        m._emit_cloudwatch_for_artifact({
            "action": "SKIP", "reason": "throttled", "metrics": {"totals": {}},
        })
    assert captured["reason"] == "throttled"
    assert captured["action"] == "SKIP"


def test_emit_cloudwatch_falls_back_to_action_when_no_reason(monkeypatch):
    """An artifact without a reason still emits, with the action as the Reason."""
    m = _import()
    captured = {}

    def fake_emit(*, repository, metrics, action, pipeline, reason):
        captured["reason"] = reason
        return True, "ok"

    from shadow import cloudwatch as cw
    with mock.patch.object(cw, "emit_metrics", fake_emit):
        m._emit_cloudwatch_for_artifact({"action": "RESPOND"})
    assert captured["reason"] == "RESPOND"


def test_emit_cloudwatch_skips_when_no_repository(monkeypatch):
    """With no GITHUB_REPOSITORY the emit is skipped, so local runs cannot spam a real CloudWatch namespace."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    m = _import()
    from shadow import cloudwatch as cw
    fake_emit = mock.Mock()
    with mock.patch.object(cw, "emit_metrics", fake_emit):
        m._emit_cloudwatch_for_artifact({"action": "SKIP", "reason": "x"})
    fake_emit.assert_not_called()


def test_post_failure_emits_dedicated_metric_without_invocations_double_count():
    """A failed post emits PostFailures with base_metrics=False so analyze()'s Invocations are not doubled."""
    m = _import()
    captured = {}

    def fake_emit(*, repository, metrics, action, pipeline, reason,
                   base_metrics=True, post_failure_count=0):
        captured["reason"] = reason
        captured["base_metrics"] = base_metrics
        captured["pipeline"] = pipeline
        captured["post_failure_count"] = post_failure_count
        return True, "ok"

    from shadow import cloudwatch as cw
    with mock.patch.object(cw, "emit_metrics", fake_emit):
        m._emit_post_metrics("RESPOND", {"comment": False, "labels": True}, "agentic")
    assert captured.get("reason") == "post_failure"
    assert captured.get("base_metrics") is False
    assert captured.get("pipeline") == "agentic"
    assert captured.get("post_failure_count") == 1


def test_post_failure_no_emit_when_all_succeeded():
    """An all-True posted_status emits nothing, so the alert stays quiet on healthy days."""
    m = _import()
    from shadow import cloudwatch as cw
    fake_emit = mock.Mock()
    with mock.patch.object(cw, "emit_metrics", fake_emit):
        m._emit_post_metrics("RESPOND", {"comment": True, "labels": True}, "agentic")
    fake_emit.assert_not_called()


@pytest.mark.parametrize("data, expected", [({"is_pr": False}, "issue"), ({"is_pr": True}, "agentic"),
                                            ({}, "issue"), ({"pipeline": "agentic"}, "agentic")])
def test_artifact_metrics_name_the_surface(data, expected):
    m = _import()
    captured = {}

    def fake_emit(*, repository, metrics, action, pipeline, reason):
        captured["pipeline"] = pipeline
        return True, "ok"
    from shadow import cloudwatch as cw
    with mock.patch.object(cw, "emit_metrics", fake_emit):
        m._emit_cloudwatch_for_artifact({"action": "ESCALATE", "metrics": {"totals": {}}, **data})
    assert captured["pipeline"] == expected
