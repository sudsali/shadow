"""Best-effort CloudWatch metrics emitter; a failure never blocks posting.
The IAM policy pins namespace `Shadow`, so another SHADOW_CLOUDWATCH_NAMESPACE gets AccessDenied."""
import logging
import os
from datetime import datetime, timezone

logger = logging.getLogger("shadow")


_DEFAULT_NAMESPACE = "Shadow"


def emit_metrics(*, repository, metrics, action, pipeline="agentic", region=None, reason=None,
                  base_metrics=True, post_failure_count=0, slack_failure_count=0):
    """Return (ok, reason); never raises. Only `reason`'s prefix before `:` becomes a dimension.
    base_metrics=False emits only the failure counters, so Invocations is not double-counted."""
    if os.getenv("SHADOW_CLOUDWATCH_DISABLED", "").lower() == "true":
        return False, "disabled by env"
    namespace = os.getenv("SHADOW_CLOUDWATCH_NAMESPACE", _DEFAULT_NAMESPACE)
    if namespace != _DEFAULT_NAMESPACE:
        # Otherwise every metric is dropped by AccessDenied with no trace.
        logger.error(
            "SHADOW_CLOUDWATCH_NAMESPACE=%r differs from CFN-pinned %r; "
            "PutMetricData will fail with AccessDenied. Update the IAM "
            "policy condition or unset the env var.",
            namespace, _DEFAULT_NAMESPACE,
        )
    if not repository:
        return False, "no repository dimension"

    try:
        import boto3
        from botocore.exceptions import ClientError, BotoCoreError, NoCredentialsError
        from botocore.config import Config
    except ImportError:
        return False, "boto3 unavailable"

    try:
        # botocore defaults (60s timeouts, 5 attempts) would stall the run on an unreachable endpoint.
        client = boto3.client("cloudwatch", region_name=region or os.getenv("AWS_REGION") or "us-east-1",
                              config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2}))
    except (ClientError, BotoCoreError, NoCredentialsError) as e:
        return False, f"cloudwatch client init failed: {type(e).__name__}"

    timestamp = datetime.now(tz=timezone.utc)
    dims = [
        {"Name": "Repository", "Value": repository},
        {"Name": "Pipeline", "Value": pipeline},
    ]
    if reason:
        # Each distinct dimension value is a billed metric stream, so drop the ": model:Exc" detail.
        reason_str = str(reason).strip().split(":", 1)[0].strip()
        # Truncate to dimension-value limit; CloudWatch rejects above 256.
        dims.append({"Name": "Reason", "Value": reason_str[:250] or "unknown"})
    data = list(_build_metric_data(metrics, action, dims, timestamp,
                                    base_metrics=base_metrics,
                                    post_failure_count=post_failure_count,
                                    slack_failure_count=slack_failure_count))
    if not data:
        return False, "no metrics to emit"

    try:
        client.put_metric_data(Namespace=namespace, MetricData=data)
    except (ClientError, BotoCoreError, NoCredentialsError) as e:
        # Never fail the bot for an observability hiccup.
        logger.warning("CloudWatch emit failed (%s); continuing", type(e).__name__)
        return False, f"put_metric_data failed: {type(e).__name__}"
    return True, f"emitted {len(data)} metrics"


def _build_metric_data(metrics, action, dims, timestamp,
                        base_metrics=True, post_failure_count=0,
                        slack_failure_count=0):
    if not isinstance(metrics, dict):
        return

    def _is_real_number(v):
        # bool is an int subclass; a stray True must not emit as 1.0.
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    def _datum(name, value, unit="None"):
        return {
            "MetricName": name,
            "Dimensions": dims,
            "Timestamp": timestamp,
            "Unit": unit,
            "Value": float(value),
        }

    if base_metrics:
        cost_total = (metrics.get("cost_usd") or {}).get("total")
        if _is_real_number(cost_total):
            yield _datum("CostPerPR", cost_total, unit="None")

        overturn = metrics.get("critic_overturn_rate")
        if _is_real_number(overturn):
            yield _datum("CriticOverturnRate", overturn * 100.0, unit="Percent")

        totals = metrics.get("totals") or {}
        in_tok, out_tok = (v if _is_real_number(v) else 0 for v in (totals.get("input_tokens"), totals.get("output_tokens")))
        yield _datum("InputTokens", in_tok, unit="Count")
        yield _datum("OutputTokens", out_tok, unit="Count")

        yield _datum("Invocations", 1, unit="Count")
        if action == "ESCALATE":
            yield _datum("Escalations", 1, unit="Count")
        # A throttle storm would otherwise hide inside normal triage SKIP volume.
        if action == "SKIP":
            for d in dims:
                if d.get("Name") == "Reason" and "throttled" in str(d.get("Value", "")):
                    yield _datum("Throttled", 1, unit="Count")
                    break

    if post_failure_count > 0:
        yield _datum("PostFailures", post_failure_count, unit="Count")

    # Slack failures never fail the run, so this is the only signal a Slack-only team's channel went dark.
    if slack_failure_count > 0:
        yield _datum("SlackDeliveryFailures", slack_failure_count, unit="Count")
