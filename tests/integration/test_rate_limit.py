"""Config for the per-item hourly rate limit (max_runs_per_hour) and the pre-flight diff/file caps."""
import tempfile
from pathlib import Path

import pytest


REQUIRED_ENV = {
    "GITHUB_TOKEN": "fake-token",
    "EVENT_TYPE": "pull_request_target",
    "ISSUE_NUMBER": "42",
    "GITHUB_REPOSITORY": "owner/repo",
    "BOT_REQUIRE_GUARDRAIL": "false",
}


def _set_required_env(monkeypatch):
    for k, v in REQUIRED_ENV.items():
        monkeypatch.setenv(k, v)


def _clear_rate_env(monkeypatch):
    """Strip rate-limit and pre-flight-cap env vars so earlier tests cannot leak through autouse fixture ordering."""
    for v in (
        "BOT_MAX_RUNS_PER_HOUR",
        "BOT_MAX_DIFF_FOR_REVIEW_CHARS",
        "BOT_MAX_FILES_FOR_REVIEW",
    ):
        monkeypatch.delenv(v, raising=False)


# Per-(repo, item) hourly rate limit


def test_rate_limit_default_20(monkeypatch):
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        from shadow.config import Config
        cfg = Config()
        assert cfg.max_runs_per_hour == 20


def test_rate_limit_yaml_override(monkeypatch):
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, ".shadow.yml").write_text(
            "bot:\n  max_runs_per_hour: 5\n"
        )
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        from shadow.config import Config
        assert Config().max_runs_per_hour == 5


def test_rate_limit_env_beats_yaml(monkeypatch):
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, ".shadow.yml").write_text(
            "bot:\n  max_runs_per_hour: 5\n"
        )
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        monkeypatch.setenv("BOT_MAX_RUNS_PER_HOUR", "3")
        from shadow.config import Config
        assert Config().max_runs_per_hour == 3


def test_rate_limit_garbage_yaml_falls_back(monkeypatch):
    """A non-int yaml value falls back to the default instead of disabling the cap or crashing Config()."""
    _set_required_env(monkeypatch)
    for garbage in ("not-a-number", "true"):
        _clear_rate_env(monkeypatch)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".shadow.yml").write_text(
                f"bot:\n  max_runs_per_hour: {garbage}\n"
            )
            monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
            from shadow.config import Config
            assert Config().max_runs_per_hour == 20, f"failed for: {garbage!r}"


def test_rate_limit_zero_disables(monkeypatch):
    """0 is accepted as 'no rate limit'."""
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, ".shadow.yml").write_text(
            "bot:\n  max_runs_per_hour: 0\n"
        )
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        from shadow.config import Config
        assert Config().max_runs_per_hour == 0


# Pre-flight diff / file-count cap


def test_max_diff_for_review_default(monkeypatch):
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        from shadow.config import Config
        cfg = Config()
        assert cfg.max_diff_for_review == 100_000


def test_max_diff_for_review_env_override(monkeypatch):
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    monkeypatch.setenv("BOT_MAX_DIFF_FOR_REVIEW_CHARS", "50000")
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        from shadow.config import Config
        cfg = Config()
        assert cfg.max_diff_for_review == 50000


def test_max_files_for_review_default(monkeypatch):
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        from shadow.config import Config
        cfg = Config()
        assert cfg.max_files_for_review == 50


def test_max_files_for_review_env_override(monkeypatch):
    _set_required_env(monkeypatch)
    _clear_rate_env(monkeypatch)
    monkeypatch.setenv("BOT_MAX_FILES_FOR_REVIEW", "10")
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("SHADOW_REPO_ROOT", tmp)
        from shadow.config import Config
        cfg = Config()
        assert cfg.max_files_for_review == 10


@pytest.fixture(autouse=True)
def _reload_config():
    """Config reads env at import-time; force fresh load per test."""
    import importlib
    import shadow.config  # noqa: F401
    importlib.reload(__import__("shadow.config", fromlist=["Config"]))
    yield
