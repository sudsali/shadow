import logging
import requests

from .sanitizer import sanitize

logger = logging.getLogger("shadow")


class SlackClient:
    def __init__(self, cfg):
        self._webhook = cfg.slack_webhook_url
        self._enabled = cfg.enable_slack
        self._dry_run = cfg.dry_run
        self._bot_name = getattr(cfg, "bot_name", "shadow")
        self._repo = getattr(cfg, "repo", "")

    def send_escalation(self, number, title, url, labels):
        """Return False only when a configured delivery failed; a disabled or dry-run skip returns True."""
        if not self._enabled:
            return True
        if self._dry_run:
            logger.info(f"[DRY RUN] Slack escalation for #{number}")
            return True
        # Title is attacker-controlled, and Slack may retain it after the GitHub copy is deleted.
        scrubbed = sanitize(title)
        safe_source = scrubbed if scrubbed is not None else "[redacted by Shadow]"
        safe_title = (
            safe_source.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        label_text = ", ".join(f"`{l}`" for l in labels) if labels else "_none_"
        repo_prefix = f"{self._repo} " if self._repo else ""
        text = (
            f"*{repo_prefix}Issue #{number}*\n"
            f">{safe_title}\n\n"
            f"*Labels:* {label_text}\n"
            f"*Status:* {self._bot_name.title()} flagged this for maintainer review\n\n"
            f"<{url}|View on GitHub>"
        )
        return self._send({"text": text})

    def _send(self, payload):
        """Return True on HTTP 200, else False; never raises so a Slack outage cannot fail the run."""
        try:
            resp = requests.post(self._webhook, json=payload, timeout=10)
            if resp.status_code != 200:
                logger.error("Slack delivery failed: HTTP %s", resp.status_code)
                return False
            return True
        except Exception as e:
            # Type only: str(e) embeds the webhook URL, whose path is the bearer credential.
            logger.error("Slack delivery failed: %s", type(e).__name__)
            return False
