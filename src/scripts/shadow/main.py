"""
Shadow — analyze/act orchestration.

  analyze: runs the 3-agent pipeline and writes a JSON artifact
  act:     reads the artifact and posts to GitHub/Slack
"""

import datetime
import enum
import hashlib
import json
import logging
import os
import posixpath
import re
import sys
import time
import unicodedata
import uuid
import dataclasses
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .config import Config, _DEFAULT_MODEL, _DEFAULT_REPORTER_MODEL, _scrub_model_id
from . import shadow_config
from .bedrock_client import BedrockClient
from .github_client import GitHubClient, _MAX_CODEBASE_MAP_CHARS
from .knowledge_base import KnowledgeBase
from .slack_client import SlackClient
from . import sanitizer as sanitizer_mod
from .sanitizer import sanitize
from . import prompts
from . import agent_loop
from .tools import TOOL_SPECS, ToolRunner, _MAX_RESULT_CHARS
from .untrusted import (
    UNTRUSTED_REMINDER as _UNTRUSTED_REMINDER,
    clean_code as _clean_code,
    clean_prose as _clean_prose,
    neutralize_struct_tags as _neutralize_struct_tags,
)

logger = logging.getLogger("shadow")

ARTIFACT_PATH = os.getenv("ARTIFACT_PATH", "/tmp/bot_result.json")


class PipelineEvent(enum.Enum):
    """Events surfaced by _run_critic_and_reporter; an enum so a typo raises instead of falling through to RESPOND."""
    NO_CONFIRMED_FINDINGS = "no_confirmed_findings"
    CRITIC_FAILED = "critic_failed"
    REPORTER_DEADLINE_EXCEEDED = "reporter_deadline_exceeded"
    REPORTER_FAILED = "reporter_failed"
    REPORTER_FINDINGS_UNPOSTABLE = "reporter_findings_unpostable"
    UNKNOWN_PIPELINE_EVENT = "unknown_pipeline_event"


_CRITIC_STAGE_EVENTS = frozenset({
    PipelineEvent.NO_CONFIRMED_FINDINGS,
    PipelineEvent.CRITIC_FAILED,
})
_ESCALATE_EVENTS = frozenset({
    PipelineEvent.CRITIC_FAILED,
    PipelineEvent.REPORTER_DEADLINE_EXCEEDED,
    PipelineEvent.REPORTER_FAILED,
    PipelineEvent.REPORTER_FINDINGS_UNPOSTABLE,
    PipelineEvent.UNKNOWN_PIPELINE_EVENT,
})


def _allowed_labels_block(cfg):
    # The prompts name labels by reference, so an adopter's `allowed_labels` actually reach the model.
    return f"\n<allowed_labels>{', '.join(sorted(cfg.allowed_labels))}</allowed_labels>"


def _render(template_str, **kwargs):
    """Render a template via per-call unique tokens so a value containing `{other_var}` is never expanded."""
    token_id = uuid.uuid4().hex
    tokens = {}
    result = template_str
    for key, value in kwargs.items():
        token = f"__TMPL_{token_id}_{key}__"
        result = result.replace("{" + key + "}", token)
        tokens[token] = str(value)
    for token, value in tokens.items():
        result = result.replace(token, value)
    return result


def _load_schema(name):
    path = os.path.join(os.path.dirname(__file__), "schemas", name)
    with open(path) as f:
        return f.read()


ISSUE_RESPONSE_SCHEMA = _load_schema("issue_response.json")
PR_REVIEW_SCHEMA = _load_schema("pr_review_response.json")
FOLLOWUP_SCHEMA = _load_schema("followup_response.json")
# Room for one analysis entry per finding on a big PR; a reply cut off at the cap posts nothing.
_REPORTER_MAX_TOKENS = 32000


def _str_field(val):
    """Return val if it is a str, else ""; a model can emit list/dict/int where the schema says string."""
    return val if isinstance(val, str) else ""


def _bedrock_unavailable_reason(bedrock):
    """Return "bedrock_unavailable: <model_id>:<exception_class>" naming the failed model,
    "model_incomplete: <model_id>:stopReason=<reason>" when the model replied but did not finish,
    or bare "bedrock_unavailable" when no failure was recorded (e.g. breaker already open)."""
    try:
        last = bedrock.last_failed_model()
    except (AttributeError, TypeError):
        return "bedrock_unavailable"
    if not last:
        return "bedrock_unavailable"
    model_id, exc_name = last
    kind = "model_incomplete" if exc_name.startswith("stopReason=") else "bedrock_unavailable"
    return f"{kind}: {model_id}:{exc_name}"


def _bedrock_throttled(bedrock):
    """True iff the last Bedrock failure was a throttle; callers SKIP instead of ESCALATE so a capacity blip pages no one."""
    try:
        return bool(bedrock.last_failure_was_throttle())
    except (AttributeError, TypeError):
        return False


def _nested_get(d, *keys, default=""):
    """Walk nested dicts, returning default on a missing key or an intermediate null (GitHub nulls deleted users/branches)."""
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
    return cur if cur is not None else default


def analyze():
    # Sanitizer events are module state; a prior run's events must not land in this artifact.
    sanitizer_mod.reset_security_events()
    cfg = Config()
    prompts.set_profile(cfg.review_profile)
    gh = GitHubClient(cfg)
    bedrock = BedrockClient(cfg)
    kb = KnowledgeBase(cfg)
    kb.load()

    number = cfg.issue_number
    is_followup = cfg.event_type == "issue_comment" and cfg.event_action == "created"

    item = None
    if cfg.event_type in ("pull_request", "pull_request_target"):
        is_pr = True
    elif cfg.event_type in ("issues", "issue_comment"):
        is_pr = False
    else:
        item = gh.get_issue(number)
        is_pr = bool(item and item.get("pull_request"))
        if is_pr:
            item = None  # the issue payload has no head SHA

    if item is None:
        item = gh.get_pr(number) if is_pr else gh.get_issue(number)
    if not item:
        _write_artifact({"action": "SKIP", "reason": "fetch_failed", "is_pr": is_pr})
        return

    # is_pr routes the run and is False for a comment on a PR; act() needs what the item is when its own lookup fails.
    on_pr = is_pr or bool(item.get("pull_request"))

    # The footer must name the model that actually runs on this surface, including on early exits.
    surface_model_id = cfg.bedrock_model_id if is_pr else cfg.issue_model_id

    author = _nested_get(item, "user", "login", default="")
    if author.endswith("[bot]"):
        _write_artifact({"action": "SKIP", "reason": "author_is_bot", "is_pr": is_pr})
        return

    if item.get("state") == "closed" and not is_pr:
        _write_artifact({"action": "SKIP", "reason": "issue_closed"})
        return

    title = item.get("title", "") or ""
    body = item.get("body", "") or ""
    html_url = item.get("html_url", "")
    comments_data = gh.get_comments(number)
    if comments_data is None:
        _write_artifact({"action": "SKIP", "reason": "fetch_failed", "is_pr": is_pr})
        return
    comments_text = _format_comments(comments_data)

    is_pr_update = is_pr and cfg.event_action == "synchronize"
    is_reopened = not is_pr and cfg.event_action == "reopened"

    if is_reopened:
        if _has_escalate_label(item, cfg):
            _write_artifact({"action": "SKIP", "reason": "already_escalated"})
            return
        _write_artifact({
            "action": "ESCALATE", "labels": [], "response": "",
            "reason": "issue_reopened", "title": title,
            "html_url": html_url, "number": number, "is_pr": is_pr, "on_pr": on_pr,
            "prompt_id": "n/a", "model_id": surface_model_id,
        })
        return

    # A manual run on a PR is a maintainer asking for a review, e.g. after a push run never started.
    is_manual_pr_run = is_pr and cfg.event_type == "workflow_dispatch"
    if not is_followup and not is_pr_update and not is_manual_pr_run and any(
            _is_bot_comment(c, cfg) for c in comments_data):
        _write_artifact({"action": "SKIP", "reason": "already_commented", "is_pr": is_pr})
        return

    # Close/reopen or title edits sidestep the per-item guards; this cap must run before any Bedrock work.
    if cfg.max_runs_per_hour > 0:
        recent = gh.count_recent_workflow_runs_for_item(number)
        if recent is not None and recent >= cfg.max_runs_per_hour:
            logger.warning("Rate limit hit on #%s: %d runs in last hour (cap %d)",
                           number, recent, cfg.max_runs_per_hour)
            if _has_escalate_label(item, cfg):  # hand off once; a repeat ack and Slack page would be the spam it guards against
                _write_artifact({"action": "SKIP", "reason": "already_escalated"})
                return
            # act() adds the branded rate-limit label (keyed on this reason).
            _write_artifact({
                "action": "ESCALATE",
                "labels": [cfg.escalate_label],
                "response": "",
                "reason": "rate_limited",
                "title": title, "html_url": html_url, "number": number, "is_pr": is_pr, "on_pr": on_pr,
                "prompt_id": "n/a", "model_id": surface_model_id,
            })
            return

    if is_followup and comments_data:
        # After a hand-off the bot stays silent until a maintainer clears the label.
        if _has_escalate_label(item, cfg):
            _write_artifact({"action": "SKIP", "reason": "already_escalated"})
            return
        if _is_bot_comment(comments_data[-1], cfg):
            _write_artifact({"action": "SKIP", "reason": "bot_last_comment"})
            return
        if _bot_reply_count(comments_data, cfg) == 0:
            _write_artifact({"action": "SKIP", "reason": "not_in_thread"})
            return
        if str(_nested_get(comments_data[-1], "user", "login", default="")).endswith("[bot]"):
            _write_artifact({"action": "SKIP", "reason": "comment_from_bot"})
            return
        if _bot_reply_count(comments_data, cfg) >= cfg.max_bot_replies:
            _write_artifact({
                "action": "ESCALATE", "labels": [], "response": "",
                "reason": "max_replies_reached", "title": title,
                "html_url": html_url, "number": number, "is_pr": is_pr, "on_pr": on_pr,
                "prompt_id": "n/a", "model_id": surface_model_id,
            })
            return
        if _user_dissatisfied(comments_data, cfg):
            _write_artifact({
                "action": "ESCALATE", "labels": [], "response": "",
                "reason": "user_dissatisfied", "title": title,
                "html_url": html_url, "number": number, "is_pr": is_pr, "on_pr": on_pr,
                "prompt_id": "n/a", "model_id": surface_model_id,
            })
            return

    issue_text = f"{title} {body}"
    # Operator and repo content go into tagged envelopes below, so clean it once, here.
    context = _clean_prose(kb.build_context(issue_text))[:cfg.max_context_chars]
    codebase_map = _clean_map(gh.get_codebase_map() if not is_followup else "", _MAX_CODEBASE_MAP_CHARS)

    if is_pr and cfg.agent_pipeline:
        _run_agent_pipeline(
            cfg=cfg, gh=gh, bedrock=bedrock,
            number=number, title=title, body=body, html_url=html_url, item=item,
            context=context, codebase_map=codebase_map,
            comments_data=comments_data, is_pr_update=is_pr_update,
        )
        return

    if is_pr:
        # A distinct reason so on-call doesn't hunt for missing prompts when the cause is a flag.
        _write_artifact({"action": "ESCALATE", "labels": [], "response": "",
            "reason": "pipeline_disabled", "title": title, "html_url": html_url,
            "number": number, "is_pr": True, "prompt_id": "n/a", "model_id": surface_model_id})
        return

    if is_followup:
        tmpl = prompts.get_followup_prompt()
        if not tmpl:
            _write_artifact({"action": "ESCALATE", "labels": [], "response": "",
                "reason": "prompt_load_failed", "title": title, "html_url": html_url,
                "number": number, "is_pr": is_pr, "on_pr": on_pr, "prompt_id": "n/a", "model_id": surface_model_id})
            return
        system_prompt = tmpl + f"\n\n<knowledge_base>\n{context}\n</knowledge_base>"
        user_prompt = _format_issue_input(title, body, comments_text)
        prompt_id = prompts.prompt_version(tmpl)
    else:
        tmpl = prompts.get_issue_prompt()
        if not tmpl:
            _write_artifact({"action": "ESCALATE", "labels": [], "response": "",
                "reason": "prompt_load_failed", "title": title, "html_url": html_url,
                "number": number, "is_pr": is_pr, "on_pr": on_pr, "prompt_id": "n/a", "model_id": surface_model_id})
            return
        system_prompt = tmpl + (
            f"\n\n<knowledge_base>\n{context}\n</knowledge_base>\n"
            f"<codebase_map>\n{codebase_map}\n</codebase_map>"
        ) + _allowed_labels_block(cfg)
        user_prompt = _format_issue_input(title, body, comments_text)
        prompt_id = prompts.prompt_version(tmpl)

    schema = FOLLOWUP_SCHEMA if is_followup else ISSUE_RESPONSE_SCHEMA
    # The issue model must accept structured output (outputConfig.textFormat); `doctor` probes it.
    raw = bedrock.invoke(system_prompt, user_prompt, json_schema=schema,
                         cache_prefix=True, model_id=cfg.issue_model_id)

    if raw is None:
        if _bedrock_throttled(bedrock):
            _write_artifact({
                "action": "SKIP", "reason": "throttled",
                "number": number, "is_pr": is_pr, "on_pr": on_pr,
            })
            return
        _write_artifact({
            "action": "ESCALATE", "labels": [], "response": "",
            "reason": _bedrock_unavailable_reason(bedrock), "title": title,
            "html_url": html_url, "number": number, "is_pr": is_pr, "on_pr": on_pr,
            "prompt_id": prompt_id, "model_id": surface_model_id,
        })
        return

    parsed = _parse_response(raw, is_pr)

    if parsed.get("read_files") and cfg.enable_repo_search:
        snippets = _read_requested_files(gh, parsed["read_files"], cfg)
        if snippets:
            respond_tmpl = prompts.get_issue_respond_prompt()
            if not respond_tmpl:
                # Fail closed: the model flagged its first-pass answer insufficient, so never post it silently.
                _write_artifact({
                    "action": "ESCALATE", "labels": [], "response": "",
                    "reason": "prompt_load_failed: issue_respond", "title": title,
                    "html_url": html_url, "number": number, "is_pr": is_pr, "on_pr": on_pr,
                    "prompt_id": "n/a", "model_id": surface_model_id,
                })
                return
            respond_system = respond_tmpl + (
                f"\n\n<knowledge_base>\n{context}\n</knowledge_base>\n"
                f"<source_code>\n{snippets}\n</source_code>"
            ) + _allowed_labels_block(cfg)
            respond_user = _format_issue_input(title, body, comments_text)
            raw2 = bedrock.invoke(respond_system, respond_user,
                                  json_schema=ISSUE_RESPONSE_SCHEMA,
                                  model_id=cfg.issue_model_id)
            if raw2 is None:
                # Fail closed as above: never fall back to the first-pass answer.
                if _bedrock_throttled(bedrock):
                    _write_artifact({
                        "action": "SKIP", "reason": "throttled",
                        "number": number, "is_pr": is_pr, "on_pr": on_pr,
                    })
                    return
                _write_artifact({
                    "action": "ESCALATE", "labels": [], "response": "",
                    "reason": _bedrock_unavailable_reason(bedrock), "title": title,
                    "html_url": html_url, "number": number, "is_pr": is_pr, "on_pr": on_pr,
                    "prompt_id": prompts.prompt_version(respond_tmpl),
                    "model_id": surface_model_id,
                })
                return
            parsed2 = _parse_response(raw2, is_pr)
            parsed2["labels"] = parsed2.get("labels") or parsed.get("labels", [])
            parsed = parsed2
            if parsed.get("action") == "CLOSE":  # the respond prompt reserves CLOSE for first-pass triage
                parsed["action"] = "ESCALATE"
            # The footer must name the prompt that produced the posted answer.
            prompt_id = prompts.prompt_version(respond_tmpl)

    action, labels, extra = parsed["action"], parsed.get("labels", []), {}
    # A reported bug needs a maintainer even when the answer is right; ESCALATE still posts the reply.
    if action == "RESPOND" and not is_followup and cfg.escalate_bug_reports \
            and isinstance(labels, list) and "bug" in labels:
        action, extra = "ESCALATE", {"reason": "bug_reported"}
    _write_artifact({
        "action": action, "labels": labels,
        "response": parsed.get("response", ""),
        "inline_comments": parsed.get("inline_comments", []),
        "title": title, "html_url": html_url, "number": number, **extra,
        "is_pr": is_pr, "on_pr": on_pr, "prompt_id": prompt_id, "model_id": surface_model_id,
    })


