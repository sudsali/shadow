"""Regressions for grep ReDoS, find_tests_for/find_callers limits, read_file ranges, symlinks and agent-loop stop reasons."""
import itertools
import signal
import time
import tracemalloc
import types

from shadow import agent_loop, tools
from shadow.tools import TOOL_SPECS, ToolRunner, find_callers, find_tests_for, grep_codebase


class _Cfg:
    codebase_src_dir = "src"
    codebase_file_ext = ".py"
    codebase_test_dir = ""


def _src(tmp_path):
    (tmp_path / "src").mkdir()
    return tmp_path / "src"


def test_catastrophic_grep_pattern_errors_fast(tmp_path):
    # 55 chars: several seconds unarmed, so a disarmed timer fails the test instead of hanging it.
    (_src(tmp_path) / "a.py").write_text("=" * 55 + "\n")
    previous = signal.getsignal(signal.SIGALRM)
    t0 = time.monotonic()
    out = ToolRunner(_Cfg(), str(tmp_path)).run("grep_codebase", {"pattern": ".*.*.*.*.*.*.*Z"})
    assert time.monotonic() - t0 < 5
    assert out.startswith("ERROR: pattern too slow")
    assert signal.getsignal(signal.SIGALRM) is previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_grep_still_matches_after_timer_guard(tmp_path):
    (_src(tmp_path) / "a.py").write_text("x = 1\nhello\n")
    out = grep_codebase("hello", "", str(tmp_path), "src", ".py")
    assert "src/a.py:2:hello" in out


def test_find_tests_for_keeps_convention_file_past_limit(tmp_path):
    _src(tmp_path)
    tests = tmp_path / "tests"
    (tests / "sub").mkdir(parents=True)
    for i in range(25):
        (tests / f"uses_{i}.py").write_text("Foo()\n")
    (tests / "sub" / "test_Foo.py").write_text("def test_it(): pass\n")
    lines = find_tests_for("Foo", str(tmp_path), "src", ".py").splitlines()[1:]
    assert len(lines) == 20
    assert lines[0].strip() == "tests/sub/test_Foo.py"


def _bedrock(*responses):
    class _B:
        calls = 0

        def converse_with_tools(self, **k):
            _B.calls += 1
            return responses[_B.calls - 1]
    return _B()


def _resp(text, stop="end_turn"):
    return {"output": {"message": {"role": "assistant", "content": [{"text": text}]}},
            "stopReason": stop, "usage": {}}


def _run(b, max_turns=2, commit=None):
    return agent_loop.run(bedrock_client=b, agent_name="a", system_prompt="s", user_prompt="u", tool_specs=[],
                          tool_runner=None, caps=agent_loop.AgentCaps(max_turns=max_turns),
                          commit_phase_user_prompt=commit)


def test_commit_phase_none_is_not_marked_ran():
    out = _run(_bedrock(None), max_turns=0, commit="commit")
    assert out.commit_phase_ran is False
    assert out.error


def test_max_tokens_stop_sets_error():
    out = _run(_bedrock(_resp("ID: 1 half a verd", stop="max_tokens")))
    assert (out.error, out.incomplete) == ("max_tokens", "max_tokens")
    assert "half a verd" in out.text


def test_tool_use_stop_without_a_tool_call_is_retried_once():
    sent = []

    class _B:
        def converse_with_tools(self, **k):
            sent.append(len(k["messages"]))
            return [_resp("notes", stop="tool_use"), _resp("findings")][len(sent) - 1]
    out = _run(_B())
    assert (out.error, out.text, sent) == (None, "findings", [1, 1])


def test_second_tool_use_stop_without_a_tool_call_ends_the_run():
    out = _run(_bedrock(_resp("a", stop="tool_use"), _resp("b", stop="tool_use")), max_turns=5)
    assert out.error == "stopReason was tool_use but no toolUse blocks emitted"


def test_tool_use_stop_without_a_tool_call_on_the_last_turn_keeps_its_text():
    out = _run(_bedrock(_resp("verdicts", stop="tool_use")), max_turns=1)
    assert (out.error, out.text, out.max_turns_reached) == (
        "stopReason was tool_use but no toolUse blocks emitted", "verdicts", False)


def test_commit_phase_max_tokens_is_not_marked_ran():
    out = _run(_bedrock(_resp("cut off", stop="max_tokens")), max_turns=0, commit="commit")
    assert out.commit_phase_ran is False
    assert out.error == "max_tokens"


