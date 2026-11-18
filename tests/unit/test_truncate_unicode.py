"""GitHub caps comment bodies at 65,536 UTF-16 code units, and emoji take two each, so truncating by len() lets a 422 through."""
from shadow.github_client import (
    _truncate_comment_body,
    _GITHUB_COMMENT_MAX_UNITS,
    _COMMENT_TRUNCATE_AT_UNITS,
    _COMMENT_TRUNCATE_MARKER,
)


def _utf16_units(s):
    return len(s.encode("utf-16-le")) // 2


def test_short_body_passthrough():
    assert _truncate_comment_body("hello") == "hello"


def test_empty_body_passthrough():
    """An empty string returns as-is."""
    assert _truncate_comment_body("") == ""


def test_none_returns_empty_string():
    """A non-string coerces to "" because the GitHub API needs a str."""
    assert _truncate_comment_body(None) == ""


def test_under_cap_unmodified():
    body = "a" * (_GITHUB_COMMENT_MAX_UNITS - 100)
    assert _truncate_comment_body(body) == body


def test_at_exact_cap_passes_through():
    """A body of exactly the cap passes through."""
    body = "a" * _GITHUB_COMMENT_MAX_UNITS
    out = _truncate_comment_body(body)
    assert out == body


def test_oversize_ascii_truncated_with_marker():
    body = "a" * (_GITHUB_COMMENT_MAX_UNITS + 1000)
    out = _truncate_comment_body(body)
    assert out.endswith(_COMMENT_TRUNCATE_MARKER)
    total_units = _utf16_units(out)
    assert total_units <= _COMMENT_TRUNCATE_AT_UNITS + _utf16_units(_COMMENT_TRUNCATE_MARKER)


def test_emoji_truncation_respects_utf16():
    """Emoji are surrogate pairs, so a codepoint slice would keep up to 128,000 units; truncation must stay under the cap."""
    body = "\U0001F525" * 40_000
    out = _truncate_comment_body(body)
    assert _utf16_units(out) <= _GITHUB_COMMENT_MAX_UNITS


def test_truncation_does_not_split_surrogate_pair():
    """A cut mid-surrogate drops the orphan half instead of emitting an invalid char."""
    # The cut is at an even unit offset, so only a leading ASCII char shifts it into the middle of a pair.
    body = "a" + "\U0001F525" * 32_768
    out = _truncate_comment_body(body)
    assert out == "a" + "\U0001F525" * 31_999 + _COMMENT_TRUNCATE_MARKER


def test_mixed_ascii_and_emoji_under_cap():
    """A mixed ASCII and emoji body whose total exceeds the cap is truncated under it."""
    body = ("\U0001F525" * 30_000) + ("a" * 10_000)
    out = _truncate_comment_body(body)
    assert _utf16_units(out) <= _GITHUB_COMMENT_MAX_UNITS
    assert out.endswith(_COMMENT_TRUNCATE_MARKER)