_SHA_RE = re.compile(r"[0-9a-f]{40}")
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9._:/-]{1,128}")


def _live_head(gh, number):
    pr = gh.get_pr(number)
    return _nested_get(pr, "head", "sha") if isinstance(pr, dict) else ""


def _validated_inline_comment(ic, comment):
    """Rebuild a forgeable artifact entry from checked fields; the poster prints `file` in a code span and indexes by it."""
    path = _canonicalize_path(ic["file"]) if isinstance(ic.get("file"), str) else ""
    entry = {"file": path or "unknown", "comment": comment, "line": None}
    for key in ("line", "start_line"):
        n = ic.get(key)
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            entry[key] = n
    if entry.get("start_line") is None:
        entry.pop("start_line", None)
    return entry


def _safe_id(value):
    """An artifact ID printed in the footer: plain identifier characters only; the footer wraps it in a code span."""
    return value if isinstance(value, str) and _SAFE_ID_RE.fullmatch(value) else "unknown"


_USER_ESCALATIONS = ("user_dissatisfied", "max_replies_reached", "issue_reopened", "bug_reported")


def act():
    # act() also calls sanitize(); reset so events from analyze() in the same process don't carry over.
    sanitizer_mod.reset_security_events()
    cfg = Config()
    gh = GitHubClient(cfg)
    slack = SlackClient(cfg)

    result = _read_artifact()
    if not result:
        logger.error("No artifact found")
        sys.exit(1)

    # Hard-fail on a replayed or tampered artifact rather than post stale findings.
    if os.getenv("SHADOW_VERIFY_ARTIFACT", "true").lower() != "false":
        ok, reason = _verify_artifact_integrity(result)
        if not ok:
            logger.error("Artifact integrity check failed: %s", reason)
            sys.exit(1)
    else:
        # Logged so an incident reviewer can tell "accepted any artifact" from "verified".
        logger.warning("SHADOW_VERIFY_ARTIFACT=false; integrity check skipped")

    action = result.get("action", "SKIP")
    if action not in ("SKIP", "RESPOND", "ESCALATE", "CLOSE"):
        logger.error("Invalid action in artifact: %r", action)
        sys.exit(1)

    # The stamp is an unkeyed hash, so act posts only to its own item and takes the link, title and PR flag from GitHub.
    number = cfg.issue_number
    if str(result.get("number", number)) != number:
        logger.error("Artifact targets #%r but this run is for #%s", result.get("number"), number)
        sys.exit(1)
    html_url = f"https://github.com/{cfg.repo}/issues/{number}"
    raw_labels = result.get("labels", [])
    if not isinstance(raw_labels, list):
        raw_labels = []
    labels = [l for l in raw_labels if isinstance(l, str) and l in cfg.allowed_labels]
    # Pins the review to the analyzed commit; "" omits commit_id so GitHub uses the current head.
    head_sha = result.get("head_sha", "")
    if not isinstance(head_sha, str) or not _SHA_RE.fullmatch(head_sha):
        head_sha = ""
    response = result.get("response", "")
    prompt_id = _safe_id(result.get("prompt_id"))
    model_id = _safe_id(result.get("model_id"))

    if action == "SKIP":
        logger.info("Skip #%s: %r", number, result.get("reason"))
        return

    live = gh.get_issue(number)
    live = live if isinstance(live, dict) else {}
    # When the lookup fails, what analyze() fetched decides, so a PR stays free of internal-failure comments.
    is_pr = "pull_request" in live if live else (
        cfg.event_type in ("pull_request", "pull_request_target") or result.get("on_pr", result.get("is_pr")) is True)
    title = " ".join(_clean_prose(str(live.get("title") or "")).split())[:200]

    footer = (
        f"\n\n---\n*Generated by AI (model: `{model_id}`, prompt: `{prompt_id}`) "
        f"— may not be fully accurate. Reply if this doesn't help.*"
    )
    # Scrubbed at load, so safe as a one-line markdown suffix.
    if cfg.bot_attribution:
        footer += f"\n*{cfg.bot_attribution}*"

    clean_marker = f"<!-- {cfg.bot_name}:clean -->"
    if action == "RESPOND":
        safe = sanitize(response)
        if safe is None:
            action = "ESCALATE"
            response = ""
        elif not safe and not result.get("inline_comments"):
            action = "ESCALATE"
            response = ""
        else:
            response = safe or ""
        # Auto-approve trusts the marker, so keep only the engine's own, and only while the reviewed commit is the PR head.
        had_marker = response.rstrip().endswith(clean_marker)
        if had_marker:
            response = response.rstrip()[:-len(clean_marker)].rstrip()
        response = _no_html_comments(response)

    if action == "RESPOND":
        inline_comments = result.get("inline_comments", [])
        if not isinstance(inline_comments, list):
            inline_comments = []
        # The model may paraphrase tool-read secrets into a comment; aux fields are already merged into it.
        sanitized_comments = []
        for ic in inline_comments:
            if not isinstance(ic, dict):
                continue
            raw_comment = ic.get("comment", "")
            if not isinstance(raw_comment, str):
                continue
            safe_comment = sanitize(raw_comment)
            if safe_comment is None:  # keep the line: dropping it could turn a non-clean review into nothing
                safe_comment = _WITHHELD
            sanitized_comments.append(_validated_inline_comment(ic, _no_html_comments(safe_comment)))
        inline_comments = sanitized_comments
        if had_marker and not inline_comments and head_sha and _live_head(gh, number) == head_sha:
            response = f"{response}\n{clean_marker}"
        posted_status = {"comment": None, "labels": None}
        if is_pr and inline_comments:
            posted_status["comment"] = bool(gh.post_pr_review(
                number, response + footer, inline_comments, event="COMMENT",
                commit_id=head_sha))
        elif is_pr and response and not inline_comments:
            posted_status["comment"] = bool(gh.post_pr_review(
                number, response + footer, [], event="COMMENT",
                commit_id=head_sha))
        elif not response and not inline_comments:
            logger.info(f"Skip #{number}: nothing to post after sanitization")
        else:
            posted_status["comment"] = bool(gh.post_comment(number, response + footer))
        posted_status["labels"] = bool(gh.add_labels(number, labels))
        # No Slack on RESPOND: Slack is the escalation channel, and pinging on handled items erodes its signal.
        if posted_status["comment"] is False:
            logger.error(f"Post comment failed on #{number} after retries")
        logger.info(f"Responded to #{number} (posted_status={posted_status})")
        _emit_post_metrics(action, posted_status, "agentic" if is_pr else "issue")

    elif action == "ESCALATE":
        reason = result.get("reason", "")
        # A PR hears only user hand-offs and a model reply; internal failures reach maintainers by label and Slack.
        # ESCALATE skips the RESPOND-path sanitize, and the response may carry tool-read secrets.
        safe_response = _no_html_comments(sanitize(response) or "") if response else ""
        silent = is_pr and reason not in _USER_ESCALATIONS and (reason or not safe_response.strip())
        if reason == "user_dissatisfied":
            ack = (
                "I understand my previous response wasn't helpful. "
                "I've notified the maintainer team and they will follow up directly." + footer
            )
        elif reason == "max_replies_reached":
            ack = (
                "I've reached the limit of what I can assist with on this issue. "
                "The maintainer team has been notified and will take over." + footer
            )
        elif reason == "issue_reopened":
            ack = (
                "This issue has been reopened. "
                "A maintainer has been notified and will follow up." + footer
            )
        else:
            if safe_response:
                ack = (
                    safe_response + "\n\n"
                    "This has also been flagged for our maintainer team to review." + footer
                )
            else:
                ack = (
                    "Thank you for reporting this.\n\n"
                    "This has been flagged for review by our maintainer team. "
                    "We'll get back to you as soon as possible." + footer
                )
        # The label must pre-exist in the repo; GitHub 422s unknown labels (logged, non-fatal).
        escalate_labels = list(labels)
        if cfg.escalate_label and cfg.escalate_label not in escalate_labels:
            escalate_labels.append(cfg.escalate_label)
        # Engine-generated, so added after the allowed_labels filter.
        if reason == "rate_limited":
            rate_label = f"{cfg.bot_name}:rate-limited"
            if rate_label not in escalate_labels:
                escalate_labels.append(rate_label)
        posted_status = {
            "comment": None if silent else bool(gh.post_comment(number, ack)),
            "labels": bool(gh.add_labels(number, escalate_labels)),
        }
        if not slack.send_escalation(number, title, html_url, escalate_labels):
            _emit_slack_failure_metric("agentic" if is_pr else "issue")
        if posted_status["comment"] is False:
            logger.error(f"Escalation comment failed on #{number} after retries")
        logger.info(f"Escalated #{number} (posted_status={posted_status})")
        _emit_post_metrics(action, posted_status, "agentic" if is_pr else "issue")

    elif action == "CLOSE" and not is_pr:
        msg = (
            "This issue may not be related to this project. "
            "The maintainer team has been notified and will review." + footer
        )
        gh.post_comment(number, msg)
        gh.add_labels(number, labels)
        if not slack.send_escalation(number, title, html_url, labels):
            _emit_slack_failure_metric("agentic" if is_pr else "issue")
        logger.info(f"Flagged #{number} as potentially off-topic")

    else:
        logger.warning(f"Unhandled action '{action}' for #{number}, escalating")
        if not is_pr:
            gh.post_comment(number, "This has been flagged for review by our maintainer team." + footer)
        if not slack.send_escalation(number, title, html_url, labels):
            _emit_slack_failure_metric("agentic" if is_pr else "issue")


