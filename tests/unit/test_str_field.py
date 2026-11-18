"""_str_field coerces any non-string model-emitted value to "", since passing it through would crash the pipeline before an artifact is written."""
from shadow.main import _str_field


def test_str_passthrough():
    assert _str_field("hi") == "hi"


def test_empty_str_passthrough():
    """An empty string is returned unchanged."""
    assert _str_field("") == ""


def test_bool_returns_empty():
    """A refactor adding `int` coercion must not start emitting "True"/"False" into review bodies."""
    assert _str_field(True) == ""
    assert _str_field(False) == ""


def test_int_returns_empty():
    assert _str_field(42) == ""


def test_zero_returns_empty():
    """0 is falsy but still returns "", not None or 0."""
    assert _str_field(0) == ""


def test_none_returns_empty():
    assert _str_field(None) == ""


def test_list_returns_empty():
    assert _str_field([1, 2, 3]) == ""


def test_dict_returns_empty():
    assert _str_field({"a": 1}) == ""


def test_float_returns_empty():
    assert _str_field(3.14) == ""


def test_multiline_str_passthrough():
    """Newlines and control chars are not scrubbed here; only the type contract is enforced."""
    assert _str_field("a\nb\tc") == "a\nb\tc"
