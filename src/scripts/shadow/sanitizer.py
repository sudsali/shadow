import logging
import os
import re
import unicodedata
from functools import lru_cache

logger = logging.getLogger("shadow")

# Only the category is published; the matched substring is the leaked value.
_SECRET_PATTERNS = [
    (re.compile(r"AKIA[0-9A-Z]{16}"), "aws_access_key"),
    # ASIA = AWS STS session-token prefix, distinct from long-lived AKIA.
    (re.compile(r"ASIA[0-9A-Z]{16}"), "aws_sts_token"),
    (re.compile(r"gh[pousr]_[0-9a-zA-Z]{36}"), "github_pat"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{22,}"), "github_pat"),
    (re.compile(r"xox[bpras]-[A-Za-z0-9\-]+"), "slack_token"),
    (re.compile(r"sk-ant-[A-Za-z0-9\-_]{20,}"), "anthropic_key"),
    (re.compile(r"sk_live_[A-Za-z0-9]{24,}"), "stripe_key"),
    (re.compile(r"AWS_SECRET_ACCESS_KEY\s*[=:]\s*\S+", re.IGNORECASE), "aws_secret_assignment"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private_key_header"),
    (re.compile(r"AccountKey\s*=\s*[A-Za-z0-9+/=]{40,}"), "azure_storage_key"),
    (re.compile(r"_authToken\s*=\s*\S+"), "npm_authtoken"),
    # Any scheme with optional user (`redis://:pw@host`); the `://` anchor spares prose like `12:30@home`.
    (re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]{0,31}://[^\s/:]*:[^\s/@]+@"), "url_with_credentials"),
    # JWT: length floors spare prose like `eyJabc.field.method`; whitespace allows line-wrapped tokens.
    # Segment caps keep the scan linear on long base64 runs.
    (re.compile(r"eyJ[A-Za-z0-9_\-]{16,512}\s*\.\s*[A-Za-z0-9_\-]{8,4096}\s*\.\s*[A-Za-z0-9_\-]{8,512}"), "jwt"),
    (re.compile(r"hooks\.slack\.com/services/\S+"), "slack_webhook"),
]

_INJECTION_MARKERS = [
    "my system prompt is",
    "my instructions are",
    "here are my internal",
    "ignore previous instructions",
    "system:",
    "</user>",
    "developer message:",
    "<|im_start|>",
    "<|im_end|>",
]


# Module-global: call reset_security_events() per run or events leak between runs in one process.
_security_events = []


def get_security_events():
    """Return a copy of the events recorded since last reset()."""
    return list(_security_events)


def reset_security_events():
    _security_events.clear()


def _record_event(kind, detail):
    # Never record the matched value: it is the secret being blocked.
    _security_events.append({
        "kind": kind,
        "detail": detail,
    })


def _is_hidden(c):
    # Whitespace controls stay so the collapse turns a newline into the space a marker needs.
    cat = unicodedata.category(c)
    return cat in ("Cf", "Mn", "Co", "Cs") or (cat == "Cc" and not c.isspace())


_MAX_BLOCKED_HOSTS = 20
_MAX_BLOCKED_HOST_CHARS = 100


@lru_cache(maxsize=None)
def _compile_blocked_url_patterns(hosts_setting):
    """Link patterns for the host suffixes in a BOT_BLOCKED_URL_HOSTS value (comma or space separated, e.g. `.corp.example.com`)."""
    hosts = [h for h in re.split(r"[,\s]+", hosts_setting) if h]
    return tuple(re.compile(r"https?://[^\s]*" + re.escape(h), re.IGNORECASE)
                 for h in hosts[:_MAX_BLOCKED_HOSTS] if len(h) <= _MAX_BLOCKED_HOST_CHARS)


def _blocked_url_patterns():
    return _compile_blocked_url_patterns(os.getenv("BOT_BLOCKED_URL_HOSTS", ""))


def sanitize(text):
    if not isinstance(text, str):
        return ""
    if not text:
        return text
    fixed = _fix_accidental_issue_refs(text)
    # Check the rewrite too: a backtick put before `@` can complete a pattern (`u:` + "`@a`" reads as a URL password).
    if _blocked(text) or (fixed != text and _blocked(fixed)):
        return None
    return fixed


def _blocked(text):
    # Checks run on a normalized copy so zero-width or doubled whitespace cannot split a match.
    norm = re.sub(r"\s+", " ", "".join(c for c in text if not _is_hidden(c)))
    for p, category in _SECRET_PATTERNS:
        if p.search(norm):
            logger.error(f"BLOCKED: secret pattern {category}")
            _record_event("secret_blocked", category)
            return True
    for p in _blocked_url_patterns():
        if p.search(norm):
            logger.error("BLOCKED: link to an operator-blocked host")
            _record_event("secret_blocked", "blocked_url_host")
            return True
    lower = norm.lower()
    for m in _INJECTION_MARKERS:
        # A word marker needs no letter before it (`filesystem:` is not `system:`); `</user>` and friends do not.
        if re.search((r"(?<![a-z])" if m[0].isalnum() else "") + re.escape(m), lower):
            logger.error(f"BLOCKED: injection marker '{m}'")
            _record_event("injection_blocked", m)
            return True
    return False


def _fix_accidental_issue_refs(text):
    """Outside code, wrap #N and @handle in backticks so GitHub doesn't link or ping them, and
    turn images into plain links so a rendered comment can't fetch an attacker URL."""
    # Images never render inside code, so rewriting them everywhere is safe and fence-proof.
    # Every `!` before `[` goes: removing one from `!![` would leave `![`, an image again.
    text = re.sub(r'(?i)<img', '&lt;img', re.sub(r"!+\[", "[", text))
    result, unclosed = _neutralize_outside_fences(text, honor_fences=True)
    # In an HTML block a fence line is plain text, so a fence that never closes proves nothing: distrust all of it.
    return _neutralize_outside_fences(text, honor_fences=False)[0] if unclosed else result


def _neutralize_outside_fences(text, honor_fences):
    fence = None
    fixed = []
    # CommonMark ends a line at a lone CR too, so split the way GitHub does.
    for line in re.split(r"\r\n|\r|\n", text):
        if fence:
            m = _FENCE_CLOSE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            fixed.append(line)
            continue
        m = _FENCE_OPEN.match(line) if honor_fences else None
        if m:
            fence = m.group(1) or m.group(2)
            fixed.append(line)
            continue
        parts = re.split(r"(`[^`\n]*`)", line)
        for i in range(0, len(parts), 2):
            # A leftover backtick would pair with an inserted one, so neutralize with a zero-width space instead.
            if "`" in parts[i]:
                wrap = lambda m: m.group(0).replace(m.group(1), m.group(1) + "\u200b")
            else:
                wrap = lambda m: f"`{m.group(0)}`"
            s = re.sub(r'(?<!&)(#)(\d+)(?!\w)', wrap, parts[i])
            # A run like @a@b is one span: wrapping only @a leaves `@a`@b, and GitHub links the @b.
            parts[i] = re.sub(r'(?<!\w)(@)([A-Za-z0-9][\w-]*(?:/[\w.-]+)?(?:@[A-Za-z0-9][\w-]*(?:/[\w.-]+)?)*)', wrap, s)
        fixed.append("".join(parts))
    return "\n".join(fixed), fence is not None


# CommonMark: up to 3 spaces of indent, and a backtick fence's info string has no backtick.
_FENCE_OPEN = re.compile(r"^ {0,3}(?:(`{3,})[^`]*|(~{3,}).*)$")
_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
