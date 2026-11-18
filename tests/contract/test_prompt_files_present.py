"""Every prompt file the bot loads exists and is non-empty, since a missing one only surfaces in production as `prompt_load_failed`.

EXPECTED derives from prompts._ACTIVE_PROMPTS, so a prompt added to the engine requires its file here.
"""
from pathlib import Path

from shadow import prompts as prompts_mod

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"

EXPECTED = tuple(filename for _stage, _env, filename, _fb in prompts_mod._ACTIVE_PROMPTS)


def test_expected_covers_all_surfaces():
    # A regression dropping prompts from _ACTIVE_PROMPTS would shrink the guarded set silently.
    assert set(EXPECTED) >= {
        "pr-investigator.txt", "pr-investigator-commit.txt", "pr-critic.txt",
        "pr-critic-commit.txt", "pr-reporter.txt",
        "issue-classify.txt", "issue-respond.txt", "followup.txt",
    }


def test_all_prompt_files_present():
    missing = [name for name in EXPECTED if not (PROMPTS / name).exists()]
    assert not missing, f"missing prompt files: {missing}"


def test_prompt_files_are_non_empty():
    for name in EXPECTED:
        body = (PROMPTS / name).read_text()
        assert body.strip(), f"{name} is empty"


def test_no_scala_specific_path_glob_remaining():
    # A hardcoded path_glob=".scala" silently filters out findings in non-Scala repos.
    inv = (PROMPTS / "pr-investigator.txt").read_text()
    crit = (PROMPTS / "pr-critic.txt").read_text()
    assert 'path_glob=".scala"' not in inv
    assert 'path_glob=".scala"' not in crit


def test_investigator_prompt_does_not_hardcode_the_reporter_threshold():
    # The Reporter threshold differs by profile (8 precise, 6 maintainer); the shared investigator prompt must not state one.
    assert "CONFIDENCE >= " not in (PROMPTS / "pr-investigator.txt").read_text()