def _is_bot_comment(comment, cfg):
    """True iff the author is exactly cfg.bot_actor; matching any `[bot]` would let dependabot
    and similar trip already_commented and silently disable reviews."""
    login = _nested_get(comment, "user", "login")
    return login == cfg.bot_actor


def _has_escalate_label(item, cfg):
    """True if the item already carries cfg.escalate_label; False on a missing or malformed labels field."""
    if not cfg.escalate_label or not isinstance(item, dict):
        return False
    labels = item.get("labels")
    if not isinstance(labels, list):
        return False
    for l in labels:
        if isinstance(l, dict) and l.get("name") == cfg.escalate_label:
            return True
    return False


def _bot_reply_count(comments, cfg):
    return sum(1 for c in comments if _is_bot_comment(c, cfg))


# Whole phrases only: loose substrings like "doesn't work" false-positive on ordinary bug reports.
_DISSATISFACTION_SIGNALS = [
    "not helpful",
    "this is wrong",
    "you got it wrong",
    "incorrect answer",
    "this didn't help",
    "didn't help me",
    "human help",
    "speak to a human",
    "talk to a human",
    "need a human",
    "please escalate",
    "escalate to maintainer",
    "needs human review",
]


def _user_dissatisfied(comments, cfg):
    """True if any user comment after the bot's last reply signals dissatisfaction.
    False when the bot has not replied yet; scans every later comment so a follow-up can't mask a complaint."""
    if not comments:
        return False
    last_bot_idx = -1
    for i, c in enumerate(comments):
        if _is_bot_comment(c, cfg):
            last_bot_idx = i
    if last_bot_idx < 0:
        return False
    for c in comments[last_bot_idx + 1:]:
        if _is_bot_comment(c, cfg):
            continue
        body = (c.get("body") or "").lower()
        if any(s in body for s in _DISSATISFACTION_SIGNALS):
            return True
    return False


def _parse_response(raw, is_pr):
    """Parse the structured model output; anything unusable (truncated, not an object) escalates with no public text."""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if not isinstance(parsed, dict):
        return {"action": "ESCALATE", "labels": [], "read_files": [], "response": "", "inline_comments": []}
    result = {
        "action": parsed.get("action", "ESCALATE"),
        "labels": parsed.get("labels", []),
        "read_files": parsed.get("read_files", []),
        "response": parsed.get("response", ""),
        "inline_comments": [],
    }
    if is_pr and result["action"] == "CLOSE":
        result["action"] = "ESCALATE"
    return result


def _safe_login(c):
    user = c.get("user")
    return user.get("login", "?") if isinstance(user, dict) else "?"


# A single comment can be 65 KB; both caps bound prompt-token cost on a noisy thread.
_PER_COMMENT_BODY_CAP = 4_000
_TOTAL_FEEDBACK_CAP = 50_000


def _truncate_body(body):
    if not isinstance(body, str):
        return ""
    if len(body) <= _PER_COMMENT_BODY_CAP:
        return body
    return body[:_PER_COMMENT_BODY_CAP] + "…[truncated]"


def _format_comments(comments):
    """Render a comment thread for the `<conversation>` block, cleaned so bodies can't escape it."""
    if not comments:
        return "(none)"
    out = []
    running = 0
    for c in comments:
        body = _truncate_body(_clean_prose(c.get("body", "")))
        line = f"{_safe_login(c)}: {body}"
        if running + len(line) > _TOTAL_FEEDBACK_CAP:
            out.append("…[remaining comments truncated]")
            break
        out.append(line)
        running += len(line) + 1
    return "\n".join(out)


def _format_pr_feedback(issue_comments, review_comments):
    """Render issue + review comments for `<existing_feedback>`, cleaned so bodies can't escape it."""
    parts = []
    running = 0

    def _append(line):
        nonlocal running
        if running + len(line) > _TOTAL_FEEDBACK_CAP:
            return False
        parts.append(line)
        running += len(line) + 1
        return True

    for c in issue_comments:
        body = _truncate_body(_clean_prose(c.get("body", "")))
        if not _append(f"{_safe_login(c)}: {body}"):
            parts.append("…[remaining comments truncated]")
            return "\n".join(parts)
    for c in review_comments:
        path = _clean_code(str(c.get("path", "")))
        line = c.get("line") or c.get("original_line") or "?"
        body = _truncate_body(_clean_prose(c.get("body", "")))
        if not _append(f"{_safe_login(c)} on {path}:{line}: {body}"):
            parts.append("…[remaining comments truncated]")
            return "\n".join(parts)
    return "\n".join(parts) if parts else "(no existing feedback)"


def _extract_diff_files(diff_text):
    """Return the set of canonicalized file paths a unified diff touches."""
    files = set()
    for line in diff_text.split("\n"):
        m = re.match(r'^diff --git a/.+ b/(.+)$', line)
        if m:
            files.add(_canonicalize_path(m.group(1)))
    return files


def _canonicalize_path(path):
    """Return the normalized repo-relative path, or "" for non-str, empty, absolute, drive-letter,
    or any path with a `..` segment (even one that normalizes inside the repo), `<`, a backtick or a control,
    format or line-separator character; callers drop "" findings."""
    if not isinstance(path, str) or not path:
        return ""
    # `<` and backtick carry markup into the posted review body or break out of its code span; control,
    # format and line-separator characters (Cc, Cf, Zl, Zp) reorder or hide the path.
    if "<" in path or "`" in path or any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in path):
        return ""
    # Only the exact `X:/` or `X:\` shape, so a POSIX name like `a:b.py` survives.
    if len(path) >= 3 and path[0].isascii() and path[0].isalpha() \
            and path[1] == ":" and path[2] in ("/", "\\"):
        return ""
    s = path.replace("\\", "/")
    if s.startswith("/"):
        return ""
    # Check before normpath: any `..` means malformed or injected output.
    for seg in s.split("/"):
        if seg == "..":
            return ""
    p = posixpath.normpath(s)
    if p == ".":
        return ""
    return p


def _clean_map(listing, cap):
    """The file map, cleaned and then capped at a line boundary, because cleaning grows a name that holds hidden characters."""
    listing = _clean_code(listing, anchored=False)
    if len(listing) > cap:
        cut = listing.rfind("\n", 0, cap + 1)
        listing = listing[:cut if cut > 0 else cap]
    return listing


def _read_requested_files(gh, file_paths, cfg):
    snippets = []
    for path in file_paths[:cfg.max_github_search_results]:
        path = _canonicalize_path(path)
        if not path:
            continue
        content = gh.read_local_file(path)
        if not content:
            content = gh.get_file_content(path, repo=cfg.upstream_repo)
        if content:
            content = _clean_code(content, anchored=False)[:_MAX_RESULT_CHARS]
            lang = getattr(cfg, "codebase_language", "") or ""
            snippets.append(f"### {_clean_code(path)}\n```{lang}\n{content}\n```")
    return "\n\n".join(snippets)


def _compute_run_binding():
    """Return a SHA-256 of (repo, run id, item); RUN_ATTEMPT is excluded so an act-only rerun still verifies."""
    parts = [
        os.getenv("GITHUB_REPOSITORY", ""),
        os.getenv("GITHUB_RUN_ID", ""),
        os.getenv("ISSUE_NUMBER", ""),
    ]
    # JSON-encode so no part can produce an ambiguous concatenation.
    raw = json.dumps(parts, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _stamp_artifact(data):
    """Add an _integrity block binding the body to the run; catches replay/swap, not a workflow-edit attacker."""
    # Hash without any old stamp so re-stamping stays verifiable.
    data.pop("_integrity", None)
    try:
        body = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as e:
        logger.error("Cannot stamp artifact (non-JSON-serializable): %s", e)
        return data
    body_digest = hashlib.sha256(body).hexdigest()
    binding = _compute_run_binding()
    combined = hashlib.sha256(
        body_digest.encode("ascii") + b"\x00" + binding.encode("ascii"),
    ).hexdigest()
    data["_integrity"] = {
        "schema_version": 1,
        "body_sha256": body_digest,
        "run_binding_sha256": binding,
        "stamp": combined,
    }
    return data


def _verify_artifact_integrity(data):
    """Return (ok, reason) for whether the artifact stamp matches this workflow run."""
    if not isinstance(data, dict):
        return False, "artifact is not a dict"
    stamp_block = data.get("_integrity")
    if not isinstance(stamp_block, dict):
        return False, "missing _integrity block (artifact predates integrity stamping)"
    expected_stamp = stamp_block.get("stamp")
    if not isinstance(expected_stamp, str) or len(expected_stamp) != 64:
        return False, "malformed stamp"
    payload = {k: v for k, v in data.items() if k != "_integrity"}
    try:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as e:
        return False, f"unserializable artifact body: {type(e).__name__}"
    body_digest = hashlib.sha256(body).hexdigest()
    binding = _compute_run_binding()
    actual = hashlib.sha256(
        body_digest.encode("ascii") + b"\x00" + binding.encode("ascii"),
    ).hexdigest()
    if actual != expected_stamp:
        if stamp_block.get("body_sha256") != body_digest:
            return False, "artifact body modified after analyze"
        if stamp_block.get("run_binding_sha256") != binding:
            return False, "artifact from different workflow_run (replay)"
        return False, "stamp mismatch"
    return True, "ok"


def _write_artifact(data):
    # Every artifact, SKIP included, carries provenance and security_events.
    if "provenance" not in data:
        data["provenance"] = _build_provenance_from_env()
    if "security_events" not in data:
        data["security_events"] = _build_security_events()
    # Atomic write: a SIGTERM at the job timeout must not leave half-written JSON.
    _stamp_artifact(data)
    os.makedirs(os.path.dirname(ARTIFACT_PATH) or "/tmp", exist_ok=True)
    tmp_path = ARTIFACT_PATH + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, ARTIFACT_PATH)
    # No `data` fields in the log: CodeQL clear-text-logging flags every artifact field.
    logger.info("Artifact written to %s", ARTIFACT_PATH)
    _emit_cloudwatch_for_artifact(data)


