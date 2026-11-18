"""_canonicalize_path returns "" for any Reporter-emitted path that escapes the repo root, so the finding is dropped."""
import pytest

from shadow.main import _canonicalize_path


@pytest.mark.parametrize("evil,expected", [
    ("/etc/passwd", ""),
    ("../../etc/shadow", ""),
    ("../foo", ""),
    ("subdir/../escape", ""),
    ("C:\\Windows", ""),
    ("a/./b", "a/b"),
    ("./foo", "foo"),
    ("a/b", "a/b"),
    ("", ""),
    ("a\\b", "a/b"),
])
def test_canonicalize_path(evil, expected):
    assert _canonicalize_path(evil) == expected


def test_none_returns_empty():
    assert _canonicalize_path(None) == ""


def test_int_returns_empty():
    assert _canonicalize_path(123) == ""


def test_null_byte_rejected():
    """An embedded NUL is rejected, since the syscall truncates there and would open a different path."""
    assert _canonicalize_path("safe.py\x00/etc/passwd") == ""


def test_dict_returns_empty():
    """A malformed `file: {nested: ...}` returns "" instead of crashing."""
    assert _canonicalize_path({"path": "x"}) == ""


def test_list_returns_empty():
    assert _canonicalize_path(["x", "y"]) == ""


def test_bool_returns_empty():
    """True and False return ""."""
    assert _canonicalize_path(True) == ""
    assert _canonicalize_path(False) == ""


def test_double_dot_alone_rejected():
    assert _canonicalize_path("..") == ""


def test_dot_alone_returns_empty():
    """`.` names no file."""
    assert _canonicalize_path(".") == ""


def test_nested_traversal_rejected():
    """normpath collapses `a/b/../../../../etc/passwd` to an escaping path, which is rejected."""
    assert _canonicalize_path("a/b/../../../../etc/passwd") == ""


def test_safe_nested_path_passes():
    """Legitimate deep paths are not dropped."""
    assert _canonicalize_path("src/scripts/shadow/main.py") == "src/scripts/shadow/main.py"