def test_commit_phase_end_turn_is_marked_ran():
    out = _run(_bedrock(_resp("verdicts")), max_turns=0, commit="commit")
    assert out.commit_phase_ran is True
    assert "verdicts" in out.text


def test_read_file_end_before_start_errors(tmp_path):
    (tmp_path / "a.py").write_text("x\n" * 60)
    out = ToolRunner(_Cfg(), str(tmp_path)).run("read_file", {"path": "a.py", "start_line": 50, "end_line": 10})
    assert out == "ERROR: end_line 10 is before start_line 50"


def test_find_callers_marks_deadline_truncation(tmp_path):
    src = _src(tmp_path)
    for i in range(150):
        (src / f"f{i:04d}.py").write_text("Foo()\n")
    out = find_callers("Foo", str(tmp_path), "src", ".py", deadline=time.monotonic() - 1)
    assert out.splitlines()[0].endswith(" (deadline-truncated):")


def test_find_callers_output_and_more_lines_count(tmp_path):
    src = _src(tmp_path)
    (src / "few.py").write_text("x\nFoo()\n")
    (src / "many.py").write_text("Foo\n" * 12)
    out = find_callers("Foo", str(tmp_path), "src", ".py")
    assert out.splitlines() == [
        "Files referencing 'Foo' (2 of 2 by count):",
        "  src/many.py (12 references)",
        "    line 1: Foo", "    line 2: Foo", "    line 3: Foo", "    line 4: Foo", "    line 5: Foo",
        "    ... [7 more lines in this file]",
        "  src/few.py (1 reference)",
        "    line 2: Foo()",
    ]


def test_find_callers_memory_bounded_on_many_matches(tmp_path):
    (_src(tmp_path) / "big.py").write_text("Foo\n" * 200_000)
    tracemalloc.start()
    try:
        out = find_callers("Foo", str(tmp_path), "src", ".py")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert "199995 more lines" in out
    assert peak < 2 * 1024 * 1024


def test_walkers_skip_files_over_read_cap(tmp_path):
    src = _src(tmp_path)
    (src / "huge.py").write_text("Foo\n" + "x" * (6 * 1024 * 1024))
    (src / "ok.py").write_text("Foo\n")
    assert "huge.py" not in find_callers("Foo", str(tmp_path), "src", ".py")
    assert "huge.py" not in grep_codebase("Foo", "", str(tmp_path), "src", ".py")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "huge.py").write_text("Foo()\n" + "x" * (6 * 1024 * 1024))
    assert "huge.py" not in find_tests_for("Foo", str(tmp_path), "src", ".py")


def test_grep_call_budget_spans_files(tmp_path, monkeypatch):
    src = _src(tmp_path)
    for i in range(5):
        (src / f"f{i}.py").write_text("Foo\n")
    ticks = itertools.count(step=10.0)
    # Each monotonic() read advances 10s, so the 30s call budget runs out after a few files.
    monkeypatch.setattr(tools, "time", types.SimpleNamespace(monotonic=lambda: next(ticks), time=time.time))
    assert grep_codebase("Foo", "", str(tmp_path), "src", ".py").startswith("ERROR: pattern too slow")


def test_read_file_spec_says_base_branch():
    desc = next(s["toolSpec"]["description"] for s in TOOL_SPECS if s["toolSpec"]["name"] == "read_file")
    assert "base branch" in desc.lower() and "PR head SHA" not in desc


def test_symlink_outside_repo_never_leaks(tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET_MARKER_123 = 1\n")
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "ok.py").write_text("x = 1\n")
    (repo / "src" / "leak.py").symlink_to(outside)
    runner = ToolRunner(_Cfg(), str(repo))
    outs = [
        runner.run("read_file", {"path": "src/leak.py"}),
        runner.run("grep_codebase", {"pattern": "SECRET_MARKER_123"}),
        runner.run("grep_codebase", {"pattern": "SECRET_MARKER_123", "path_glob": "src/leak.py"}),
        runner.run("find_callers", {"symbol": "SECRET_MARKER_123"}),
    ]
    for out in outs:
        assert "SECRET_MARKER_123 = 1" not in out


def test_empty_extension_still_skips_binary_files(tmp_path):
    # With no file_ext every file is a candidate; binaries must not be regex-scanned as text.
    src = _src(tmp_path)
    (src / "image.bin").write_bytes(b"Foo\x00\x01\x02 binary")
    (src / "notes.txt").write_text("Foo in text\n")
    for out in (grep_codebase("Foo", "", str(tmp_path), "src", ""), find_callers("Foo", str(tmp_path), "src", "")):
        assert "notes.txt" in out and "image.bin" not in out


