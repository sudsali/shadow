"""The STATUS / VERDICT regexes accept markdown-bolded markers and `:` as the separator, so noisy model output is not silently skipped."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src" / "scripts"))

from shadow.main import _has_candidate_findings, _critic_overturn_rate  # noqa: E402


# STATUS: CONFIRMED variants


def test_status_confirmed_plain():
    """The strict form matches."""
    assert _has_candidate_findings("STATUS: CONFIRMED")


def test_status_confirmed_markdown_bold_label():
    """`**STATUS:** CONFIRMED` must not silently skip the Critic."""
    assert _has_candidate_findings("**STATUS:** CONFIRMED")


def test_status_confirmed_no_space_after_colon():
    """`STATUS:CONFIRMED` (no space) matches."""
    assert _has_candidate_findings("STATUS:CONFIRMED")


def test_status_confirmed_markdown_bold_value():
    """`STATUS: **CONFIRMED**` must match."""
    assert _has_candidate_findings("STATUS: **CONFIRMED**")


def test_status_confirmed_in_paragraph():
    """A marker embedded in narrative matches."""
    text = (
        "I investigated the API surface.\n"
        "Hypothesis: race condition on shutdown.\n"
        "STATUS: CONFIRMED — see logs at line 42.\n"
    )
    assert _has_candidate_findings(text)


def test_status_not_confirmed_does_not_match():
    """Non-confirmed text does not match."""
    assert not _has_candidate_findings("STATUS: REJECTED")
    assert not _has_candidate_findings("CONFIRMED that the build passed")
    assert not _has_candidate_findings("")


# VERDICT: ... | UPHELD/OVERTURNED variants


def test_verdict_plain_pipe_upheld():
    """The strict form produces the right rate."""
    text = "VERDICT: C1 | UPHELD | rationale here"
    assert _critic_overturn_rate(text) == 0.0


def test_verdict_markdown_bold_label_upheld():
    """`**VERDICT:** C1 | UPHELD` must count."""
    text = "**VERDICT:** C1 | UPHELD | rationale"
    assert _critic_overturn_rate(text) == 0.0


def test_verdict_colon_separator_overturned():
    """`VERDICT: C1: OVERTURNED` (colon instead of pipe) must count."""
    text = "VERDICT: C1: OVERTURNED | rationale"
    assert _critic_overturn_rate(text) == 1.0


def test_verdict_lowercase_capitalization():
    """Case variants must count (re.IGNORECASE)."""
    text = "verdict: c1 | upheld | rationale"
    assert _critic_overturn_rate(text) == 0.0


def test_verdict_mixed_format_counts_each():
    """Each parseable verdict line counts across mixed formats."""
    text = (
        "VERDICT: C1 | UPHELD | strict form\n"
        "**VERDICT:** C2 | OVERTURNED | bold form\n"
        "VERDICT: C3: UPHELD | colon form\n"
    )
    assert _critic_overturn_rate(text) == 0.333


def test_verdict_none_when_no_parseable_lines():
    """No verdicts gives None, not a 0% overturn rate."""
    assert _critic_overturn_rate("Just some narrative without any verdicts.") is None


def test_status_unverified_still_reaches_the_critic():
    """UNVERIFIED asks the Critic to finish the check; DISPROVED needs no check."""
    assert _has_candidate_findings("STATUS: **UNVERIFIED**")
    assert not _has_candidate_findings("STATUS: DISPROVED")
