"""emit_metrics' `reason` kwarg becomes a Reason dimension; the Throttled metric fires only for action=SKIP with a "throttled" reason."""
from datetime import datetime
from unittest import mock

import pytest

from shadow import cloudwatch as cw


def test_reason_dimension_attached_when_provided(monkeypatch):
    """The reason kwarg becomes a Reason dimension on every metric."""
    fake_client = mock.Mock()
    monkeypatch.setenv("GITHUB_REPOSITORY", "x/y")
    with mock.patch("boto3.client", return_value=fake_client):
        cw.emit_metrics(
            repository="org/repo",
            metrics={"totals": {}},
            action="ESCALATE",
            reason="rate_limited",
        )
    args, kwargs = fake_client.put_metric_data.call_args
    data = kwargs["MetricData"]
    for d in data:
        names = [dim["Name"] for dim in d["Dimensions"]]
        assert "Reason" in names
        reason_dim = next(dim for dim in d["Dimensions"] if dim["Name"] == "Reason")
        assert reason_dim["Value"] == "rate_limited"


def test_reason_dimension_omitted_when_not_provided(monkeypatch):
    """Without a reason kwarg there is no Reason dimension, so existing dashboards keep working."""
    fake_client = mock.Mock()
    monkeypatch.setenv("GITHUB_REPOSITORY", "x/y")
    with mock.patch("boto3.client", return_value=fake_client):
        cw.emit_metrics(
            repository="org/repo",
            metrics={"totals": {"input_tokens": 1, "output_tokens": 1}},
            action="RESPOND",
        )
    args, kwargs = fake_client.put_metric_data.call_args
    data = kwargs["MetricData"]
    for d in data:
        names = [dim["Name"] for dim in d["Dimensions"]]
        assert "Reason" not in names


def test_reason_truncated_to_dimension_limit():
    """A long reason is truncated under CloudWatch's 256-char dimension value limit."""
    dims = [{"Name": "Repository", "Value": "x"}, {"Name": "Pipeline", "Value": "agentic"}]
    long_reason = "a" * 500
    dims.append({"Name": "Reason", "Value": long_reason[:250]})
    fake_client = mock.Mock()
    with mock.patch("boto3.client", return_value=fake_client):
        cw.emit_metrics(
            repository="org/repo",
            metrics={"totals": {}},
            action="SKIP",
            reason=long_reason,
        )
    _args, kwargs = fake_client.put_metric_data.call_args
    for d in kwargs["MetricData"]:
        for dim in d["Dimensions"]:
            if dim["Name"] == "Reason":
                assert len(dim["Value"]) <= 256


def test_throttled_metric_fires_on_skip_throttled():
    """SKIP with a 'throttled' reason emits the dedicated Throttled metric."""
    dims = [
        {"Name": "Repository", "Value": "org/repo"},
        {"Name": "Pipeline", "Value": "agentic"},
        {"Name": "Reason", "Value": "throttled"},
    ]
    data = list(cw._build_metric_data(
        {"totals": {}}, "SKIP", dims, datetime.utcnow(),
    ))
    names = {d["MetricName"] for d in data}
    assert "Throttled" in names


def test_throttled_metric_does_not_fire_on_escalate():
    """ESCALATE emits no Throttled metric even with the reason set; it tracks the SKIP-rerun-later flow."""
    dims = [
        {"Name": "Repository", "Value": "x"},
        {"Name": "Pipeline", "Value": "agentic"},
        {"Name": "Reason", "Value": "throttled"},
    ]
    data = list(cw._build_metric_data({"totals": {}}, "ESCALATE", dims, datetime.utcnow()))
    names = {d["MetricName"] for d in data}
    assert "Throttled" not in names


def test_throttled_metric_does_not_fire_without_throttled_reason():
    """SKIP with another reason emits no Throttled metric."""
    dims = [
        {"Name": "Repository", "Value": "x"},
        {"Name": "Pipeline", "Value": "agentic"},
        {"Name": "Reason", "Value": "already_commented"},
    ]
    data = list(cw._build_metric_data({"totals": {}}, "SKIP", dims, datetime.utcnow()))
    names = {d["MetricName"] for d in data}
    assert "Throttled" not in names


def test_invocations_emitted_with_reason_dimension():
    """Invocations is the per-artifact counter and emits for every action."""
    dims = [
        {"Name": "Repository", "Value": "x"},
        {"Name": "Pipeline", "Value": "agentic"},
        {"Name": "Reason", "Value": "author_is_bot"},
    ]
    data = list(cw._build_metric_data({"totals": {}}, "SKIP", dims, datetime.utcnow()))
    names = {d["MetricName"] for d in data}
    assert "Invocations" in names


def test_emit_metrics_swallows_throttled_emission_failure(monkeypatch):
    """A put_metric_data failure is swallowed even with the extra Throttled metric, so observability never breaks posting."""
    from botocore.exceptions import ClientError
    fake_client = mock.Mock()
    fake_client.put_metric_data.side_effect = ClientError(
        {"Error": {"Code": "Throttled", "Message": "x"}}, "PutMetricData",
    )
    with mock.patch("boto3.client", return_value=fake_client):
        ok, _ = cw.emit_metrics(
            repository="org/repo", metrics={"totals": {}},
            action="SKIP", reason="throttled",
        )
    assert ok is False
