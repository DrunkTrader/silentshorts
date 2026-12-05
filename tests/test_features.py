import pytest

from silentshorts import features


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("DISABLED_FEATURES", "ENABLED_FEATURES", "AUTOPILOT_DISABLED",
              "DISABLE_YOUTUBE_URL", "LIFECYCLE_EMAILS_DISABLED"):
        monkeypatch.delenv(k, raising=False)
    for n in features.OPTIONAL:
        monkeypatch.delenv("FEATURE_" + n.upper(), raising=False)


def test_defaults():
    assert features.enabled("shout_signal")
    assert not features.enabled("live_obs")


def test_core_cannot_be_disabled(monkeypatch):
    monkeypatch.setenv("DISABLED_FEATURES", "transcribe,select")
    assert features.enabled("transcribe") and features.enabled("select")


def test_lists_and_per_feature_override(monkeypatch):
    monkeypatch.setenv("DISABLED_FEATURES", "shout_signal, chat_signal")
    monkeypatch.setenv("ENABLED_FEATURES", "live_obs")
    monkeypatch.setenv("FEATURE_CHAT_SIGNAL", "1")
    assert not features.enabled("shout_signal")
    assert features.enabled("chat_signal")
    assert features.enabled("live_obs")


def test_legacy_switch_still_works(monkeypatch):
    monkeypatch.setenv("DISABLE_YOUTUBE_URL", "true")
    assert not features.enabled("youtube_url")


def test_run_skips_and_swallows(monkeypatch):
    assert features.run("shout_signal", lambda: 7) == 7
    monkeypatch.setenv("DISABLED_FEATURES", "shout_signal")
    assert features.run("shout_signal", lambda: 7, default=-1) == -1
    monkeypatch.delenv("DISABLED_FEATURES")

    def boom():
        raise RuntimeError("x")
    assert features.run("shout_signal", boom, default=-1) == -1


def test_unknown_feature_raises():
    with pytest.raises(KeyError):
        features.enabled("nope")