def _emit_post_metrics(action, posted_status, pipeline):
    """Emit PostFailures for act()-time GitHub post failures; best-effort, never raises.
    base_metrics=False because analyze() already emitted Invocations."""
    if not isinstance(posted_status, dict):
        return
    failures = sum(1 for v in posted_status.values() if v is False)
    if failures == 0:
        return
    repository = os.getenv("GITHUB_REPOSITORY", "")
    if not repository:
        return
    try:
        from . import cloudwatch as cw
        cw.emit_metrics(
            repository=repository,
            metrics={"totals": {}},
            action=action,
            pipeline=pipeline,
            reason="post_failure",
            base_metrics=False,
            post_failure_count=failures,
        )
    except (TypeError, AttributeError, KeyError, ValueError) as e:
        logger.warning("PostFailures emit error (%s); continuing", type(e).__name__)


def _emit_slack_failure_metric(pipeline):
    """Emit SlackDeliveryFailures; best-effort, never raises. Call only on a real delivery failure
    (disabled or dry-run Slack returns True)."""
    repository = os.getenv("GITHUB_REPOSITORY", "")
    if not repository:
        return
    try:
        from . import cloudwatch as cw
        cw.emit_metrics(
            repository=repository,
            metrics={"totals": {}},
            action="ESCALATE",
            pipeline=pipeline,
            reason="slack_failure",
            base_metrics=False,
            slack_failure_count=1,
        )
    except (TypeError, AttributeError, KeyError, ValueError) as e:
        logger.warning("SlackDeliveryFailures emit error (%s); continuing", type(e).__name__)


def _emit_cloudwatch_for_artifact(data):
    """Emit CloudWatch for an artifact; no-op without GITHUB_REPOSITORY. Reason falls back to the action."""
    repository = os.getenv("GITHUB_REPOSITORY", "")
    if not repository:
        return
    action = data.get("action", "SKIP")
    metrics = data.get("metrics") or {}
    reason = data.get("reason") or action
    pipeline = data.get("pipeline") or ("agentic" if data.get("is_pr") else "issue")
    try:
        from . import cloudwatch as cw
        ok, msg = cw.emit_metrics(
            repository=repository, metrics=metrics, action=action,
            pipeline=pipeline, reason=reason,
        )
        if ok:
            logger.info("CloudWatch metrics: %s", msg)
        else:
            logger.info("CloudWatch metrics not emitted: %s", msg)
    except (TypeError, AttributeError, KeyError, ValueError) as e:
        logger.warning("CloudWatch emit unexpected error (%s); continuing", type(e).__name__)


def _read_artifact():
    try:
        with open(ARTIFACT_PATH) as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Artifact read failed: {e}")
        return None


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


# Tolerates markdown bold and a missing colon so a bolded marker doesn't silently drop the finding.
_STATUS_CANDIDATE_RE = re.compile(
    r"STATUS[*`]*\s*:?[\s*`]*(?:CONFIRMED|UNVERIFIED)",
    re.IGNORECASE,
)


def _has_candidate_findings(notes):
    """True if the Investigator notes hold a CONFIRMED or UNVERIFIED finding, both of which the Critic must check."""
    if not notes:
        return False
    # A file path in a `## Scope:` header is attacker-chosen text, not a finding.
    return _STATUS_CANDIDATE_RE.search(re.sub(r"(?m)^## Scope: .*$", "", notes)) is not None


def _is_postable(c):
    """True for a finding with a repo-relative file and a positive line, the minimum GitHub accepts."""
    line = c.get("line")
    # bool is an int: {"line": true} would post on line 1.
    return bool(_canonicalize_path(c.get("file"))) and isinstance(line, int) \
        and not isinstance(line, bool) and line > 0


def _filter_and_format_inline_comments(comments, *, incremental_files, is_pr_update, profile="precise"):
    """Return the postable comments: valid file and positive line, incremental-diff files only and no NITs
    on re-review, with severity, evidence and refutation trail merged into a sanitized `comment`."""
    kept = []
    for c in comments:
        if not _is_postable(c):
            continue
        kept.append(dict(c, file=_canonicalize_path(c["file"])))
    if incremental_files and kept:
        kept = [c for c in kept if c["file"] in incremental_files]
    if is_pr_update and kept:
        kept = [c for c in kept if c.get("severity", "").upper() != "NIT"]
    formatted = []
    for c in kept:
        severity = c.get("severity", "")
        evidence = c.get("evidence", "")
        hypothesis = c.get("hypothesis", "")
        falsification = c.get("falsification_attempt", "")
        raw_comment = c.get("comment", "")
        prefix = f"**{severity}**: " if severity else ""
        suffix = "\n\n> " + evidence.replace("\n", "\n> ") if evidence else ""
        trail = _format_refutation_trail(hypothesis, falsification, keep_by_default=profile == "maintainer")
        merged = prefix + raw_comment + suffix + trail
        # Sanitize the merged body, or aux fields leak into the 7-day artifact.
        scrubbed = sanitize(merged)
        # A dropped finding would turn the review clean; keep its line with a fixed body instead.
        c["comment"] = _no_html_comments(scrubbed) if scrubbed is not None else prefix + _WITHHELD
        # Drop the raw aux fields so the artifact keeps only the sanitized form.
        c.pop("evidence", None)
        c.pop("trigger", None)
        c.pop("hypothesis", None)
        c.pop("falsification_attempt", None)
        formatted.append(c)
    return formatted


_WITHHELD = "Finding withheld: its text matched the output safety filter. Check this line by hand."


def _no_html_comments(text):
    # Finding text can reach the review body, where `<!-- shadow:clean -->` would read as a clean review.
    return text.replace("<!--", "&lt;!--")


def _scrub_for_details_block(val):
    """Return val stripped with every `</details>` escaped; matches any case and inner whitespace,
    since GitHub honours `</DETAILS>` and `</ details >` too. Non-str returns ""."""
    if not isinstance(val, str):
        return ""
    return re.sub(r"</\s*details\b[^>]*>", "&lt;/details&gt;", val.strip(), flags=re.IGNORECASE)


def _format_refutation_trail(hypothesis, falsification, keep_by_default=False):
    """Return hypothesis + falsification as a collapsed details block, or "" when both are blank."""
    h = _scrub_for_details_block(hypothesis)
    f = _scrub_for_details_block(falsification)
    if not h and not f:
        return ""
    summary = ("Refutation trail (the Critic found no code that disproves this)" if keep_by_default
               else "Refutation trail (why this survived the Critic's disprove pass)")
    lines = ["", "<details>", f"<summary>{summary}</summary>", ""]
    if h:
        lines.append(f"**Hypothesis (Investigator):** {h}")
        lines.append("")
    if f:
        lines.append(f"**Disprove attempt (Critic):** {f}")
        lines.append("")
    lines.append("_The Critic keeps a finding unless it finds code that disproves it._" if keep_by_default
                 else "_The Critic's default verdict is OVERTURNED. UPHELD findings are those it tried — and failed — to refute._")
    lines.append("</details>")
    return "\n".join(lines)


def _run_agent_pipeline(*, cfg, gh, bedrock, number, title, body, html_url, item,
                        context, codebase_map, comments_data, is_pr_update):
    """Run Investigator, Critic and Reporter on a PR and write the analyze artifact."""
    prompts_or_none = _load_pipeline_prompts(cfg, title, html_url, number)
    if prompts_or_none is None:
        return
    investigator_tmpl, critic_tmpl, reporter_tmpl = prompts_or_none

    diff = gh.get_pr_diff(number)
    pr_files = gh.get_pr_files(number)
    if diff is None or pr_files is None:
        # None is a fetch failure, not an empty PR; proceeding would post a false clean review.
        _write_artifact({
            "action": "ESCALATE", "labels": [cfg.escalate_label], "response": "",
            "reason": "pr_diff_fetch_failed" if diff is None else "pr_files_fetch_failed",
            "title": title, "html_url": html_url, "number": number, "is_pr": True,
            "prompt_id": "n/a", "model_id": cfg.bedrock_model_id,
        })
        return
    review_comments = gh.get_pr_review_comments(number) or []
    existing_feedback = _format_pr_feedback(comments_data, review_comments)
    head_sha = cfg.event_after or _nested_get(item, "head", "sha", default="")

    # Each hidden character grows to `<U+XXXX>`, so the caps measure the text the models will see.
    prompt_diff = _clean_code(diff)
    # Cost ceiling: per-stage costs multiply on huge PRs, so skip Bedrock for outliers.
    if (cfg.max_diff_for_review > 0 and len(prompt_diff) > cfg.max_diff_for_review) \
            or (cfg.max_files_for_review > 0 and len(pr_files) > cfg.max_files_for_review):
        logger.warning("Pre-flight cap hit on #%s: diff=%d chars, files=%d",
                       number, len(prompt_diff), len(pr_files))
        _write_artifact({
            "action": "ESCALATE",
            "labels": [cfg.escalate_label],
            "response": "",
            "reason": "diff_too_large_for_review",
            "title": title, "html_url": html_url, "number": number, "is_pr": True,
            "prompt_id": prompts.prompt_version(investigator_tmpl) if investigator_tmpl else "n/a",
            "model_id": cfg.bedrock_model_id,
        })
        return

    incremental_diff, incremental_files = _maybe_compute_incremental(
        gh, cfg, is_pr_update,
    )

    investigator_caps, critic_caps = _build_caps(cfg, pr_files)
    today = datetime.date.today().isoformat()
    static_context = _build_static_context(
        context, codebase_map, existing_feedback,
        _truncate_diff_for_user_prompt(_clean_code(incremental_diff), cfg.agent_max_diff_chars),
    )
    investigator_system = _render(investigator_tmpl, current_date=today) + static_context + _UNTRUSTED_REMINDER
    critic_system = _render(critic_tmpl, current_date=today) + static_context + _UNTRUSTED_REMINDER
    reporter_system = (
        _render(reporter_tmpl, current_date=today)
        + f"\n<diff>\n{prompt_diff}\n</diff>\n"
        + f"<existing_feedback>\n{existing_feedback}\n</existing_feedback>\n"
        + _UNTRUSTED_REMINDER
    )
    # Diff goes in the trusted slot because guardContent caps near 25K; <constraints> defends it instead.
    investigator_trusted = f"<diff>\n{_truncate_diff_for_user_prompt(prompt_diff, cfg.agent_max_diff_chars)}\n</diff>"
    investigator_untrusted = _format_pr_input(title, body)

    pipeline_deadline = time.monotonic() + cfg.pipeline_wall_clock_seconds
    # Same deadline as agent_loop so one repo-wide tool walk can't overrun the budget.
    tool_runner = ToolRunner(cfg, gh.repo_root, pipeline_deadline=pipeline_deadline)

    inv_result = _run_investigator(
        cfg, diff,  # the raw diff: per-file chunking reads paths from it and caps each cleaned chunk
        bedrock_client=bedrock, agent_name="investigator",
        system_prompt=investigator_system,
        user_prompt=investigator_trusted,
        untrusted_user_prompt=investigator_untrusted,
        tool_specs=TOOL_SPECS, tool_runner=tool_runner,
        caps=investigator_caps,
        pipeline_deadline=pipeline_deadline,
        commit_phase_user_prompt=prompts.get_pr_investigator_commit_prompt() or None,
    )

    metrics = _initial_metrics(inv_result, cfg.bedrock_model_id)
    artifact_kwargs = dict(
        cfg=cfg, title=title, html_url=html_url, number=number,
        inv_tmpl=investigator_tmpl, critic_tmpl=critic_tmpl, reporter_tmpl=reporter_tmpl,
        is_incremental=bool(incremental_diff),
        head_sha=head_sha,
    )

    if not inv_result.text:
        if _bedrock_throttled(bedrock):
            _write_artifact_pipeline(
                **artifact_kwargs, action="SKIP", reason="throttled",
                inline_comments=[], response="",
                metrics=_finalize_metrics(metrics, inv_result, None),
                tool_trace=inv_result.tool_trace,
            )
            return
        empty_reason = "investigator_empty"
        failed = _bedrock_unavailable_reason(bedrock)
        if inv_result.error == "per_file_deadline":
            empty_reason = "per_file_deadline"  # PR too large for the budget, not a model failure
        elif failed != "bedrock_unavailable":
            empty_reason = f"investigator_empty: {failed}"
        _write_artifact_pipeline(
            **artifact_kwargs, action="ESCALATE", reason=empty_reason,
            inline_comments=[], response="",
            metrics=_finalize_metrics(metrics, inv_result, None),
            tool_trace=inv_result.tool_trace,
        )
        return

    crit_result, pipeline_event, rep_inline_comments, reporter_metrics = (
        _run_critic_and_reporter(
            cfg=cfg, bedrock=bedrock, tool_runner=tool_runner,
            critic_system=critic_system, critic_caps=critic_caps,
            reporter_system=reporter_system,
            diff=prompt_diff, title=title, body=body,
            investigator_text=inv_result.text,
            investigator_max_turns_reached=inv_result.max_turns_reached or bool(inv_result.error),
            pipeline_deadline=pipeline_deadline,
        )
    )
    # Not an assert: `python -O` strips asserts, and an unknown event would post a clean RESPOND.
    if pipeline_event is not None and not isinstance(pipeline_event, PipelineEvent):
        logger.error("Invalid pipeline_event %r; coercing to UNKNOWN_PIPELINE_EVENT", pipeline_event)
        pipeline_event = PipelineEvent.UNKNOWN_PIPELINE_EVENT
    if crit_result is not None:
        metrics["critic"] = _agent_metrics(crit_result, model_id=crit_result.model_id or cfg.critic_model_id)
    if pipeline_event in _CRITIC_STAGE_EVENTS:
        metrics["critic"]["skip_reason"] = pipeline_event.value
    metrics["reporter"] = reporter_metrics

    # Escalate, never post "no issues", while confirmed findings may exist; a throttle SKIPs for rerun.
    if pipeline_event in _ESCALATE_EVENTS:
        bedrock_failure_events = {PipelineEvent.CRITIC_FAILED, PipelineEvent.REPORTER_FAILED}
        throttled = _bedrock_throttled(bedrock) or bool(crit_result and crit_result.error == _VERIFIER_THROTTLED)
        if pipeline_event in bedrock_failure_events and throttled:
            _write_artifact_pipeline(
                **artifact_kwargs, action="SKIP", reason="throttled",
                inline_comments=[], response="",
                metrics=_finalize_metrics(metrics, inv_result, crit_result),
                tool_trace=(inv_result.tool_trace + (crit_result.tool_trace if crit_result else [])),
                investigator_summary=inv_result.text,
            )
            return
        escalate_reason = pipeline_event.value
        if pipeline_event in bedrock_failure_events:
            failed = _bedrock_unavailable_reason(bedrock)
            if failed != "bedrock_unavailable":
                escalate_reason = f"{pipeline_event.value}: {failed}"
        _write_artifact_pipeline(
            **artifact_kwargs, action="ESCALATE", reason=escalate_reason,
            inline_comments=[], response="",
            metrics=_finalize_metrics(metrics, inv_result, crit_result),
            tool_trace=(inv_result.tool_trace + (crit_result.tool_trace if crit_result else [])),
            investigator_summary=inv_result.text,
        )
        return

    rep_inline_comments = _filter_and_format_inline_comments(
        rep_inline_comments,
        incremental_files=incremental_files,
        is_pr_update=is_pr_update,
        profile=cfg.review_profile,
    )
    # An investigation that stopped early must not post as a clean review.
    if inv_result.incomplete and not rep_inline_comments:
        _write_artifact_pipeline(
            **artifact_kwargs, action="ESCALATE", reason=f"investigator_incomplete: {inv_result.incomplete}",
            inline_comments=[], response="",
            metrics=_finalize_metrics(metrics, inv_result, crit_result),
            tool_trace=(inv_result.tool_trace + (crit_result.tool_trace if crit_result else [])),
            investigator_summary=inv_result.text,
        )
        return

    skipped = getattr(inv_result, "skipped", 0)
    unverified = crit_result.unverified if crit_result else 0
    # A PR gets only verified findings or a complete clean review; what was not covered goes to the job summary.
    partial = bool(skipped or unverified)
    if partial:
        _append_job_summary(f"Shadow partial review: {skipped} source files not reviewed, "
                            f"{unverified} possible issues left unverified.")
    if partial and not rep_inline_comments:
        action, reason, response = "SKIP", "partial_review", ""
    else:
        action, reason = "RESPOND", None
        response = _build_clean_response(gh, head_sha, rep_inline_comments, cfg.bot_name,
                                         incremental=bool(incremental_files))

    _write_artifact_pipeline(
        **artifact_kwargs, action=action, reason=reason,
        inline_comments=rep_inline_comments, response=response,
        metrics=_finalize_metrics(metrics, inv_result, crit_result),
        tool_trace=(inv_result.tool_trace + (crit_result.tool_trace if crit_result else [])),
        investigator_summary=inv_result.text,
    )


