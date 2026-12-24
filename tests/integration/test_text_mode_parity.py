"""Text mode end to end, analyze() then act(): every model request, the artifact and the GitHub payloads stay as v1.16 phase 2 made them.
The golden file was written by 8bf474f; only the provenance rollup and the integrity stamp may differ."""
import json
import subprocess
from pathlib import Path

import pytest
import requests

from shadow import github_client, main as main_mod

GOLDEN = Path(__file__).parent / "fixtures" / "text_mode_golden.json"
LEGACY = Path(__file__).resolve().parents[1] / "contract" / "fixtures" / "pr-investigator-v115.txt"
NOTES = ("ID: C1\nFILE: src/new.py\nLINE: 2\nHYPOTHESIS: divides by zero\nFALSIFICATION_ATTEMPT: read it\nSTATUS: CONFIRMED\n"
         "SEVERITY: BUG\nCONFIDENCE: 9\nCOMMENT: g() divides by zero\nEVIDENCE: src/new.py:2\n\n"
         "ID: C2\nFILE: src/old.py\nLINE: 40\nHYPOTHESIS: off the diff\nFALSIFICATION_ATTEMPT: read it\nSTATUS: CONFIRMED\n"
         "SEVERITY: EDGE_CASE\nCONFIDENCE: 8\nCOMMENT: an old caller breaks\nEVIDENCE: src/old.py:40\n")
ANALYSIS = [{"file": "src/new.py", "line": 2, "hypothesis": "divides by zero", "falsification_attempt": "read it", "disproved": False,
             "finding": {"severity": "BUG", "comment": "g() divides by zero", "evidence": "src/new.py:2"}},
            {"file": "src/old.py", "line": 40, "hypothesis": "off the diff", "falsification_attempt": "read it", "disproved": False,
             "finding": {"severity": "EDGE_CASE", "comment": "an old caller breaks", "evidence": "src/old.py:40"}}]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, check=True, text=True).stdout


def _checkout(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / ".shadow.yml").write_text("bot:\n  name: base-bot\ncodebase:\n  language: python\n  src_dir: src\n  file_ext: .py\n")
    (repo / "src/old.py").write_text("def f():\n    return 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src/new.py").write_text("def g():\n    return 1 / 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").strip()
    diff = _git(repo, "diff", base, head)
    _git(repo, "checkout", "-q", base)
    return repo, diff


class _Bedrock:
    log = []

    def __init__(self, cfg):
        pass

    def converse_with_tools(self, system_prompt, messages, tool_specs, model_id=None, **k):
        self.log.append({"call": "converse_with_tools", "system": system_prompt, "messages": messages,
                         "tools": [t["toolSpec"]["name"] for t in tool_specs], "model_id": model_id})
        critic = "<investigator_notes>" in messages[0]["content"][0]["text"]
        if not any("toolResult" in b for m in messages for b in m["content"]):
            return {"stopReason": "tool_use", "output": {"message": {"role": "assistant", "content": [
                {"toolUse": {"toolUseId": "t0", "name": "read_file", "input": {"path": "src/new.py"}}}]}}}
        text = "\n".join(f"VERDICT: {i} | UPHELD | read src/new.py" for i in ("C1", "C2")) if critic else NOTES
        return {"stopReason": "end_turn", "output": {"message": {"role": "assistant", "content": [{"text": text}]}}}

    def invoke_with_usage(self, system_prompt, user_prompt, **k):
        self.log.append({"call": "invoke_with_usage", "system": system_prompt, "user": user_prompt,
                         **{key: k.get(key) for key in ("json_schema", "model_id", "untrusted_text", "max_tokens")}})
        return json.dumps({"analysis": ANALYSIS}), {"inputTokens": 10, "outputTokens": 5}

    def last_failed_model(self):
        return None

    def last_failure_was_throttle(self):
        return False

    this_thread_was_throttled = last_failure_was_throttle

    def is_model_available(self, model_id):
        return True


def _run(monkeypatch, tmp_path):
    repo, diff = _checkout(tmp_path)
    env = {"GITHUB_WORKSPACE": str(repo), "SHADOW_REPO_ROOT": str(repo), "GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t",
           "EVENT_TYPE": "pull_request", "EVENT_ACTION": "opened", "ISSUE_NUMBER": "7", "BOT_REQUIRE_GUARDRAIL": "false",
           "BOT_MAX_RUNS_PER_HOUR": "0", "SHADOW_CLOUDWATCH_DISABLED": "true", "BOT_REVIEW_DEPTH": "fixed",
           "PR_INVESTIGATOR_PROMPT": LEGACY.read_text(), "DRY_RUN": "false"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in ("BEDROCK_CRITIC_MODEL_ID", "BOT_NAME", "CODEBASE_SRC_DIR", "BOT_TOOLS_READ_PR", "BOT_REVIEW_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    artifact = tmp_path / "result.json"
    monkeypatch.setattr(main_mod, "ARTIFACT_PATH", str(artifact))
    item = {"number": 7, "title": "t", "body": "b", "user": {"login": "dev"}, "state": "open", "html_url": "u",
            "head": {"sha": "f" * 40}, "changed_files": 1}
    files = [{"filename": "src/new.py", "status": "added", "patch": "@@ -0,0 +1,2 @@\n+def g():\n+    return 1 / 0"}]
    gh = main_mod.GitHubClient
    for name, value in {"get_pr": item, "get_issue": {"pull_request": {}, "title": "t"}, "get_comments": [], "get_pr_diff": diff,
                        "get_pr_files": files, "get_pr_review_comments": [], "get_ci_status": (True, "CI passed"),
                        "add_labels": True}.items():
        monkeypatch.setattr(gh, name, lambda self, *a, _v=value, **k: _v)
    monkeypatch.setattr(main_mod, "BedrockClient", _Bedrock)
    monkeypatch.setattr(main_mod.KnowledgeBase, "load", lambda self: None)
    monkeypatch.setattr(main_mod.KnowledgeBase, "build_context", lambda self, text: "")
    monkeypatch.setattr(_Bedrock, "log", [])
    main_mod.analyze()
    posts = []

    def post(url, json=None, **k):
        posts.append({"url": url, "json": json})
        return type("R", (), {"status_code": 422 if url.endswith("/reviews") else 201, "text": "", "headers": {}})()

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(github_client.requests, "post", post)
    main_mod.act()
    art = json.loads(artifact.read_text())
    art.pop("_integrity", None)
    art["provenance"]["prompts"].pop("rollup_sha256", None)
    return {"requests": _Bedrock.log, "artifact": art, "github": posts}


def _stable(value):
    """Drop what changes from run to run: timings and the temporary checkout path."""
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in value.items() if not k.endswith(("_ms", "_seconds", "started_at"))}
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


def test_text_mode_requests_artifact_and_github_payloads_are_unchanged(monkeypatch, tmp_path):
    got = json.loads(json.dumps(_stable(_run(monkeypatch, tmp_path))).replace(str(tmp_path), "<tmp>"))
    if not GOLDEN.exists():
        pytest.fail(f"no golden file; write it from the base commit: {GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True))}")
    assert got == json.loads(GOLDEN.read_text())
