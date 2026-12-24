"""`review.knowledge_base: false` keeps the knowledge base out of PR reviews and leaves issue answers as they were."""
import json

import pytest

from shadow import main, prompts
from tests.integration.test_followup_analyze import _FakeBedrock, _FakeKB, _item, _run  # noqa: F401


@pytest.mark.parametrize("yml, sent", [
    ("", "KB TEXT"), ("review:\n  knowledge_base: true\n", "KB TEXT"),
    ("review:\n  knowledge_base: false\n", ""), ('review:\n  knowledge_base: "off"\n', "")])
def test_a_pr_review_gets_the_knowledge_base_unless_it_is_turned_off(_run, monkeypatch, tmp_path, yml, sent):  # noqa: F811
    (tmp_path / ".shadow.yml").write_text(yml)
    monkeypatch.setattr(_FakeKB, "build_context", lambda self, text: "KB TEXT")
    seen = {}
    monkeypatch.setattr(main, "_run_agent_pipeline", lambda **k: seen.update(k) or main._write_artifact({"action": "SKIP"}))
    _run(dict(_item(), pull_request={}), [], event_type="pull_request", event_action="opened")
    assert seen["context"] == sent


def test_an_issue_answer_keeps_the_knowledge_base(_run, monkeypatch, tmp_path):  # noqa: F811
    (tmp_path / ".shadow.yml").write_text("review:\n  knowledge_base: false\n")
    monkeypatch.setattr(_FakeKB, "build_context", lambda self, text: "KB TEXT")
    monkeypatch.setattr(prompts, "get_issue_prompt", lambda: "CLASSIFY")
    _run(_item(), [], event_type="issues", bedrock_responses=[json.dumps({"action": "RESPOND", "response": "ok", "labels": []})])
    assert "KB TEXT" in _FakeBedrock.last_system