def _load_pipeline_prompts(cfg, title, html_url, number):
    """Return the three PR prompts, or None after writing an ESCALATE artifact if any is missing."""
    investigator = prompts.get_pr_investigator_prompt()
    critic = prompts.get_pr_critic_prompt()
    reporter = prompts.get_pr_reporter_prompt()
    missing = [name for name, val in (
        ("investigator", investigator),
        ("critic", critic),
        ("reporter", reporter),
    ) if not val]
    if not missing:
        return investigator, critic, reporter
    # Count only: CodeQL taint-tracks `missing` as clear-text; the artifact reason carries the names.
    logger.error(
        "Pipeline enabled but %d required prompt(s) missing. Failing closed.",
        len(missing),
    )
    _write_artifact({
        "action": "ESCALATE", "labels": [], "response": "",
        "reason": f"prompt_load_failed: {','.join(missing)}",
        "title": title, "html_url": html_url, "number": number, "is_pr": True,
        "prompt_id": "n/a", "model_id": cfg.bedrock_model_id,
    })
    return None


def _maybe_compute_incremental(gh, cfg, is_pr_update):
    """Return (incremental_diff, incremental_files), or ("", set()) when not a push or the compare fails,
    so a compare outage falls back to a full review instead of escalating."""
    if not (is_pr_update and cfg.event_before and cfg.event_after):
        return "", set()
    diff = gh.get_compare_diff(cfg.event_before, cfg.event_after)
    if not diff:
        return "", set()
    return diff, _extract_diff_files(diff)


