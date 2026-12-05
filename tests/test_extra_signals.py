import pytest

from silentshorts.selection import extra_signals as ex


def _scored():
    return [{"id": "a", "score": 80}, {"id": "b", "score": 70}, {"id": "c", "score": 60}]


def test_no_extra_keeps_plain_score_order():
    assert [s["id"] for s in ex.rank(_scored(), {}, 3, {})] == ["a", "b", "c"]


def test_boost_can_lift_a_window_but_never_demotes_others():
    out = ex.rank(_scored(), {}, 3, {"b": 0.2})
    assert [s["id"] for s in out] == ["b", "a", "c"]
    # a window without a signal keeps its place relative to other unboosted ones
    assert [s["id"] for s in out if s["id"] != "b"] == ["a", "c"]


def test_window_extra_weights_both_signals(monkeypatch):
    monkeypatch.setenv("SHOUT_WEIGHT", "0.1")
    monkeypatch.setenv("CHAT_WEIGHT", "0.2")
    windows = [{"id": "w1", "start": 0, "end": 60}, {"id": "w2", "start": 60, "end": 120}]
    shouts = [{"start": 10, "end": 14, "over_db": 26}]
    chat = [{"start": 70, "end": 80, "score": 0.5, "triggers": 1}]
    got = ex.window_extra(windows, shouts, chat)
    assert got["w1"] == pytest.approx(0.1)
    assert got["w2"] == pytest.approx(0.1)


def test_disabled_or_missing_chat_yields_nothing(monkeypatch):
    monkeypatch.setenv("DISABLED_FEATURES", "chat_signal")
    assert ex.start_chat_fetch("https://youtu.be/x", "/tmp") is None
    assert ex.chat_moments(None) == []


def test_disabled_shout_yields_no_shouts(monkeypatch):
    monkeypatch.setenv("DISABLED_FEATURES", "shout_signal")
    assert ex.shouts_from_media("/nonexistent.mp4", []) == []


def test_shout_failure_is_swallowed():
    assert ex.shouts_from_media("/nonexistent.mp4", []) == []
