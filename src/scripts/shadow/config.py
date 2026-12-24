import os
import re
import sys
import logging

from . import shadow_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("shadow")


# Module-level so the cost test can assert the pricing table covers it.
_DEFAULT_MODEL = "us.anthropic.claude-opus-5-5"
# Haiku: the Reporter only formats JSON, and the README documents this default.
_DEFAULT_REPORTER_MODEL = "us.anthropic.claude-haiku-5-5"
# Opus 5.5 can end a Critic turn with content_filtered on ordinary code; Anthropic lists Opus 4.8 as its fallback target.
_DEFAULT_CRITIC_FALLBACK_MODEL = "us.anthropic.claude-opus-4-8"


class Config:
    def __init__(self):
        # env > .shadow.yml > built-in default
        yml = shadow_config.load(os.getenv("SHADOW_REPO_ROOT", "."))

        self.github_token = _require("GITHUB_TOKEN")
        self.event_type = _require("EVENT_TYPE")
        self.event_action = os.getenv("EVENT_ACTION", "")
        self.issue_number = _require("ISSUE_NUMBER")
        if not re.fullmatch(r"[0-9]+", self.issue_number):
            logger.error(f"ISSUE_NUMBER must be numeric: {self.issue_number}")
            sys.exit(1)
        self.repo = _require("GITHUB_REPOSITORY")
        self.event_before = os.getenv("EVENT_BEFORE", "")
        self.event_after = os.getenv("EVENT_AFTER", "")

        self.bedrock_model_id = _scrub_model_id(shadow_config.env_or(
            "BEDROCK_MODEL_ID",
            shadow_config.get(yml, "models", "investigator"),
            _DEFAULT_MODEL,
        ), _DEFAULT_MODEL)
        # Overriding only BEDROCK_MODEL_ID leaves the Reporter on Haiku; the log below surfaces that.
        self.reporter_model_id = _scrub_model_id(shadow_config.env_or(
            "BEDROCK_REPORTER_MODEL_ID",
            shadow_config.get(yml, "models", "reporter"),
            _DEFAULT_REPORTER_MODEL,
        ), _DEFAULT_REPORTER_MODEL)
        if self.reporter_model_id != self.bedrock_model_id:
            logger.info(
                "Reporter model: %s (Investigator: %s). Reporter default is "
                "Haiku for structured-output compatibility; set "
                "BEDROCK_REPORTER_MODEL_ID to override.",
                self.reporter_model_id, self.bedrock_model_id,
            )
        # Override must support Bedrock structured output; `doctor` probes it.
        self.issue_model_id = _scrub_model_id(shadow_config.env_or(
            "BEDROCK_ISSUE_MODEL_ID",
            shadow_config.get(yml, "models", "issue"),
            self.reporter_model_id,
        ), self.reporter_model_id)
        if self.issue_model_id != self.reporter_model_id:
            logger.info("Issue-answer model: %s (reporter: %s)",
                        self.issue_model_id, self.reporter_model_id)
        # Critic runs tools and grouping — override must support tool use and structured output.
        self.critic_model_id = _scrub_model_id(shadow_config.env_or(
            "BEDROCK_CRITIC_MODEL_ID",
            shadow_config.get(yml, "models", "critic"),
            self.bedrock_model_id,
        ), self.bedrock_model_id)
        if self.critic_model_id != self.bedrock_model_id:
            logger.info("Critic model override: %s (default: %s)", self.critic_model_id, self.bedrock_model_id)
        # Set equal to the Critic model to turn the retry off.
        self.critic_fallback_model_id = _scrub_model_id(shadow_config.env_or(
            "BEDROCK_CRITIC_FALLBACK_MODEL_ID",
            shadow_config.get(yml, "models", "critic_fallback"),
            _DEFAULT_CRITIC_FALLBACK_MODEL,
        ), _DEFAULT_CRITIC_FALLBACK_MODEL)

        self.kb_s3_bucket = os.getenv("KB_S3_BUCKET", "")
        self.kb_s3_key = os.getenv("KB_S3_KEY", "")

        self.slack_webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
        self.guardrail_id = os.getenv("GUARDRAIL_ID", "").strip()
        self.guardrail_version = os.getenv("GUARDRAIL_VERSION", "").strip() or "DRAFT"

        self.dry_run = _dry_run()
        self.require_guardrail = _require_guardrail()
        if guardrail_gate_fails():
            logger.error(
                "BOT_REQUIRE_GUARDRAIL=true and DRY_RUN=false but GUARDRAIL_ID "
                "is unset. Production runs require a Bedrock guardrail. The "
                "CFN Launch Stack provisions one by default and emits "
                "GuardrailId + GuardrailVersion outputs — paste both into your "
                "repo secrets (Settings → Secrets and variables → Actions). "
                "To override (custom guardrail, dry-only fork, etc.), set "
                "BOT_REQUIRE_GUARDRAIL=false. See "
                "https://github.com/sudsali/shadow#security-model"
            )
            sys.exit(1)
        # Same prefix the doctor checks; anything else would send titles in clear text or to another host.
        self.enable_slack = self.slack_webhook_url.startswith("https://hooks.slack.com/services/")
        if self.slack_webhook_url and not self.enable_slack:
            logger.warning("SLACK_WEBHOOK_URL is not an https://hooks.slack.com/services/ URL; Slack escalation is off")
        self.enable_repo_search = os.getenv("ENABLE_REPO_SEARCH", "true").lower() == "true"

        self.upstream_repo = os.getenv("UPSTREAM_REPO", self.repo)
        # Non-string yaml values (e.g. `file_ext: 1`) would crash downstream tools.
        self.codebase_src_dir = _repo_path_or_default(shadow_config.env_or(
            "CODEBASE_SRC_DIR",
            shadow_config.get(yml, "codebase", "src_dir"),
            ".",
        ), ".", "CODEBASE_SRC_DIR")
        self.codebase_file_ext = _str_or_default(shadow_config.env_or(
            "CODEBASE_FILE_EXT",
            shadow_config.get(yml, "codebase", "file_ext"),
            "",
        ), "")
        self.codebase_test_dir = _repo_path_or_default(shadow_config.env_or(
            "CODEBASE_TEST_DIR",
            shadow_config.get(yml, "codebase", "test_dir"),
            "",
        ), "", "CODEBASE_TEST_DIR")
        # Interpolated into a ```{lang}``` fence; a backtick or newline would close it.
        self.codebase_language = _scrub_codeblock_token(shadow_config.env_or(
            "CODEBASE_LANGUAGE",
            shadow_config.get(yml, "codebase", "language"),
            "",
        ))

        # Embedded in <!-- {bot}:clean --> markers; comment-breaking chars would let a typo eat PR text.
        self.bot_name = _scrub_marker_token(shadow_config.env_or(
            "BOT_NAME",
            shadow_config.get(yml, "bot", "name"),
            "shadow",
        ), "shadow")
        self.bot_attribution = _scrub_attribution(shadow_config.env_or(
            "BOT_ATTRIBUTION",
            shadow_config.get(yml, "bot", "attribution"),
            "",
        ))
        # A malformed label makes the GitHub Labels API return 422.
        self.escalate_label = _scrub_label(shadow_config.env_or(
            "BOT_ESCALATE_LABEL",
            shadow_config.get(yml, "bot", "escalate_label"),
            "needs-human",
        ), "needs-human")
        # Must match the login the bot posts as; override when running under a custom GitHub App.
        self.bot_actor = _scrub_label(shadow_config.env_or(
            "BOT_GITHUB_ACTOR",
            shadow_config.get(yml, "bot", "github_actor"),
            "github-actions[bot]",
        ), "github-actions[bot]")
        # Past this many replies on one item, the next user comment escalates (abuse and cost cap).
        self.max_bot_replies = _int_in_range_or_default(shadow_config.env_or(
            "BOT_MAX_REPLIES",
            shadow_config.get(yml, "bot", "max_replies"),
            2,
        ), 2, name="BOT_MAX_REPLIES (or yaml bot.max_replies)")
        # Per-item hourly run cap against spam-driven Bedrock spend; 0 disables it.
        self.max_runs_per_hour = _int_in_range_or_default(shadow_config.env_or(
            "BOT_MAX_RUNS_PER_HOUR",
            shadow_config.get(yml, "bot", "max_runs_per_hour"),
            20,
        ), 20, name="BOT_MAX_RUNS_PER_HOUR (or yaml bot.max_runs_per_hour)")
        # Optional cost ceilings, off by default: the per-file Investigator and the diff cuts already bound a large PR.
        self.max_diff_for_review = _int_env("BOT_MAX_DIFF_FOR_REVIEW_CHARS", 0)
        self.max_files_for_review = _int_env("BOT_MAX_FILES_FOR_REVIEW", 0)

        self.bedrock_timeout = 240
        self.max_context_chars = 800000
        self.max_github_search_results = 8
        self.github_api_timeout = 10
        # Extensible so adopters can allow repo-specific labels (e.g. python, java).
        self.allowed_labels = _parse_allowed_labels(
            os.getenv("BOT_ALLOWED_LABELS"),
            shadow_config.get(yml, "bot", "allowed_labels"),
            _DEFAULT_ALLOWED_LABELS,
        )

        # Off only escalates PRs (`pipeline_disabled`); issues still run. SHADOW_DISABLED=true stops the whole bot.
        _pipeline_env = os.getenv("BOT_AGENT_PIPELINE", "").strip().lower()
        self.agent_pipeline = _pipeline_env not in ("0", "false", "no", "off")

        self.investigator_max_turns = _int_env("BOT_INVESTIGATOR_MAX_TURNS", 15)
        self.investigator_max_tool_calls = _int_env("BOT_INVESTIGATOR_MAX_TOOL_CALLS", 50)
        self.investigator_max_tool_output_chars = _int_env(
            "BOT_INVESTIGATOR_MAX_TOOL_OUTPUT", 400_000,
        )

        self.critic_max_turns = _int_env("BOT_CRITIC_MAX_TURNS", 10)
        self.critic_max_tool_calls = _int_env("BOT_CRITIC_MAX_TOOL_CALLS", 30)
        self.critic_max_tool_output_chars = _int_env(
            "BOT_CRITIC_MAX_TOOL_OUTPUT", 200_000,
        )
        # 0 would silently drop the diff from Investigator/Critic.
        agent_max_diff = _int_env("BOT_AGENT_MAX_DIFF_CHARS", 200_000)
        if agent_max_diff == 0:
            logger.warning(
                "BOT_AGENT_MAX_DIFF_CHARS=0 would drop the diff; using default 200000",
            )
            agent_max_diff = 200_000
        self.agent_max_diff_chars = agent_max_diff
        self.review_profile = resolve_review_profile(yml)
        self.review_depth = resolve_review_depth(yml, self.review_profile)
        # 0 would leave every finding unchecked, so it means the default (parallelism floors at 1).
        # On deequ, 6 calls ran out before the test search that decides a finding; 12 and 7 let it finish.
        self.critic_finding_max_tool_calls = _int_env("BOT_CRITIC_FINDING_MAX_TOOL_CALLS", 12) or 12
        self.critic_finding_max_turns = _int_env("BOT_CRITIC_FINDING_MAX_TURNS", 7) or 7
        self.critic_max_findings = _int_env("BOT_CRITIC_MAX_FINDINGS", 24) or 24
        self.critic_parallelism = max(1, _int_env("BOT_CRITIC_PARALLELISM", 8))
        self.investigator_file_max_tool_calls = _int_env("BOT_INVESTIGATOR_FILE_MAX_TOOL_CALLS", 30)
        self.escalate_bug_reports = str(shadow_config.env_or(
            "BOT_ESCALATE_BUG_REPORTS", shadow_config.get(yml, "bot", "escalate_bug_reports"), "true",
        )).strip().lower() not in ("0", "false", "no", "off")
        self.tools_read_pr = str(shadow_config.env_or(
            "BOT_TOOLS_READ_PR", shadow_config.get(yml, "review", "tools_read_pr"), "false",
        )).strip().lower() in ("1", "true", "yes", "on")
        self.review_knowledge_base = str(shadow_config.get(yml, "review", "knowledge_base")).strip().lower() not in ("0", "false", "no", "off")
        self.per_file_max_files = _int_env("BOT_PER_FILE_MAX_FILES", 12) or 12
        # Per-file loops run sequentially; 780s keeps the analyze job under its 15-minute timeout.
        self.pipeline_wall_clock_seconds = _int_env(
            "BOT_PIPELINE_WALL_CLOCK_S", 780 if self.review_profile == "maintainer" else 480,
        )
        # Reporter latency on slow Bedrock days runs 20-45s.
        self.reporter_min_remaining_seconds = _int_env("BOT_REPORTER_MIN_REMAINING_S", 60)


