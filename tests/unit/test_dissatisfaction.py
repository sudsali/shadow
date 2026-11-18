"""_user_dissatisfied escalates only on full phrases about the bot, not loose substrings in ordinary prose."""
from shadow.main import _DISSATISFACTION_SIGNALS, _user_dissatisfied


class _FakeCfg:
    def __init__(self, bot_actor="github-actions[bot]"):
        self.bot_actor = bot_actor


def _user(body):
    return {"user": {"login": "alice"}, "body": body}


def _bot(body, login="github-actions[bot]"):
    return {"user": {"login": login}, "body": body}


def test_legitimate_thank_you_not_dissatisfaction():
    """'thanks, maintainer team!' is a friendly close-out, not an escalation request."""
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("here's the fix"),
        _user("thanks, maintainer team!"),
    ]
    assert _user_dissatisfied(comments, cfg) is False


def test_legitimate_bug_report_not_dissatisfaction():
    """A bug report about the codebase is not dissatisfaction with the bot."""
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("can you reproduce?"),
        _user("this code doesn't work because foo is null"),
    ]
    assert _user_dissatisfied(comments, cfg) is False


def test_legitimate_status_update_not_dissatisfaction():
    """A status report is not escalation intent."""
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("try this"),
        _user("still broken on macos but fixed on linux"),
    ]
    assert _user_dissatisfied(comments, cfg) is False


def test_explicit_dissatisfaction_caught_this_is_wrong():
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("here's the fix"),
        _user("this is wrong"),
    ]
    assert _user_dissatisfied(comments, cfg) is True


def test_explicit_dissatisfaction_caught_not_helpful():
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("here's the fix"),
        _user("not helpful"),
    ]
    assert _user_dissatisfied(comments, cfg) is True


def test_explicit_dissatisfaction_caught_speak_to_a_human():
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("here's the fix"),
        _user("please speak to a human"),
    ]
    assert _user_dissatisfied(comments, cfg) is True


def test_empty_comments_returns_false():
    cfg = _FakeCfg()
    assert _user_dissatisfied([], cfg) is False


def test_bot_self_reply_not_dissatisfaction():
    """A bot-authored last comment never escalates, even when it quotes a dissatisfaction phrase."""
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("user wrote 'this is wrong' — clarifying"),
    ]
    assert _user_dissatisfied(comments, cfg) is False


def test_bot_self_reply_with_custom_actor_not_dissatisfaction():
    """The bot-author exemption follows a custom bot_actor."""
    cfg = _FakeCfg(bot_actor="shadow-bot[bot]")
    comments = [
        _user("got an issue"),
        _bot("this is wrong", login="shadow-bot[bot]"),
    ]
    assert _user_dissatisfied(comments, cfg) is False


def test_dissatisfaction_signals_are_phrase_anchored():
    """Every signal is a multi-word phrase, never a single common word."""
    for token in _DISSATISFACTION_SIGNALS:
        assert " " in token, f"single-word token {token!r} risks substring false-positives"
        assert token != "maintainer"
        assert token != "doesn't work"
        assert token != "still broken"


def test_case_insensitive_match():
    """Matching is case-insensitive."""
    cfg = _FakeCfg()
    comments = [
        _user("got an issue"),
        _bot("fix"),
        _user("This Is Wrong"),
    ]
    assert _user_dissatisfied(comments, cfg) is True
