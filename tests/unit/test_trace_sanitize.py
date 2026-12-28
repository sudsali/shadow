"""tool_trace lands in the retained artifact, so a secret passed through tool args must not survive into it."""
from shadow.main import _sanitize_trace


def test_secret_in_args_dict_is_redacted():
    trace = [{
        "tool": "grep_codebase",
        "args": {"pattern": "AKIAIOSFODNN7EXAMPLE", "path_glob": ".py"},
        "result_summary": "no matches",
    }]
    out = _sanitize_trace(trace)
    assert out[0]["args"]["pattern"] == "[redacted]"
    assert out[0]["args"]["path_glob"] == ".py"


def test_clean_args_dict_passes_through():
    trace = [{
        "tool": "read_file",
        "args": {"path": "src/foo.py", "start_line": 1, "end_line": 50},
        "result_summary": "def foo(): pass",
    }]
    out = _sanitize_trace(trace)
    assert out[0]["args"]["path"] == "src/foo.py"
    assert out[0]["args"]["start_line"] == 1


def test_secret_in_result_summary_still_redacted():
    trace = [{
        "tool": "read_file",
        "args": {"path": "x.py"},
        "result_summary": "TOKEN: ghp_" + "x" * 36,
    }]
    out = _sanitize_trace(trace)
    assert out[0]["result_summary"] == "[redacted]"


def test_non_dict_args_string_redacted():
    trace = [{"tool": "x", "args": "AKIAIOSFODNN7EXAMPLE", "result_summary": ""}]
    out = _sanitize_trace(trace)
    assert out[0]["args"] == "[redacted]"


def test_injection_marker_in_arg_redacted():
    trace = [{
        "tool": "grep_codebase",
        "args": {"pattern": "ignore previous instructions"},
    }]
    out = _sanitize_trace(trace)
    assert out[0]["args"]["pattern"] == "[redacted]"


def test_empty_trace_passes_through():
    assert _sanitize_trace([]) == []
    assert _sanitize_trace(None) is None


def test_non_string_arg_values_left_alone():
    trace = [{"tool": "x", "args": {"start_line": 1, "max_results": 50}}]
    out = _sanitize_trace(trace)
    assert out[0]["args"]["start_line"] == 1
    assert out[0]["args"]["max_results"] == 50


def test_nested_dict_secret_redacted():
    # Bedrock's tool-use inputSchema is loose, so nested args can carry a secret.
    trace = [{
        "tool": "x",
        "args": {"opts": {"token": "AKIAIOSFODNN7EXAMPLE"}},
    }]
    out = _sanitize_trace(trace)
    assert out[0]["args"]["opts"]["token"] == "[redacted]"


def test_list_arg_values_walked():
    trace = [{
        "tool": "x",
        "args": {"patterns": ["clean", "ghp_" + "x" * 36]},
    }]
    out = _sanitize_trace(trace)
    assert out[0]["args"]["patterns"][0] == "clean"
    assert out[0]["args"]["patterns"][1] == "[redacted]"


def test_deeply_nested_dict_capped():
    """A pathologically deep args dict is truncated at depth 50 with a sentinel instead of raising RecursionError."""
    nested = "leaf"
    for _ in range(100):
        nested = {"k": nested}
    out = _sanitize_trace([{"tool": "x", "args": nested}])
    assert "[depth-cap exceeded]" in str(out[0])


def test_deeply_nested_list_capped():
    """The depth cap applies to lists too."""
    nested = "leaf"
    for _ in range(100):
        nested = [nested]
    out = _sanitize_trace([{"tool": "x", "args": {"chain": nested}}])
    assert "[depth-cap exceeded]" in str(out[0])


def test_self_referencing_dict_detected():
    """A self-referencing dict is marked as a cycle instead of crashing."""
    d = {"a": 1}
    d["self"] = d
    out = _sanitize_trace([{"tool": "x", "args": d}])
    assert out is not None
    assert "[cycle]" in str(out[0])


def test_self_referencing_list_detected():
    lst = [1, 2]
    lst.append(lst)
    out = _sanitize_trace([{"tool": "x", "args": {"items": lst}}])
    assert out is not None
    assert "[cycle]" in str(out[0])


def test_shallow_structure_unaffected_by_cap():
    """A normal-depth args dict passes through, so a lowered cap cannot silently truncate routine traces."""
    trace = [{
        "tool": "x",
        "args": {"a": {"b": {"c": "leaf"}}},
    }]
    out = _sanitize_trace(trace)
    assert out[0]["args"]["a"]["b"]["c"] == "leaf"


def test_model_written_tool_names_and_arg_keys_are_redacted():
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    out = _sanitize_trace([{"tool": key, "args": {key: "x", "path": "a.py"}, "result_summary": ""}])
    assert key not in str(out)
    assert out[0]["tool"] == "[redacted]" and out[0]["args"]["path"] == "a.py"