def _build_caps(cfg, pr_files):
    """Return (investigator_caps, critic_caps) sized to PR length within the configured ceilings.
    Floors (10 and 3 turns) never exceed a ceiling; diff size is a poor proxy for depth, hence the high floor."""
    diff_lines = sum(int(pf.get("changes", 0) or 0) for pf in pr_files)
    inv_ceiling = max(1, cfg.investigator_max_turns)
    inv_floor = min(10, inv_ceiling)
    investigator = agent_loop.AgentCaps(
        max_turns=_clamp(diff_lines // 30, inv_floor, inv_ceiling),
        max_tool_calls=cfg.investigator_max_tool_calls,
        max_tool_output_chars=cfg.investigator_max_tool_output_chars,
    )
    crit_ceiling = max(1, cfg.critic_max_turns)
    crit_floor = min(3, crit_ceiling)
    critic = agent_loop.AgentCaps(
        max_turns=_clamp(investigator.max_turns // 2, crit_floor, crit_ceiling),
        max_tool_calls=cfg.critic_max_tool_calls,
        max_tool_output_chars=cfg.critic_max_tool_output_chars,
    )
    return investigator, critic


def _build_static_context(kb_context, codebase_map, existing_feedback, incremental_diff):
    """Return the system-prompt suffix shared by Investigator and Critic."""
    incremental_section = ""
    if incremental_diff:
        incremental_section = (
            "\n<incremental_review_instructions>\n"
            "This is a RE-REVIEW after the author pushed new commits. "
            "Limit findings to lines/files in the incremental diff below. "
            "Do not re-raise issues on unchanged code.\n"
            "</incremental_review_instructions>\n"
            f"<incremental_diff>\n{incremental_diff}\n</incremental_diff>\n"
        )
    return (
        f"\n<knowledge_base>\n{kb_context}\n</knowledge_base>\n"
        f"<codebase_map>\n{codebase_map}\n</codebase_map>\n"
        f"<existing_feedback>\n{existing_feedback}\n</existing_feedback>\n"
        f"{incremental_section}"
    )


def _initial_metrics(inv_result, model_id):
    return {
        "investigator": _agent_metrics(inv_result, model_id=model_id),
        "critic": _empty_stage_metrics(),
        "reporter": _empty_stage_metrics(),
        "totals": {},
        "max_turns_reached": inv_result.max_turns_reached,
        "critic_overturn_rate": None,
    }


# Mirrors common test/docs layouts so per-file loops spend only on product code.
_NON_PRODUCT_PATH = re.compile(
    r"(^|/)(tests?|__tests__|testing|spec|docs?)/|(^|/)test_[^/]*$|_test\.[^/]+$|\.(test|spec)\.[^/]+$|\.(md|rst|adoc)$",
    re.IGNORECASE,
)
# Stop starting per-file loops when less than this is left, so the Critic and Reporter still run.
_PER_FILE_RESERVE_SECONDS = 240
# About two Critic turns; a fallback rerun with less time rarely produces verdicts.
_CRITIC_FALLBACK_MIN_SECONDS = 60


def _diff_file_chunks(diff_text, test_dir="", max_files=12):
    """(path, chunk) per product file in a unified diff; the largest max_files when there are more."""
    chunks, current = [], []
    for line in re.findall(r"[^\n]*\n|[^\n]+", diff_text or ""):
        if line.startswith("diff --git ") and current:
            chunks.append("".join(current))
            current = []
        current.append(line)
    if current:
        chunks.append("".join(current))
    test_prefix = test_dir.strip("/") + "/" if test_dir and test_dir.strip("/") else None
    out = []
    for chunk in chunks:
        if "\ndeleted file mode" in chunk[:400] or "\nBinary files " in chunk:
            continue
        path = chunk.split("\n", 1)[0].rsplit(" b/", 1)[-1]
        if _NON_PRODUCT_PATH.search(path) or (test_prefix and path.startswith(test_prefix)):
            continue
        out.append((path, chunk))
    if len(out) > max_files:
        out = sorted(out, key=lambda item: -len(item[1]))[:max_files]
    return out


@dataclass
class _ChunkedResult(agent_loop.AgentResult):
    """Merged per-file result plus how many product files were reviewed and left out."""
    reviewed: int = 0
    skipped: int = 0


def _file_caps(caps, chunk, ceiling):
    """Scale a file's tool budget with its changed lines so a large file is not checked like a small one."""
    changed = sum(1 for line in chunk.splitlines() if line[:1] in ("+", "-") and not line.startswith(("+++", "---")))
    return dataclasses.replace(caps, max_tool_calls=_clamp(changed // 25, caps.max_tool_calls,
                                                           max(ceiling, caps.max_tool_calls)))


def _run_investigator(cfg, diff, **run_kwargs):
    """One Investigator loop, or under the maintainer profile one loop per product file, merged
    into a single result so the Critic sees every file's findings."""
    chunks, dropped = [], 0
    if cfg.review_profile == "maintainer":
        chunks = _diff_file_chunks(diff, cfg.codebase_test_dir, cfg.per_file_max_files)
        dropped = len(_diff_file_chunks(diff, cfg.codebase_test_dir, sys.maxsize)) - len(chunks)
    sized = cfg.review_depth == "adaptive" and run_kwargs.get("caps") is not None
    if len(chunks) <= 1:
        if chunks and sized:
            run_kwargs = dict(run_kwargs, caps=_file_caps(run_kwargs["caps"], chunks[0][1], cfg.investigator_file_max_tool_calls))
        return agent_loop.run(**run_kwargs)
    paths = [path for path, _ in chunks]
    deadline = run_kwargs.get("pipeline_deadline")
    merged, texts, started = _ChunkedResult(), [], 0
    for n, (path, chunk) in enumerate(chunks, 1):
        if deadline is not None and deadline - time.monotonic() < _PER_FILE_RESERVE_SECONDS:
            logger.warning("Per-file investigation stopped after %d/%d files: pipeline deadline", n - 1, len(chunks))
            break
        started = n
        others = ", ".join(p for p in paths if p != path)
        file_kwargs = dict(run_kwargs, user_prompt=(
            f"Investigate only {_clean_code(path)}. The PR also changes: {_clean_code(others)}.\n<diff>\n{_truncate_diff_for_user_prompt(_clean_code(chunk), cfg.agent_max_diff_chars)}\n</diff>"))
        if sized:
            file_kwargs["caps"] = _file_caps(run_kwargs["caps"], chunk, cfg.investigator_file_max_tool_calls)
        result = agent_loop.run(**file_kwargs)
        # A file whose loop returned no notes was not reviewed, whatever ended it.
        if result.text:
            merged.reviewed += 1
            texts.append(f"## Scope: {_clean_code(path)}\n" + re.sub(r"(\bID\**\s*:[\s*`]*)(\w+)", rf"\1F{n}-\2", result.text))
        for attr in ("turns", "tool_calls", "tool_output_chars", "input_tokens", "output_tokens",
                     "cache_read_tokens", "cache_write_tokens"):
            setattr(merged, attr, getattr(merged, attr) + getattr(result, attr))
        merged.max_turns_reached |= result.max_turns_reached
        merged.commit_phase_ran |= result.commit_phase_ran
        merged.error = merged.error or result.error
        merged.incomplete = merged.incomplete or result.incomplete
        merged.tool_trace += result.tool_trace
    merged.text = "\n\n".join(texts)
    deadline_skipped = len(chunks) - started
    merged.skipped = dropped + len(chunks) - merged.reviewed
    if deadline_skipped:
        merged.error = merged.error or "per_file_deadline"
    return merged


_BLOCK_FIELD_RE = re.compile(r"^\**(ID|FILE|LINE|CONFIDENCE)\**\s*:\s*\**\s*`?([^`\s*]+)`?", re.M)


def _apply_severity_floor(comments, investigator_text):
    """Maintainer profile: post BUG and EDGE_CASE, DESIGN only at Investigator CONFIDENCE >= 8,
    never MISSING_TEST or NIT."""
    confidence, current = {}, {}

    def flush():
        line = re.match(r"(\d+)(?:-(\d+))?", current.get("LINE", ""))
        conf = re.match(r"\d+", current.get("CONFIDENCE", ""))
        if current.get("FILE") and line and conf:
            for n in {int(line.group(1)), int(line.group(2) or line.group(1))}:
                confidence[(_canonicalize_path(current["FILE"]), n)] = int(conf.group(0))

    for key, value in _BLOCK_FIELD_RE.findall(investigator_text or ""):
        if key == "ID":
            flush()
            current = {}
        current.setdefault(key, value)
    flush()
    kept = []
    for c in comments:
        severity = str(c.get("severity") or "").upper()
        path = _canonicalize_path(c.get("file", ""))
        conf = confidence.get((path, c.get("line"))) or confidence.get((path, c.get("start_line")))
        if severity in ("NIT", "MISSING_TEST") or (severity == "DESIGN" and (conf or 0) < 8):
            continue
        kept.append(c)
    return kept


def _run_critic(cfg, critic_kwargs, pipeline_deadline):
    """One Critic loop, rerun once on the fallback model when its turn ends content_filtered."""
    crit_result = agent_loop.run(**critic_kwargs)
    model_id = critic_kwargs.get("model_id") or cfg.critic_model_id
    # Rerun from the start: reasoning blocks are bound to the model that wrote them, and replaying them to another can fail.
    if crit_result.incomplete == "content_filtered" and cfg.critic_fallback_model_id != model_id:
        left = None if pipeline_deadline is None else pipeline_deadline - time.monotonic()
        if left is not None and left < _CRITIC_FALLBACK_MIN_SECONDS + cfg.reporter_min_remaining_seconds:
            logger.warning("Critic turn filtered with %ds left; no time for the fallback", left)
            crit_result.error = "content_filtered; no time left for the fallback"
        else:
            logger.warning("Critic turn filtered on %s; rerunning on %s", model_id, cfg.critic_fallback_model_id)
            filtered = crit_result
            crit_result = agent_loop.run(**dict(critic_kwargs, model_id=cfg.critic_fallback_model_id))
            crit_result.model_id = cfg.critic_fallback_model_id
            crit_result.tool_trace = filtered.tool_trace + crit_result.tool_trace
            # shortcut: the filtered attempt is priced at the fallback model's rate; split the stage if it ever matters.
            _add_counters(crit_result, filtered)
    return crit_result


_COUNTER_ATTRS = ("turns", "tool_calls", "tool_output_chars",
                  "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _add_counters(into, other):
    for attr in _COUNTER_ATTRS:
        setattr(into, attr, getattr(into, attr) + getattr(other, attr))


_BLOCK_START_RE = re.compile(r"(?m)^(?=\**ID\**\s*:)|^(?=## Scope: )")
_STATUS_RE = re.compile(r"^[ \t>*`-]*STATUS[*`]*\s*:?[ \t*`]*(CONFIRMED|DISPROVED|UNVERIFIED)\b", re.M | re.I)
# A one-line finding the block parser does not read, e.g. `- ID: C1 | STATUS: CONFIRMED`; upper-case keys, as extra STATUS lines.
_INLINE_CANDIDATE_RE = re.compile(
    r"^[ \t>*`-]*\**ID\**\s*:[\s*`]*([^`\s*|,;]+)[^\n]*?STATUS[*`]*\s*:?[ \t*`]*(?i:CONFIRMED|UNVERIFIED)\b", re.M)
_CANDIDATE_STATUSES = ("CONFIRMED", "UNVERIFIED")
# Set on the merged verifier result so the run SKIPs for a rerun, as a throttled single Critic does.
_VERIFIER_THROTTLED = "verifier throttled"
# Budget-default rationales, as the Critic prompts prescribe or a model paraphrases them; a false match fails closed (unverified, not raised).
_UNCHECKED_RATIONALE_RE = re.compile(
    r"\b(?:within|out of|insufficient|beyond)(?: \w+){0,2} budget\b|\bbudget(?: was| is)? (?:exhaust|ran out|spent|used up)"
    r"|not investigated", re.I)


def _parse_block(part):
    """One finding block as a dict (id, status, file, confidence, text), or None without an ID and a STATUS."""
    fields = dict((k, v) for k, v in reversed(_BLOCK_FIELD_RE.findall(part)))
    status = _STATUS_RE.search(part)
    if "ID" not in fields or not status:
        return None
    conf = re.match(r"\d+", fields.get("CONFIDENCE", ""))
    return {"id": fields["ID"], "status": status.group(1).upper(), "file": fields.get("FILE", ""),
            "confidence": int(conf.group(0)) if conf else 0, "text": part.strip()}


def _verdict_for(finding_id, critic_text):
    """The Critic's last verdict on one finding, so a final verdict overrides a tentative one."""
    found = re.findall(rf"(?m)^[ \t>*`-]*(?:\d+[.)][ \t>*`-]*)?VERDICT[*`]*\s*:[\s*`]*{re.escape(finding_id)}[*`]*\s*[|:\u2014\u2013-]\s*[*`]*\s*(UPHELD|OVERTURNED)\b[*`]*([^\n]*)",
                       critic_text or "", re.I)
    return (found[-1][0].upper(), found[-1][1]) if found else (None, "")


def _candidates(investigator_text):
    """CONFIRMED or UNVERIFIED blocks, the final block per ID, and how many candidate STATUS markers no block holds."""
    blocks, inline, unparsed, parsed = {}, set(), 0, False
    for part in _BLOCK_START_RE.split(investigator_text or ""):
        # A block owns its first STATUS line; a later upper-case one (not quoted code) belongs to a block the parser missed.
        statuses = list(_STATUS_RE.finditer(part))
        block = _parse_block(part)
        if block:
            statuses, parsed = statuses[1:], True
            if block["status"] in _CANDIDATE_STATUSES:
                blocks[block["id"]] = block
            else:
                blocks.pop(block["id"], None)
        inline.update(_INLINE_CANDIDATE_RE.findall(part))
        unparsed += sum("STATUS" in m.group(0) and m.group(1).upper() in _CANDIDATE_STATUSES for m in statuses)
    missed = unparsed + len(inline - blocks.keys())  # a recap line of a parsed block is not a miss
    # The Critic gate saw a candidate in notes the parser could not read at all.
    if not parsed and not missed and _has_candidate_findings(investigator_text or ""):
        missed = 1
    return list(blocks.values()), missed


def _count_unchecked(investigator_text, critic_text):
    """Candidate findings with no verdict or a budget-default verdict (upheld or overturned), plus unparsed ones."""
    blocks, n = _candidates(investigator_text)
    for b in blocks:
        verdict, rationale = _verdict_for(b["id"], critic_text)
        if verdict is None or _UNCHECKED_RATIONALE_RE.search(rationale):
            n += 1
    return n


def _verify_each_finding(cfg, critic_kwargs, investigator_text, diff, pipeline_deadline):
    """Adaptive depth: one small Critic loop per candidate finding, run in parallel, so checking grows with the PR.
    Returns the merged result and the IDs upheld after at least one tool call that did not error."""
    candidates, unparsed = _candidates(investigator_text)
    candidates.sort(key=lambda b: (b["status"] != "CONFIRMED", -b["confidence"]))
    selected = candidates[:cfg.critic_max_findings]
    chunks = dict(_diff_file_chunks(diff, cfg.codebase_test_dir, sys.maxsize))
    caps = critic_kwargs["caps"]
    if caps is not None:
        caps = dataclasses.replace(caps, max_turns=cfg.critic_finding_max_turns,
                                   max_tool_calls=cfg.critic_finding_max_tool_calls)

    # Verifiers stop a call's margin before the Reporter's reserve: an in-flight call can return just past its deadline.
    verifier_deadline = None if pipeline_deadline is None else (
        pipeline_deadline - cfg.reporter_min_remaining_seconds - agent_loop._MIN_CALL_SECONDS)
    runner = critic_kwargs.get("tool_runner")
    if runner is not None and verifier_deadline is not None:
        runner = runner.with_deadline(verifier_deadline)

    def verify(block):
        if verifier_deadline is not None and verifier_deadline - time.monotonic() < _CRITIC_FALLBACK_MIN_SECONDS:
            return None, False
        file_diff = chunks.get(_canonicalize_path(block["file"])) or diff
        notes = _neutralize_struct_tags(block["text"], openers=False)
        prompt = (f"<investigator_notes>\n{notes}\n</investigator_notes>\n"
                  f"<diff>\n{_truncate_diff_for_user_prompt(file_diff, cfg.agent_max_diff_chars)}\n</diff>")
        result = _run_critic(cfg, dict(critic_kwargs, user_prompt=prompt, caps=caps, pipeline_deadline=verifier_deadline,
                                       tool_runner=runner), pipeline_deadline)
        # Read on this thread: the shared last-failure record belongs to whichever thread wrote last.
        return result, critic_kwargs["bedrock_client"].this_thread_was_throttled()

    with ThreadPoolExecutor(max_workers=cfg.critic_parallelism) as pool:
        results = list(pool.map(verify, selected))
    merged = agent_loop.AgentResult(unverified=len(candidates) - len(selected) + unparsed)
    texts, verified, answered = [], set(), set()
    for block, (r, throttled) in zip(selected, results):
        verdict, rationale = _verdict_for(block["id"], r.text if r else "")
        if r is not None:
            _add_counters(merged, r)
            merged.tool_trace += r.tool_trace
            # shortcut: one fallback run prices the whole stage at the fallback rate; split per model if cost reports need it.
            merged.model_id = merged.model_id or r.model_id
        if r is not None and r.incomplete and throttled:
            merged.error = _VERIFIER_THROTTLED
        # A run that ended early without its commit phase may hold only a tentative verdict.
        if verdict is None or r.incomplete:
            merged.unverified += 1
            continue
        unchecked = bool(_UNCHECKED_RATIONALE_RE.search(rationale))
        merged.unverified += unchecked
        # One line per finding with its exact ID, so the Reporter reads the verdict the code counted.
        texts.append(f"VERDICT: {block['id']} | {verdict}{rationale}")
        answered.add(block["id"])
        if verdict == "UPHELD" and not unchecked and any(not t["result_summary"].startswith("ERROR") for t in r.tool_trace):
            verified.add(block["id"])
    if texts:  # as the maintainer Critic prompt says, a CONFIRMED finding left unchecked defaults to UPHELD
        texts += [f"VERDICT: {b['id']} | UPHELD | not checked within budget"
                  for b in candidates if b["status"] == "CONFIRMED" and b["id"] not in answered]
    merged.text = "" if merged.error else "\n".join(texts)
    return merged, verified


def _raise_verified_confidence(investigator_text, verified_ids):
    """A finding its own Critic upheld after checking clears the maintainer Reporter's pre-verification confidence cut."""
    if not verified_ids:
        return investigator_text
    out = []
    for part in _BLOCK_START_RE.split(investigator_text or ""):
        fields = dict((k, v) for k, v in reversed(_BLOCK_FIELD_RE.findall(part)))
        if fields.get("ID") in verified_ids:
            # shortcut: hard-codes the bundled maintainer Reporter's cut of 6; read it from config once custom Reporter prompts use another cut.
            part = re.sub(r"^(\**CONFIDENCE\**\s*:[\s*`]*)(\d+)",
                          lambda m: m.group(1) + str(max(int(m.group(2)), 6)), part, count=1, flags=re.M)
        out.append(part)
    return "".join(out)


def _run_critic_and_reporter(*, cfg, bedrock, tool_runner, critic_system, critic_caps,
                              reporter_system, diff, title, body, investigator_text,
                              investigator_max_turns_reached=False,
                              pipeline_deadline=None):
    """Return (crit_result, pipeline_event, inline_comments, reporter_metrics); pipeline_event is None on success.
    Skips to NO_CONFIRMED_FINDINGS only with no candidate finding and an Investigator that finished within budget."""
    skipped_metrics = _empty_stage_metrics()

    if (not _has_candidate_findings(investigator_text)
            and not investigator_max_turns_reached):
        return None, PipelineEvent.NO_CONFIRMED_FINDINGS, [], skipped_metrics

    safe_notes = _neutralize_struct_tags(investigator_text, openers=False)
    critic_diff = _truncate_diff_for_user_prompt(diff, cfg.agent_max_diff_chars)
    # Diff goes in the trusted slot because guardContent caps near 25K.
    critic_trusted = (
        f"<investigator_notes>\n{safe_notes}\n</investigator_notes>\n"
        f"<diff>\n{critic_diff}\n</diff>"
    )
    critic_untrusted = _format_pr_input(title, body)
    critic_kwargs = dict(
        bedrock_client=bedrock, agent_name="critic",
        system_prompt=critic_system,
        user_prompt=critic_trusted,
        untrusted_user_prompt=critic_untrusted,
        tool_specs=TOOL_SPECS, tool_runner=tool_runner,
        caps=critic_caps,
        pipeline_deadline=pipeline_deadline,
        commit_phase_user_prompt=prompts.get_pr_critic_commit_prompt() or None,
        model_id=cfg.critic_model_id,
    )
    if cfg.review_depth == "adaptive" and _candidates(investigator_text)[0]:
        crit_result, verified = _verify_each_finding(cfg, critic_kwargs, investigator_text, diff, pipeline_deadline)
        safe_notes = _neutralize_struct_tags(_raise_verified_confidence(investigator_text, verified), openers=False)
    else:
        crit_result = _run_critic(cfg, critic_kwargs, pipeline_deadline)
        crit_result.unverified = _count_unchecked(investigator_text, crit_result.text)

    if not crit_result.text or (crit_result.error and not crit_result.commit_phase_ran):
        skipped_metrics["skip_reason"] = PipelineEvent.CRITIC_FAILED.value
        return crit_result, PipelineEvent.CRITIC_FAILED, [], skipped_metrics

    safe_verdicts = _neutralize_struct_tags(crit_result.text, openers=False)
    reporter_user = _build_reporter_user_prompt(
        investigator_notes=safe_notes,
        critic_verdicts=safe_verdicts,
        title=title,
        body=body,
    )

    reporter_timeout = None
    if pipeline_deadline is not None:
        remaining = pipeline_deadline - time.monotonic()
        if remaining < cfg.reporter_min_remaining_seconds:
            deadline_metrics = _empty_stage_metrics()
            deadline_metrics["skip_reason"] = PipelineEvent.REPORTER_DEADLINE_EXCEEDED.value
            return crit_result, PipelineEvent.REPORTER_DEADLINE_EXCEEDED, [], deadline_metrics
        reporter_timeout = max(1, int(remaining))

    raw, usage = bedrock.invoke_with_usage(
        reporter_system, reporter_user, max_tokens=_REPORTER_MAX_TOKENS, json_schema=PR_REVIEW_SCHEMA,
        timeout_seconds=reporter_timeout, model_id=cfg.reporter_model_id,
        untrusted_text=_format_pr_input(title, body),
    )
    reporter_metrics = _empty_stage_metrics()
    skip_reason = (
        None if raw is not None else _bedrock_unavailable_reason(bedrock)
    )
    reporter_metrics.update({
        "skipped": False,
        "skip_reason": skip_reason,
        "input_tokens": (usage.get("inputTokens") if usage else 0) or 0,
        "output_tokens": (usage.get("outputTokens") if usage else 0) or 0,
        "cache_read_tokens": (usage.get("cacheReadInputTokens") if usage else 0) or 0,
        "cache_write_tokens": (usage.get("cacheWriteInputTokens") if usage else 0) or 0,
        "model_id": cfg.reporter_model_id,
    })
    if raw is None:
        return crit_result, PipelineEvent.REPORTER_FAILED, [], reporter_metrics
    inline_comments, parse_ok = _parse_reporter_output(raw)
    if not parse_ok:
        reporter_metrics["parse_failed"] = True
        reporter_metrics["skip_reason"] = "reporter_output_malformed"
        return crit_result, PipelineEvent.REPORTER_FAILED, [], reporter_metrics
    # Dedupe must only see postable findings, or a line-0 one hides a real neighbour.
    postable = [c for c in inline_comments if _is_postable(c)]
    lost = [c for c in inline_comments if not _is_postable(c)]
    if cfg.review_profile == "maintainer":
        lost = _apply_severity_floor(lost, investigator_text)
    inline_comments = _postprocess_findings(cfg, postable, investigator_text)
    if lost and not inline_comments:
        return crit_result, PipelineEvent.REPORTER_FINDINGS_UNPOSTABLE, [], reporter_metrics
    return crit_result, None, inline_comments, reporter_metrics


def _format_pr_input(title, body):
    """Return the attacker-controlled `<pr>` block, title and body cleaned."""
    safe_title = _clean_prose(title)
    safe_body = _clean_prose(body)
    return f"<pr>\nTitle: {safe_title}\nBody: {safe_body}\n</pr>"


def _format_issue_input(title, body, comments_text):
    """Return the `<issue>` + `<conversation>` blocks; comments_text must already come from _format_comments."""
    safe_title = _clean_prose(title)
    safe_body = _clean_prose(body)
    return (
        f"<issue>\nTitle: {safe_title}\nBody: {safe_body}\n</issue>\n"
        f"<conversation>\n{comments_text}\n</conversation>"
    )


def _build_reporter_user_prompt(*, investigator_notes, critic_verdicts, title, body):
    """Return the Reporter user prompt; investigator_notes and critic_verdicts must already be neutralized."""
    return (
        f"<investigator_notes>\n{investigator_notes}\n</investigator_notes>\n\n"
        f"<critic_verdicts>\n{critic_verdicts}\n</critic_verdicts>\n\n"
        + _format_pr_input(title, body)
    )


def _truncate_diff_for_user_prompt(diff, max_chars):
    """Cap diff size; agents fall back to read_file for full context."""
    if len(diff) <= max_chars:
        return diff
    return (
        diff[:max_chars]
        + f"\n... [diff truncated at {max_chars} chars; "
        "use read_file to fetch specific files referenced in this diff]"
    )


def _build_clean_response(gh, head_sha, inline_comments, bot_name="shadow", incremental=False):
    """Return the review body when there are no inline comments ("" otherwise). Full-review bodies end with
    the `<!-- {bot_name}:clean -->` marker adopters grep for; incremental reviews omit it. Callers never pass
    a partial review here: it posts only its findings, or nothing."""
    if inline_comments:
        return ""
    if incremental:
        # Earlier findings may still be open, so no clean marker.
        return "No new issues in this push."
    ci_passed, ci_summary = gh.get_ci_status(head_sha) if head_sha else (None, "")
    if ci_passed is True:
        return f"No issues found. CI is passing.\n<!-- {bot_name}:clean -->"
    if ci_passed is False:
        scrubbed = _scrub_ci_summary(ci_summary or "")
        return f"No code issues found, but {scrubbed}.\n<!-- {bot_name}:clean -->"
    return f"No issues found.\n<!-- {bot_name}:clean -->"


def _append_job_summary(line):
    """Append one line to the Actions job summary, which maintainers see on the run page and the PR never shows."""
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        logger.warning("Job summary not written (%s)", type(e).__name__)


def _scrub_ci_summary(text):
    """Check-run names normalized as sanitize() does, with markers broken so `Build (system: x86_64)` cannot turn a clean review into ESCALATE."""
    from .sanitizer import _INJECTION_MARKERS, _SECRET_PATTERNS
    text = " ".join(_clean_prose(text).split())
    if any(p.search(text) for p, _ in _SECRET_PATTERNS):
        return "check names withheld"
    text = text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    lower = text.lower()
    for marker in _INJECTION_MARKERS:
        if marker not in lower:
            continue
        pattern = re.compile(re.escape(marker), re.IGNORECASE)
        def _break(m):
            s = m.group(0)
            return "&#%d;" % ord(s[0]) + s[1:]  # sanitize() strips format characters, so a zero-width joiner would not hide it
        text = pattern.sub(_break, text)
        lower = text.lower()
    return text


def _empty_stage_metrics():
    """Return a skipped-stage metrics block; every stage uses these keys, and callers set model_id when it runs."""
    return {
        "skipped": True,
        "skip_reason": None,
        "turns": 0,
        "tool_calls": 0,
        "tool_output_chars": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "max_turns_reached": False,
        "commit_phase_ran": False,
        "error": None,
        "parse_failed": False,
        "unverified": 0,
        "model_id": None,
    }


def _agent_metrics(r, model_id=None):
    metrics = _empty_stage_metrics()
    metrics.update({
        "skipped": False,
        "turns": r.turns,
        "tool_calls": r.tool_calls,
        "tool_output_chars": r.tool_output_chars,
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "cache_read_tokens": r.cache_read_tokens,
        "cache_write_tokens": r.cache_write_tokens,
        "max_turns_reached": r.max_turns_reached,
        "commit_phase_ran": r.commit_phase_ran,
        "error": r.error,
        "unverified": r.unverified,
        "model_id": model_id,
    })
    return metrics


def _finalize_metrics(metrics, inv, crit):
    metrics["critic_overturn_rate"] = _critic_overturn_rate(
        crit.text if (crit and crit.text) else ""
    )
    rep_in = metrics.get("reporter", {}).get("input_tokens", 0) or 0
    rep_out = metrics.get("reporter", {}).get("output_tokens", 0) or 0
    metrics["totals"] = {
        "input_tokens": (inv.input_tokens if inv else 0) + (crit.input_tokens if crit else 0) + rep_in,
        "output_tokens": (inv.output_tokens if inv else 0) + (crit.output_tokens if crit else 0) + rep_out,
    }
    metrics["cost_usd"] = _compute_cost_usd(metrics)
    return metrics


# USD per 1M tokens on the `us.` cross-region profiles; an unlisted model is priced as _DEFAULT_MODEL, so a pricier override under-counts.
_MODEL_PRICING_PER_M_TOKENS = {
    "us.anthropic.claude-opus-5-5": {"input": 4.40, "output": 22.00, "cache_read": 0.22},
    "us.anthropic.claude-sonnet-5-5": {"input": 2.20, "output": 11.00, "cache_read": 0.11},
    "us.anthropic.claude-haiku-5-5": {"input": 0.11, "output": 0.55, "cache_read": 0.011},
    "us.anthropic.claude-opus-4-8": {"input": 5.50, "output": 27.50, "cache_read": 0.55},
}


def _stage_cost(stage_metrics):
    if not isinstance(stage_metrics, dict) or stage_metrics.get("skipped"):
        return 0.0
    model_id = stage_metrics.get("model_id") or _DEFAULT_MODEL
    pricing = _MODEL_PRICING_PER_M_TOKENS.get(model_id) or _MODEL_PRICING_PER_M_TOKENS[_DEFAULT_MODEL]
    in_tok = stage_metrics.get("input_tokens", 0) or 0
    out_tok = stage_metrics.get("output_tokens", 0) or 0
    cache_read = stage_metrics.get("cache_read_tokens", 0) or 0
    cache_write = stage_metrics.get("cache_write_tokens", 0) or 0
    # Bedrock bills cache writes at 1.25x the input price.
    return round(
        (in_tok / 1_000_000.0) * pricing["input"]
        + (out_tok / 1_000_000.0) * pricing["output"]
        + (cache_read / 1_000_000.0) * pricing["cache_read"]
        + (cache_write / 1_000_000.0) * pricing["input"] * 1.25,
        4,
    )


def _compute_cost_usd(metrics):
    """Return {"by_stage", "total"} USD cost for the CostPerPR metric."""
    by_stage = {
        stage: _stage_cost(metrics.get(stage, {}))
        for stage in ("investigator", "critic", "reporter")
    }
    return {
        "by_stage": by_stage,
        "total": round(sum(by_stage.values()), 4),
    }


# Tolerates markdown bold and `:` or `|` separators so a formatted verdict still parses.
_VERDICT_RE = re.compile(
    r"VERDICT\s*:\s*\**\s*\S+\s*[\|:]\s*\**\s*(UPHELD|OVERTURNED)\b",
    re.IGNORECASE | re.MULTILINE,
)


def _critic_overturn_rate(critic_text):
    """Return the fraction of OVERTURNED verdicts, or None when no verdict parses."""
    if not critic_text:
        return None
    upheld = 0
    overturned = 0
    for m in _VERDICT_RE.finditer(critic_text):
        verdict = m.group(1).upper()
        if verdict == "UPHELD":
            upheld += 1
        elif verdict == "OVERTURNED":
            overturned += 1
    total = upheld + overturned
    if total == 0:
        return None
    return round(overturned / total, 3)


_LINE_RANGE_RE = re.compile(r"^\**(FILE|LINE)\**\s*:\s*\**\s*`?([^`\s*]+)`?", re.M)
_SEVERITY_RANK = {"BUG": 0, "EDGE_CASE": 1, "DESIGN": 2, "MISSING_TEST": 3, "NIT": 4}


def _attach_line_ranges(comments, investigator_text):
    """Restore the Investigator's LINE ranges, which the Reporter flattens to one line."""
    ranges, current_file = {}, None
    for key, value in _LINE_RANGE_RE.findall(investigator_text or ""):
        if key == "FILE":
            current_file = _canonicalize_path(value)
            continue
        match = re.fullmatch(r"(\d+)-(\d+)", value)
        if current_file and match and int(match.group(1)) < int(match.group(2)):
            start, end = int(match.group(1)), int(match.group(2))
            ranges.setdefault((current_file, start), (start, end))
            ranges.setdefault((current_file, end), (start, end))
    out = []
    for c in comments:
        span = ranges.get((_canonicalize_path(c.get("file", "")), c.get("line")))
        if span and "start_line" not in c:
            c = dict(c, start_line=span[0], line=span[1])
        out.append(c)
    return out


def _postprocess_findings(cfg, comments, investigator_text):
    comments = _dedupe_findings(_attach_line_ranges(comments, investigator_text))
    if cfg.review_profile == "maintainer":
        comments = _apply_severity_floor(comments, investigator_text)
    return comments


def _dedupe_findings(comments, slack=2):
    """Keep one finding per overlapping line span in a file, preferring the more severe one."""
    def span(c):
        end = c.get("line") or 0
        return (c.get("start_line") or end), end

    kept = []
    ordered = sorted(enumerate(comments), key=lambda p: (_SEVERITY_RANK.get(str(p[1].get("severity", "")).upper(), 9), p[0]))
    for index, c in ordered:
        lo, hi = span(c)
        path = _canonicalize_path(c.get("file", ""))
        if any(_canonicalize_path(k.get("file", "")) == path and lo - slack <= span(k)[1] and span(k)[0] <= hi + slack
               for _, k in kept):
            continue
        kept.append((index, c))
    return [c for _, c in sorted(kept, key=lambda p: p[0])]


def _parse_reporter_output(raw):
    """Return (inline_comments, parse_ok); never raises. parse_ok=False means malformed, not clean."""
    try:
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise TypeError("reporter root is not an object")
        analysis = result.get("analysis", [])
        if not isinstance(analysis, list):
            raise TypeError("reporter analysis is not a list")
        out = []
        unfinished = 0
        for a in analysis:
            if not isinstance(a, dict):
                continue
            if a.get("disproved") is True:
                continue
            finding = a.get("finding")
            if not isinstance(finding, dict):
                unfinished += 1
                continue
            # Coerce types here so the formatter never sees a non-str or bool.
            line_val = a.get("line")
            line = (
                line_val
                if isinstance(line_val, int) and not isinstance(line_val, bool)
                else 0
            )
            start_val = a.get("start_line")
            item = {
                "file": _str_field(a.get("file")),
                "line": line,
                "severity": _str_field(finding.get("severity")),
                "comment": _str_field(finding.get("comment")),
                "evidence": _str_field(finding.get("evidence")),
                "hypothesis": _str_field(a.get("hypothesis")),
                "falsification_attempt": _str_field(a.get("falsification_attempt")),
            }
            if isinstance(start_val, int) and not isinstance(start_val, bool) and 0 < start_val < line:
                item["start_line"] = start_val
            out.append(item)
        if unfinished and not out:
            # Dropping the only item would let a real finding read as a clean review.
            raise TypeError("every undisproved item lacks a finding")
        return out, True
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
        logger.error("Reporter output parse failed (%s): %r",
                     type(e).__name__, (raw or "")[:500])
        return [], False


def _write_artifact_pipeline(*, cfg, action, reason, title, html_url, number,
                              inv_tmpl, critic_tmpl, reporter_tmpl,
                              inline_comments, response, is_incremental,
                              metrics, tool_trace, investigator_summary=None,
                              head_sha=""):
    """Write the PR-pipeline analyze artifact with metrics, sanitized tool trace and Investigator summary."""
    artifact = {
        "action": action,
        "labels": [],
        "response": response,
        "inline_comments": inline_comments,
        "title": title, "html_url": html_url, "number": number,
        "is_pr": True, "is_incremental": is_incremental,
        "head_sha": head_sha,
        "prompt_id": prompts.prompt_version(inv_tmpl) if inv_tmpl else "n/a",
        "prompt_ids": {
            "investigator": prompts.prompt_version(inv_tmpl) if inv_tmpl else "n/a",
            "critic": prompts.prompt_version(critic_tmpl) if critic_tmpl else "n/a",
            "reporter": prompts.prompt_version(reporter_tmpl) if reporter_tmpl else "n/a",
        },
        "model_id": cfg.bedrock_model_id,
        "metrics": metrics,
        # The artifact is readable by anyone with `actions:read` for 7 days; traces can carry secrets.
        "tool_trace": _truncate_trace(_sanitize_trace(tool_trace)),
        "pipeline": "agentic",
        "provenance": _build_provenance(cfg),
    }
    if reason:
        artifact["reason"] = reason
    if investigator_summary:
        scrubbed_summary = sanitize(investigator_summary)
        artifact["investigator_summary"] = (
            scrubbed_summary if scrubbed_summary is not None
            else "[redacted by Shadow — secret pattern matched]"
        )
    # Must run after every sanitize() above, or those blocks are missing from the count.
    artifact["security_events"] = _build_security_events()
    _write_artifact(artifact)


def _build_provenance(cfg):
    """Return model ids and prompt fingerprints so a silent prompt swap shows in the artifact."""
    return {
        "schema_version": 1,
        # Not GITHUB_SHA: that is the adopter's commit, not Shadow's.
        "shadow_ref": os.getenv("SHADOW_BOT_REF", "").strip() or "unknown",
        "models": {
            "investigator": cfg.bedrock_model_id,
            "critic": cfg.critic_model_id,
            "reporter": cfg.reporter_model_id,
            "issue": cfg.issue_model_id,
        },
        "prompts": prompts.compute_prompt_provenance(),
    }


def _build_provenance_from_env():
    """Return provenance without a Config; must resolve models exactly as Config does
    (env > .shadow.yml > default) so it names the model that ran."""
    yml = shadow_config.load(os.getenv("SHADOW_REPO_ROOT", "."))

    def resolve(var, stage, default):
        return _scrub_model_id(shadow_config.env_or(var, shadow_config.get(yml, "models", stage), default), default)
    investigator = resolve("BEDROCK_MODEL_ID", "investigator", _DEFAULT_MODEL)
    reporter = resolve("BEDROCK_REPORTER_MODEL_ID", "reporter", _DEFAULT_REPORTER_MODEL)
    return {
        "schema_version": 1,
        "shadow_ref": os.getenv("SHADOW_BOT_REF", "").strip() or "unknown",
        "models": {
            "investigator": investigator,
            "critic": resolve("BEDROCK_CRITIC_MODEL_ID", "critic", investigator),
            "reporter": reporter,
            "issue": resolve("BEDROCK_ISSUE_MODEL_ID", "issue", reporter),
        },
        "prompts": prompts.compute_prompt_provenance(),
    }


def _build_security_events():
    """Return a per-category count of sanitize() blocks; never include matched values (they are the secrets)."""
    events = sanitizer_mod.get_security_events()
    by_category = {}
    for e in events:
        key = (e["kind"], e["detail"])
        by_category[key] = by_category.get(key, 0) + 1
    return {
        "schema_version": 1,
        "total_blocks": len(events),
        "by_category": [
            {"kind": kind, "detail": detail, "count": n}
            for (kind, detail), n in sorted(by_category.items())
        ],
    }


def _sanitize_trace(trace):
    """Return trace entries with secrets scrubbed from result_summary and nested args.
    Depth-capped at 50 and cycle-safe so hostile args can't RecursionError before the artifact is written."""
    if not trace:
        return trace

    def _scrub_str(s):
        scrubbed = sanitize(s)
        return scrubbed if scrubbed is not None else "[redacted]"

    def _walk(v, depth=0, seen=None):
        if depth > 50:
            return "[depth-cap exceeded]"
        if seen is None:
            seen = set()
        if isinstance(v, str):
            return _scrub_str(v) if v else v
        if isinstance(v, dict):
            if id(v) in seen:
                return "[cycle]"
            new_seen = seen | {id(v)}
            return {k: _walk(x, depth + 1, new_seen) for k, x in v.items()}
        if isinstance(v, list):
            if id(v) in seen:
                return "[cycle]"
            new_seen = seen | {id(v)}
            return [_walk(x, depth + 1, new_seen) for x in v]
        return v

    out = []
    for entry in trace:
        if not isinstance(entry, dict):
            continue
        cleaned = dict(entry)
        rs = cleaned.get("result_summary")
        if isinstance(rs, str) and rs:
            cleaned["result_summary"] = _scrub_str(rs)
        if "args" in cleaned:
            cleaned["args"] = _walk(cleaned["args"])
        out.append(cleaned)
    return out


def _truncate_trace(trace, max_chars=100_000):
    """Return the trace capped near max_chars, ending in a sentinel that counts dropped entries."""
    if not trace:
        return []
    serialized = json.dumps(trace)
    if len(serialized) <= max_chars:
        return trace
    out = []
    # JSON list framing: 2 bytes for the surrounding `[`/`]`.
    running = 2
    for entry in trace:
        s = json.dumps(entry)
        if running + len(s) + 2 > max_chars:
            out.append({"truncated": True, "remaining_entries": len(trace) - len(out)})
            break
        out.append(entry)
        running += len(s) + 1
    return out


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("analyze", "act"):
        print("Usage: python -m shadow.main <analyze|act>")
        sys.exit(1)
    {"analyze": analyze, "act": act}[sys.argv[1]]()


if __name__ == "__main__":
    main()
