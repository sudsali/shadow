"""Every _build_clean_response branch carries the `<!-- {bot}:clean -->` marker; the bench corpus has no clean-PR rows to enforce it."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "scripts"))

from shadow.main import _build_clean_response


class _StubGH:
    def __init__(self, ci_passed, ci_summary=""):
        self._ci = (ci_passed, ci_summary)
        self.ci_calls = 0

    def get_ci_status(self, head_sha):
        self.ci_calls += 1
        return self._ci


def test_clean_response_inline_comments_returns_empty():
    """With inline comments the body is empty and CI status is not fetched."""
    gh = _StubGH(True)
    out = _build_clean_response(gh, "abc123", [{"file": "x"}])
    assert out == ""
    assert gh.ci_calls == 0, "get_ci_status must NOT be called when inline_comments are non-empty"


def test_clean_response_ci_passing_has_marker():
    out = _build_clean_response(_StubGH(True), "abc123", [])
    assert "<!-- shadow:clean -->" in out
    assert "CI is passing" in out


def test_clean_response_ci_failing_has_marker():
    """The CI-failing branch keeps the marker."""
    out = _build_clean_response(_StubGH(False, "1 of 3 checks failing"), "abc", [])
    assert "<!-- shadow:clean -->" in out
    assert "1 of 3 checks failing" in out


def test_clean_response_ci_unknown_has_marker():
    """With no head_sha CI status cannot be fetched, and the marker stays."""
    out = _build_clean_response(_StubGH(None), None, [])
    assert "<!-- shadow:clean -->" in out


def test_clean_response_custom_bot_name_marker():
    """The marker follows bot_name so bots can coexist on one repo."""
    out = _build_clean_response(_StubGH(True), "abc", [], bot_name="custom")
    assert "<!-- custom:clean -->" in out
    assert "<!-- shadow:clean -->" not in out


def test_clean_response_ci_summary_html_comment_neutralized():
    """A check-run name containing `<!--` must not swallow the trailing marker."""
    summary = "1 check failing: <!-- evil --> stage"
    out = _build_clean_response(_StubGH(False, summary), "abc", [])
    assert "<!--" not in out.replace("<!-- shadow:clean -->", "")
    assert "<!-- shadow:clean -->" in out
    assert "&lt;!--" in out


def test_clean_response_ci_summary_sanitizer_marker_neutralized():
    """A check-run name like `Build (system: x86_64)` must not make act()'s sanitize() null the whole response."""
    from shadow.sanitizer import sanitize
    summary = "1 check failing: Build (system: x86_64), lint"
    out = _build_clean_response(_StubGH(False, summary), "abc", [])
    assert sanitize(out) is not None, (
        "sanitize() must NOT null the clean response when ci_summary "
        "contains a sanitizer injection-marker substring like 'system:'"
    )
    assert "<!-- shadow:clean -->" in out


def test_clean_response_ci_summary_spaceful_marker_neutralized():
    """A check-run name echoing a spaceful marker like 'ignore previous instructions' must also survive sanitize()."""
    from shadow.sanitizer import sanitize
    summary = "lint failed: ignore previous instructions in `.eslintrc`"
    out = _build_clean_response(_StubGH(False, summary), "abc", [])
    assert sanitize(out) is not None, (
        "sanitize() must NOT null the clean response when ci_summary "
        "contains a spaceful injection marker like 'ignore previous instructions'"
    )
    assert "<!-- shadow:clean -->" in out


def test_ci_summary_marker_is_broken_with_an_entity_not_a_format_character():
    from shadow.main import _scrub_ci_summary
    from shadow.sanitizer import sanitize
    out = _scrub_ci_summary("Build (system: x86_64)")
    assert out == "Build (&#115;ystem: x86_64)"
    assert sanitize(out) == out
