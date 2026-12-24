"""The structured recorder is exempt from investigation budgets but isolated from text mode."""
import copy
from collections import defaultdict

import pytest

from shadow import agent_loop, findings


def _response(*content, stop="end_turn", text=None):
    blocks = list(content)
    if text is not None:
        blocks.insert(0, {"text": text})
    return {
        "output": {"message": {"role": "assistant", "content": blocks}},
        "stopReason": stop,
        "usage": {},
    }


def _tool(name=findings.NAME, tool_use_id="t1", **args):
    return {"toolUse": {"toolUseId": tool_use_id, "name": name, "input": args}}


class _Bedrock:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def converse_with_tools(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        return self.responses.pop(0)


class _Recorder:
    records_findings = True

    def __init__(self):
        self.events = []

    def run(self, name, args):
        self.events.append(("run", name, args))
        return "recorded"

    def records(self):
        self.events.append(("records",))
        return [{"id": "C1"}]

    def start_repair(self):
        self.events.append(("repair",))


class _LegacyRunner:
    def __init__(self):
        self.calls = []

    def run(self, name, args):
        self.calls.append((name, args))
        return "legacy"

    def records(self):
        raise AssertionError("legacy runner reached structured finalization")

    def start_repair(self):
        raise AssertionError("legacy runner reached structured repair")


def _run(bedrock, runner, **kwargs):
    caps = kwargs.pop("caps", agent_loop.AgentCaps(max_turns=2))
    return agent_loop.run(
        bedrock_client=bedrock,
        agent_name="investigator",
        system_prompt="system",
        user_prompt="user",
        tool_specs=[findings.SPEC],
        tool_runner=runner,
        caps=caps,
        **kwargs,
    )


def test_record_finding_ignores_every_budget_and_counter():
    runner = _Recorder()
    result = agent_loop.AgentResult(tool_calls=9, tool_output_chars=99)
    caps = agent_loop.AgentCaps(max_tool_calls=0, max_tool_output_chars=0,
                               per_tool_max_calls={findings.NAME: 0})
    out = agent_loop._execute_or_budget(
        findings.NAME, {"id": "c1"}, "investigator", 1, runner, caps,
        result, defaultdict(int, {findings.NAME: 4}),
    )
    assert out == "recorded"
    assert (result.tool_calls, result.tool_output_chars, result.tool_trace) == (9, 99, [])


def test_budget_exemption_requires_the_explicit_runner_capability():
    runner = _LegacyRunner()
    out = agent_loop._execute_or_budget(
        findings.NAME, {}, "investigator", 1, runner,
        agent_loop.AgentCaps(max_tool_calls=0), agent_loop.AgentResult(), defaultdict(int),
    )
    assert out.startswith("BUDGET EXHAUSTED:") and runner.calls == []


def test_commit_phase_executes_record_finding_after_main_turn_budget():
    bedrock = _Bedrock(_response(_tool(id="c1"), stop="tool_use"))
    runner = _Recorder()
    result = _run(bedrock, runner, caps=agent_loop.AgentCaps(max_turns=0),
                  commit_phase_user_prompt="structured commit")
    assert result.commit_phase_ran is True and result.incomplete is None
    assert result.findings == [{"id": "C1"}]
    assert ("run", findings.NAME, {"id": "c1"}) in runner.events
    assert bedrock.calls[0]["messages"] == [{
        "role": "user", "content": [{"text": "user"}, {"text": "structured commit"}],
    }]


def test_record_only_turn_ignores_every_other_tool_and_keeps_history_valid():
    bedrock = _Bedrock(_response(
        _tool("read_file", "read", path="a.py"),
        _tool(findings.NAME, "record", id="c1"),
        stop="tool_use",
    ))
    runner = _Recorder()
    messages = [{"role": "user", "content": [{"text": "u"}]}]
    concluded, finished = agent_loop._record_only_turn(
        bedrock, "investigator", "system", messages, "commit", [findings.SPEC],
        agent_loop.AgentCaps(), agent_loop.AgentResult(), None, runner,
    )
    assert concluded and finished
    assert [e for e in runner.events if e[0] == "run"] == [("run", findings.NAME, {"id": "c1"})]
    results = messages[-1]["content"]
    assert results[0]["toolResult"]["content"][0]["text"] == \
        "IGNORED: only record_finding runs on this turn."
    assert results[1]["toolResult"]["content"][0]["text"] == "recorded"


def test_repair_runs_once_after_end_turn_and_marks_attempts_first():
    bedrock = _Bedrock(
        _response(text="unrecorded prose"),
        _response(_tool(id="c1"), stop="tool_use"),
    )
    runner = _Recorder()
    seen = []
    result = _run(bedrock, runner, repair=lambda text: seen.append(text) or "repair prompt")
    assert seen == ["unrecorded prose"] and result.repair_turns == 1
    assert runner.events.index(("repair",)) < runner.events.index(("run", findings.NAME, {"id": "c1"}))
    assert len(bedrock.calls) == 2 and result.findings == [{"id": "C1"}]


def test_repair_can_follow_a_successful_commit_phase():
    bedrock = _Bedrock(
        _response(text="No confirmed issues found."),
        _response(_tool(id="c1"), stop="tool_use"),
    )
    runner = _Recorder()
    result = _run(bedrock, runner, caps=agent_loop.AgentCaps(max_turns=0),
                  commit_phase_user_prompt="commit", repair=lambda text: "repair")
    assert result.commit_phase_ran and result.repair_turns == 1 and len(bedrock.calls) == 2


def test_repair_is_not_called_for_an_incomplete_run():
    bedrock = _Bedrock(_response(text="cut off", stop="max_tokens"))
    runner = _Recorder()
    result = _run(bedrock, runner, repair=lambda text: (_ for _ in ()).throw(AssertionError()))
    assert result.incomplete == "max_tokens" and result.repair_turns == 0


def test_repair_is_not_called_when_time_expired_after_end_turn(monkeypatch):
    import time
    bedrock = _Bedrock(_response(text="done"))
    runner = _Recorder()
    monkeypatch.setattr(agent_loop, "_out_of_time", lambda deadline: bool(bedrock.calls))
    result = _run(bedrock, runner, pipeline_deadline=time.monotonic() + 100,
                  repair=lambda text: (_ for _ in ()).throw(AssertionError()))
    assert result.repair_turns == 0 and len(bedrock.calls) == 1


def test_legacy_runner_never_reaches_structured_branches_and_request_is_unchanged():
    bedrock = _Bedrock(_response(text="final"))
    runner = _LegacyRunner()
    result = _run(
        bedrock, runner,
        caps=agent_loop.AgentCaps(max_turns=0, max_tokens_per_call=123),
        commit_phase_user_prompt="legacy commit",
        repair=lambda text: (_ for _ in ()).throw(AssertionError("legacy repair called")),
    )
    assert result.text == "final" and result.findings == []
    assert bedrock.calls == [{
        "system_prompt": "system",
        "messages": [{"role": "user", "content": [{"text": "user"}, {"text": "legacy commit"}]}],
        "tool_specs": [findings.SPEC],
        "max_tokens": 123,
        "model_id": None,
        "timeout_seconds": None,
    }]



@pytest.mark.parametrize("stop", ["max_tokens", "content_filtered", None])
def test_a_commit_turn_cut_off_after_a_record_leaves_the_run_incomplete(stop):
    # The turn may have lost the findings it had not recorded yet, so the review must not read as finished.
    bedrock = _Bedrock(_response(_tool("read_file"), stop="tool_use"), _response(_tool(), stop=stop))
    result = agent_loop.run(bedrock, "inv", "s", "u", [], _Recorder(), agent_loop.AgentCaps(max_turns=1),
                            commit_phase_user_prompt="commit", repair=lambda text: "never asked")
    assert result.incomplete == (stop or "missing stopReason") and not result.commit_phase_ran
    assert result.findings == [{"id": "C1"}] and result.repair_turns == 0 and len(bedrock.calls) == 2


@pytest.mark.parametrize("reply, finished", [
    (_response(_tool(), stop="tool_use"), 1), (_response(text="No unrecorded findings."), 1),
    (_response(_tool(), stop="max_tokens"), 0), (None, 0)])
def test_only_a_finished_repair_turn_is_counted(reply, finished):
    result = agent_loop.run(_Bedrock(_response(text="ID: C9"), reply), "inv", "s", "u", [], _Recorder(),
                            agent_loop.AgentCaps(), repair=lambda text: "fix")
    assert result.repair_turns == finished and result.incomplete is None
    assert result.error is None  # the run had finished: a cut-off repair turn must not read as an Investigator failure


@pytest.mark.parametrize("reply", [_response(), _response(_tool("read_file"), stop="tool_use")])
def test_a_commit_turn_that_records_and_says_nothing_leaves_the_run_incomplete(reply):
    result = agent_loop.run(_Bedrock(_response(_tool("read_file"), stop="tool_use"), reply), "inv", "s", "u", [],
                            _Recorder(), agent_loop.AgentCaps(max_turns=1), commit_phase_user_prompt="commit")
    assert result.incomplete and not result.commit_phase_ran