def _dry_run():
    return os.getenv("DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


def _require_guardrail():
    # Default ON so a production run never silently runs sanitizer-only.
    return os.getenv("BOT_REQUIRE_GUARDRAIL", "true").strip().lower() not in ("0", "false", "no", "off")


def guardrail_gate_fails():
    """True when Config() exits for a missing guardrail; doctor shares it so the two cannot disagree."""
    return _require_guardrail() and not _dry_run() and not os.getenv("GUARDRAIL_ID", "").strip()


def _require(name):
    val = os.getenv(name)
    if not val:
        logger.error(f"Missing required env var: {name}")
        sys.exit(1)
    return val


def _int_env(name, default):
    """Return the env int; unparseable or negative values fall back to default (a `-1` would disable a cap)."""
    raw = os.getenv(name)
    try:
        n = int(raw) if raw else default
    except (TypeError, ValueError):
        logger.warning(
            "%s=%r is not parseable as int; using default %d", name, raw, default,
        )
        return default
    if n < 0:
        logger.warning(
            "%s=%d is negative; using default %d", name, n, default,
        )
        return default
    return n


def _str_or_default(val, default):
    return val if isinstance(val, str) else default


def _repo_path_or_default(val, default, name):
    val = _str_or_default(val, default)
    reason = shadow_config.escapes_repo_root(val)
    if reason:
        logger.warning("%s rejected: %s %r; using %r", name, reason, val, default)
        return default
    return val


def _scrub_codeblock_token(val):
    if not isinstance(val, str):
        return ""
    return val.replace("`", "").replace("\n", "").replace("\r", "").strip()


def resolve_review_profile(yml):
    """`maintainer` adds per-file investigation, keep-by-default filtering and a severity floor."""
    profile = str(shadow_config.env_or(
        "BOT_REVIEW_PROFILE", shadow_config.get(yml, "review", "profile"), "precise",
    )).strip().lower()
    if profile not in ("precise", "maintainer"):
        logger.warning("Unknown review profile %r; using 'precise'", profile)
        profile = "precise"
    return profile


def resolve_review_depth(yml, profile):
    """`fixed` or `adaptive`; adaptive needs the maintainer profile, whose per-file loops and confidence cut it builds on."""
    depth = str(shadow_config.env_or(
        "BOT_REVIEW_DEPTH", shadow_config.get(yml, "review", "depth"), "fixed",
    )).strip().lower()
    if depth not in ("fixed", "adaptive"):
        logger.warning("Unknown review depth %r; using 'fixed'", depth)
        return "fixed"
    if depth == "adaptive" and profile != "maintainer":
        logger.warning("Review depth 'adaptive' needs the maintainer profile; using 'fixed'")
        return "fixed"
    return depth


def _scrub_attribution(val):
    """Return a footer-safe attribution; it is posted outside sanitize(), so it must self-scrub to that standard."""
    if not isinstance(val, str):
        return ""
    val = val.replace("\r", " ").replace("\n", " ").replace("`", "")
    # Escape rather than delete: deleting once turns `<<!--!-- x ---->>` back into a live comment.
    val = val.replace("<", "&lt;").replace(">", "&gt;")
    # Zero-width breaks stop @mentions and #issue-refs from firing.
    val = val.replace("@", "@\u200b").replace("#", "#\u200b")
    from .sanitizer import sanitize
    return (sanitize(val) or "").strip()[:200]


def _scrub_label(val, default):
    """GitHub label spec: non-empty, ≤50 chars, no commas / control chars."""
    if not isinstance(val, str):
        return default
    val = "".join(c for c in val if c.isprintable() and c != ",").strip()
    if not val:
        return default
    return val[:50]


_DEFAULT_ALLOWED_LABELS = frozenset({
    "bug", "enhancement", "question", "documentation", "help-wanted",
})


def _parse_allowed_labels(env_val, yaml_val, default):
    """Return env (comma-separated) > yaml list > default labels, scrubbed; an empty result falls back to default."""
    items = None
    if env_val is not None and env_val.strip():
        items = env_val.split(",")
    elif isinstance(yaml_val, (list, tuple)):
        items = yaml_val
    elif isinstance(yaml_val, str) and yaml_val.strip():
        # tolerate a scalar yaml string ("python,java") like the env form
        items = yaml_val.split(",")
    if items is None:
        return set(default)
    _sentinel = object()
    scrubbed = {
        lbl for lbl in (_scrub_label(x, _sentinel) for x in items)
        if lbl is not _sentinel
    }
    return scrubbed or set(default)


def _int_in_range_or_default(val, default, *, name):
    """Return an int in [0, 100]; bad types and negatives fall back to default, values above 100 clamp to 100.
    Negatives must not clamp to 0, which some fields read as "disabled"."""
    if isinstance(val, bool):
        logger.warning(
            "%s=%r is a bool, not an int; using default %d", name, val, default,
        )
        return default
    if isinstance(val, int):
        n = val
    elif isinstance(val, str):
        try:
            n = int(val.strip())
        except (TypeError, ValueError):
            logger.warning(
                "%s=%r is not parseable as int; using default %d",
                name, val, default,
            )
            return default
    else:
        logger.warning(
            "%s=%r is %s, not an int; using default %d",
            name, val, type(val).__name__, default,
        )
        return default
    if n < 0:
        logger.warning(
            "%s=%d is negative; using default %d", name, n, default,
        )
        return default
    if n > 100:
        logger.warning(
            "%s=%d is above maximum (100); clamping to 100 (default would be %d)",
            name, n, default,
        )
        return 100
    return n


def _scrub_model_id(val, default):
    """Return the model ID without backticks, whitespace or control chars; it is rendered in Markdown and the artifact."""
    if not isinstance(val, str):
        return default
    val = "".join(
        c for c in val if c.isprintable() and not c.isspace() and c != "`"
    ).strip()
    if not val:
        return default
    return val[:128]


def _scrub_marker_token(val, default):
    """Return a name safe inside `<!-- {bot}:clean -->` (no `--`), or default if its marker would trip the sanitizer.
    The rejected suffixes are fixed here, not read from sanitizer, so new markers cannot invalidate a deployed name."""
    if not isinstance(val, str):
        return default
    val = "".join(c for c in val if c.isalnum() or c in "-_")
    val = re.sub(r"-{2,}", "-", val)
    val = re.sub(r"_{2,}", "_", val)
    val = val.strip("-_")
    val = val[:32]
    if not val:
        return default
    if re.search(r"(?<![a-z])system$", val, re.IGNORECASE):
        logger.warning(
            "bot.name=%r would render a marker tripping the sanitizer; "
            "using default %r",
            val, default,
        )
        return default
    return val
