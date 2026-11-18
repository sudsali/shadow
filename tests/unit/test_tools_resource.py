"""read_file rejects oversized files, and walk-based tools honor a deadline so one call cannot blow pipeline_wall_clock."""
import os
import time

import pytest


@pytest.fixture
def tmp_repo(tmp_path):
    """Tiny repo skeleton with one source file."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "small.py").write_text("hello\nworld\n")
    return str(tmp_path)


def test_read_file_small_succeeds(tmp_repo):
    from shadow.tools import read_file
    out = read_file("src/small.py", 1, -1, tmp_repo)
    assert "hello" in out
    assert "world" in out


def test_read_file_too_large_rejected(tmp_path):
    """A 6MB file is rejected up front to avoid OOM-killing the runner."""
    from shadow.tools import read_file
    big = tmp_path / "big.py"
    big.write_text("x" * (6 * 1024 * 1024))
    out = read_file("big.py", 1, -1, str(tmp_path))
    assert out.startswith("ERROR:")
    assert "too large" in out or "exceeds" in out


def test_read_file_islice_returns_only_requested_range(tmp_path):
    """A mid-file range returns only the requested lines."""
    from shadow.tools import read_file
    f = tmp_path / "many.py"
    f.write_text("\n".join(f"line{i}" for i in range(1, 201)))
    out = read_file("many.py", 50, 55, str(tmp_path))
    assert "line50" in out
    assert "line55" in out
    assert "line49" not in out
    assert "line56" not in out


def test_read_file_start_past_end_errors(tmp_path):
    """A start_line past the end errors rather than returning empty."""
    from shadow.tools import read_file
    f = tmp_path / "small.py"
    f.write_text("a\nb\n")
    out = read_file("small.py", 100, -1, str(tmp_path))
    assert out.startswith("ERROR:")
    assert "exceeds file length" in out


def test_grep_codebase_deadline_returns_partial_or_error(tmp_path):
    """A past deadline makes grep_codebase bail with an error instead of scanning the whole tree."""
    from shadow.tools import grep_codebase
    # The deadline is only checked every 100 files.
    src = tmp_path / "src"
    src.mkdir()
    for i in range(250):
        (src / f"f{i:04d}.py").write_text("bye world\n")
    # No file matches, so only the deadline check can produce output.
    out = grep_codebase(
        pattern="hello", path_glob="", repo_root=str(tmp_path),
        src_dir="src", default_ext=".py", deadline=time.monotonic() - 1,
    )
    assert "exceeded remaining wall-clock budget" in out


def test_grep_codebase_no_deadline_works_normally(tmp_path):
    """deadline=None never bails on its own."""
    from shadow.tools import grep_codebase
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("hello\n")
    out = grep_codebase(
        pattern="hello", path_glob="", repo_root=str(tmp_path),
        src_dir="src", default_ext=".py",
    )
    assert "Found" in out
    assert "a.py" in out


def test_find_callers_deadline_aware(tmp_path):
    """find_callers honors the deadline like grep_codebase."""
    from shadow.tools import find_callers
    src = tmp_path / "src"
    src.mkdir()
    for i in range(250):
        (src / f"f{i:04d}.py").write_text("def Other(): pass\n")
    out = find_callers(
        symbol="Hello", repo_root=str(tmp_path), src_dir="src",
        default_ext=".py", deadline=time.monotonic() - 1,
    )
    assert "exceeded remaining wall-clock budget" in out


def test_find_tests_for_deadline_aware(tmp_path):
    """find_tests_for runs normally with a future deadline."""
    from shadow.tools import find_tests_for
    src = tmp_path / "src"
    src.mkdir()
    (src / "Foo.py").write_text("class Foo: pass\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_Foo.py").write_text("def test_foo(): pass\n")
    out = find_tests_for(
        target="Foo", repo_root=str(tmp_path), src_dir="src",
        default_ext=".py", deadline=time.monotonic() + 60,
    )
    assert "test_Foo.py" in out


def test_tool_runner_threads_deadline(tmp_path):
    """ToolRunner accepts pipeline_deadline and passes it to walk-based tools."""
    from shadow.tools import ToolRunner

    class _Cfg:
        codebase_src_dir = "src"
        codebase_file_ext = ".py"
        codebase_test_dir = ""

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("hello\n")
    runner = ToolRunner(_Cfg(), str(tmp_path), pipeline_deadline=time.monotonic() + 60)
    out = runner.run("grep_codebase", {"pattern": "hello"})
    assert "Found" in out


def test_read_file_5mb_boundary(tmp_path):
    """A file just under the 5MB limit is read."""
    from shadow.tools import read_file
    just_under = tmp_path / "under.py"
    just_under.write_text("x" * (5 * 1024 * 1024 - 100))
    out = read_file("under.py", 1, 1, str(tmp_path))
    assert not out.startswith("ERROR")


@pytest.mark.parametrize("pattern", ["((a+))+$", "(a|aa)+$", "(?:x*)*y", "(ab){2,}"])
def test_grep_codebase_rejects_repeated_groups(tmp_path, pattern):
    from shadow.tools import grep_codebase
    (tmp_path / "src").mkdir()
    out = grep_codebase(pattern=pattern, path_glob="", repo_root=str(tmp_path), src_dir="src", default_ext=".py")
    assert out.startswith("ERROR: repeated groups")


def test_grep_codebase_skips_git_dir(tmp_path):
    from shadow.tools import grep_codebase
    (tmp_path / "src" / ".git").mkdir(parents=True)
    (tmp_path / "src" / ".git" / "leak.py").write_text("hello\n")
    (tmp_path / "src" / "a.py").write_text("hello\n")
    out = grep_codebase(pattern="hello", path_glob="", repo_root=str(tmp_path), src_dir="src", default_ext=".py")
    assert "a.py" in out and ".git" not in out