# The tool-call log line is public in Actions logs, so it redacts like the trace artifact.

def test_tool_call_log_redacts_secret_shaped_args():
    from shadow.agent_loop import _summarize_args
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    for args in ({"pattern": key, "path_glob": ".py"}, {"pattern": [key]}, [key]):
        assert key[:12] not in _summarize_args(args)
    assert _summarize_args({"pattern": key, "path_glob": ".py"}).endswith("path_glob='.py'")


def test_tool_call_log_redacts_model_written_keys_and_caps_every_part():
    from shadow.agent_loop import _summarize_args
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    out = _summarize_args({key: "benign", "n": list(range(500))})
    assert key[:12] not in out and "n=" in out and len(out.split("n=")[1]) <= 60
    assert len(_summarize_args({f"k{i}": "v" * 60 for i in range(20)})) == 300


def test_tool_call_log_redacts_a_model_written_tool_name(caplog):
    import collections
    import logging
    from types import SimpleNamespace
    from shadow import agent_loop
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    runner = SimpleNamespace(run=lambda name, args: "ok")
    with caplog.at_level(logging.INFO, logger="shadow"):
        agent_loop._execute_or_budget(key, {"pattern": "x"}, "critic", 1, runner, agent_loop.AgentCaps(),
                                      agent_loop.AgentResult(), collections.Counter())
    assert caplog.records and key[:12] not in caplog.text


def test_tool_call_log_keeps_model_written_names_and_keys_on_one_line(caplog):
    import collections
    import logging
    from types import SimpleNamespace
    from shadow import agent_loop
    forged = "read_file\n::error::forged-by-model"
    with caplog.at_level(logging.INFO, logger="shadow"):
        agent_loop._execute_or_budget(forged, {forged: forged}, "critic", 1, SimpleNamespace(run=lambda n, a: "ok"),
                                      agent_loop.AgentCaps(), agent_loop.AgentResult(), collections.Counter())
    lines = [line for r in caplog.records for line in r.getMessage().splitlines()]
    assert len(lines) == len(caplog.records) == 1 and "::error::" not in lines[0].split(" ", 2)[0]
    assert not any(line.lstrip().startswith("::") for line in lines)


def test_the_budget_log_redacts_the_tool_name(caplog):
    import collections
    import logging
    from shadow import agent_loop
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    caps = agent_loop.AgentCaps(per_tool_max_calls={key: 0})
    with caplog.at_level(logging.INFO, logger="shadow"):
        agent_loop._execute_or_budget(key, {}, "critic", 1, None, caps, agent_loop.AgentResult(), collections.Counter())
    assert caplog.records and key[:12] not in caplog.text


def test_tool_call_log_redacts_a_secret_past_the_truncation_point():
    from shadow.agent_loop import _summarize_args
    assert "[redacted]" in _summarize_args({"pattern": "x" * 70 + " AKIA" + "IOSFODNN7EXAMPLE"})


def test_tool_call_log_keeps_clean_args():
    from shadow.agent_loop import _summarize_args
    assert _summarize_args({"path": "src/foo.py", "start_line": 3}) == "path='src/foo.py', start_line=3"


def test_content_filtered_stop_sets_error():
    out = _run(_bedrock(_resp("I can't help with that", stop="content_filtered")))
    assert (out.error, out.incomplete) == ("content_filtered", "content_filtered")


def test_commit_phase_content_filtered_is_not_marked_ran():
    out = _run(_bedrock(_resp("I can't help", stop="content_filtered")), max_turns=0, commit="commit")
    assert out.commit_phase_ran is False
    assert out.error == "content_filtered"


def test_commit_phase_tool_use_stop_is_not_marked_ran():
    out = _run(_bedrock(_resp("partial verdicts", stop="tool_use")), max_turns=0, commit="commit")
    assert out.commit_phase_ran is False
    assert out.incomplete == "tool_use"


def test_finished_commit_phase_is_not_incomplete():
    out = _run(_bedrock(_resp("verdicts")), max_turns=0, commit="commit")
    assert out.error and out.incomplete is None


def test_a_reply_without_a_stop_reason_is_incomplete():
    out = _run(_bedrock({"output": {"message": {"role": "assistant", "content": [{"text": "x"}]}}, "usage": {}}))
    assert out.incomplete == "missing stopReason"


def test_a_normal_end_turn_is_complete():
    out = _run(_bedrock(_resp("ID: 1 fine")))
    assert (out.error, out.incomplete) == (None, None)
