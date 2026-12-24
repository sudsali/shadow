"""Structured finding protocol stays aligned across the tool, prompt, and provenance."""
import hashlib
import json
from pathlib import Path

from shadow import findings, main, prompts


ROOT = Path(__file__).resolve().parents[2]
INVESTIGATOR = ROOT / "prompts" / "pr-investigator.txt"
LEGACY_INVESTIGATOR = Path(__file__).parent / "fixtures" / "pr-investigator-v115.txt"


def test_spec_enums_match_the_pipeline_contract():
    properties = findings.SPEC["toolSpec"]["inputSchema"]["json"]["properties"]
    schema = json.loads((ROOT / "src/scripts/shadow/schemas/pr_review_response.json").read_text())
    reporter_severity = schema["properties"]["analysis"]["items"]["properties"]["finding"]["properties"]["severity"]["enum"]
    assert set(properties["severity"]["enum"]) == set(main._SEVERITY_RANK) == set(reporter_severity)
    assert set(properties["status"]["enum"]) == set(main._CANDIDATE_STATUSES) | {"DISPROVED"}


def test_bundled_prompt_selects_structured_mode_and_legacy_fixture_does_not():
    bundled = INVESTIGATOR.read_text()
    legacy = LEGACY_INVESTIGATOR.read_text()
    assert findings.declares_structured(bundled)
    assert not findings.declares_structured(legacy)
    assert hashlib.sha256(legacy.encode()).hexdigest() == \
        "da31d19d983d4064367b315d91e4e4729c7be6c7ba58aca9885c57ea36c28299"


def test_free_text_env_and_secrets_manager_prompts_stay_text_mode(monkeypatch):
    monkeypatch.setenv("PR_INVESTIGATOR_PROMPT", "legacy free text instructions")
    text, source = prompts._resolve_prompt("PR_INVESTIGATOR_PROMPT", "pr-investigator.txt")
    assert source == "env:PR_INVESTIGATOR_PROMPT" and not findings.declares_structured(text)
    monkeypatch.delenv("PR_INVESTIGATOR_PROMPT")
    monkeypatch.setenv("SM_PR_INVESTIGATOR_PROMPT", "bot/investigator")
    monkeypatch.setattr(prompts, "_read_from_sm", lambda name: "legacy secret instructions")
    text, source = prompts._resolve_prompt("PR_INVESTIGATOR_PROMPT", "pr-investigator.txt")
    assert source == "sm:bot/investigator" and not findings.declares_structured(text)


def test_prompt_defines_tool_protocol_not_status_blocks():
    text = INVESTIGATOR.read_text()
    assert "Record every concern with the record_finding tool." in text
    assert "ID: <short id" not in text and "Emit STATUS blocks" not in text
    assert findings.NAME not in (ROOT / "prompts/pr-investigator-commit.txt").read_text()
    assert findings.NAME in prompts.STRUCTURED_COMMIT_PROMPT
    assert findings.NAME in prompts.FINDING_REPAIR_PROMPT and "{items}" in prompts.FINDING_REPAIR_PROMPT


def test_tool_and_prompt_reserve_hyphens_for_engine_id_prefixes():
    description = findings.SPEC["toolSpec"]["inputSchema"]["json"]["properties"]["id"]["description"]
    prompt = INVESTIGATOR.read_text()
    assert "starts with a letter and contains only letters, digits, and underscores" in description
    assert "starts with a letter and contains only letters, digits, and underscores" in prompt
    assert "up to 16 characters" in description and "up to 16 characters" in prompt


def test_prompt_examples_only_name_fields_the_spec_accepts():
    properties = findings.SPEC["toolSpec"]["inputSchema"]["json"]["properties"]
    expected = {
        "id", "status", "file", "line", "start_line", "hypothesis",
        "falsification_attempt", "severity", "confidence", "comment", "evidence", "trigger",
    }
    assert set(properties) == expected
    assert all(field in INVESTIGATOR.read_text() for field in expected - {"start_line", "trigger"})


def test_the_code_prompts_are_bound_into_provenance(monkeypatch):
    baseline = prompts.compute_prompt_provenance()["rollup_sha256"]
    monkeypatch.setattr(prompts, "STRUCTURED_COMMIT_PROMPT", prompts.STRUCTURED_COMMIT_PROMPT + " changed")
    assert prompts.compute_prompt_provenance()["rollup_sha256"] != baseline
    monkeypatch.undo()
    monkeypatch.setattr(prompts, "FINDING_REPAIR_PROMPT", prompts.FINDING_REPAIR_PROMPT + " changed")
    assert prompts.compute_prompt_provenance()["rollup_sha256"] != baseline
    monkeypatch.undo()
    monkeypatch.setattr(prompts, "GROUPING_PROMPT", prompts.GROUPING_PROMPT + " changed")
    assert prompts.compute_prompt_provenance()["rollup_sha256"] != baseline


def test_the_grouping_call_is_priced_as_the_critic_model():
    usage = {"inputTokens": 1_000_000, "outputTokens": 0}
    critic = dict(main._empty_stage_metrics(), **main._call_metrics(usage, "us.anthropic.claude-opus-5-5"))
    reporter = dict(main._empty_stage_metrics(), **main._call_metrics(usage, "us.anthropic.claude-haiku-5-5"))
    assert main._stage_cost(critic) > main._stage_cost(reporter) > 0


def test_call_metrics_keep_cache_reads_and_writes_apart():
    got = main._call_metrics({"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3, "cacheWriteInputTokens": 4}, "m")
    assert (got["input_tokens"], got["output_tokens"], got["cache_read_tokens"], got["cache_write_tokens"]) == (1, 2, 3, 4)
