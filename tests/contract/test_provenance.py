"""Provenance is the audit trail whose shape adopters parse from the artifact."""
import os

import pytest

from shadow.prompts import compute_prompt_provenance


@pytest.fixture(autouse=True)
def _isolate_prompt_env(monkeypatch):
    """Clear inline/SM prompt env so _resolve_prompt never makes a Secrets Manager call."""
    from shadow import prompts as prompts_mod
    for _stage, env_var, _filename, _fb in prompts_mod._ACTIVE_PROMPTS:
        monkeypatch.delenv(env_var, raising=False)
        monkeypatch.delenv(f"SM_{env_var}", raising=False)


# Every prompt the bot loads, PR and issue surfaces alike.
_EXPECTED_STAGES = {
    "investigator", "critic", "reporter",
    "investigator_commit", "critic_commit",
    "issue_classify", "issue_respond", "followup",
}


def test_provenance_has_rollup_and_prompts():
    p = compute_prompt_provenance()
    assert isinstance(p["rollup_sha256"], str) and len(p["rollup_sha256"]) == 64
    assert isinstance(p["prompts"], list)
    stages = {e["stage"] for e in p["prompts"]}
    assert stages == _EXPECTED_STAGES


def test_each_prompt_entry_has_required_fields():
    p = compute_prompt_provenance()
    for entry in p["prompts"]:
        assert set(entry.keys()) >= {"stage", "source", "sha256", "len", "loaded"}
        assert len(entry["sha256"]) == 64


def test_all_active_surfaces_covered():
    # A surface must not silently drop out of the audit rollup.
    from shadow import prompts as prompts_mod
    active = {stage for stage, *_ in prompts_mod._ACTIVE_PROMPTS}
    p = compute_prompt_provenance()
    assert {e["stage"] for e in p["prompts"]} == active == _EXPECTED_STAGES


def test_issue_prompt_swap_changes_rollup(monkeypatch):
    # The issue surface is as tamper-evident as the PR prompts.
    p1 = compute_prompt_provenance()
    monkeypatch.setenv("ISSUE_CLASSIFY_PROMPT", "tampered issue-classify content")
    p2 = compute_prompt_provenance()
    assert p1["rollup_sha256"] != p2["rollup_sha256"]
    ic = next(e for e in p2["prompts"] if e["stage"] == "issue_classify")
    assert ic["source"] == "env:ISSUE_CLASSIFY_PROMPT"


def test_rollup_changes_when_prompt_overridden(monkeypatch):
    p1 = compute_prompt_provenance()
    monkeypatch.setenv("PR_INVESTIGATOR_PROMPT", "different content")
    p2 = compute_prompt_provenance()
    assert p1["rollup_sha256"] != p2["rollup_sha256"]
    inv = next(e for e in p2["prompts"] if e["stage"] == "investigator")
    assert inv["source"] == "env:PR_INVESTIGATOR_PROMPT"


def test_rollup_stable_across_calls():
    assert compute_prompt_provenance()["rollup_sha256"] == \
        compute_prompt_provenance()["rollup_sha256"]


def test_loaded_flag_false_when_prompt_missing(monkeypatch, tmp_path):
    from shadow import prompts as prompts_mod
    monkeypatch.setattr(prompts_mod, "_PROMPTS_DIR", tmp_path)
    monkeypatch.delenv("PR_INVESTIGATOR_PROMPT", raising=False)
    p = compute_prompt_provenance()
    inv = next(e for e in p["prompts"] if e["stage"] == "investigator")
    assert inv["loaded"] is False
    assert inv["len"] == 0
