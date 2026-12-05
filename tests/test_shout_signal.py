"""Loud-voice moments (shouts) as a hint for the moment picker."""
import math
import struct
import wave

from silentshorts.selection import shout_signal as ss

TALK = -30.0


def _talking(n):
    """A speaker talking through every second of an ``n``-second source."""
    return [{"word": "w", "start": s + 0.1, "end": s + 0.9} for s in range(n)]


def _levels(n, loud=(), level=TALK, loud_level=TALK + 15):
    return [loud_level if s in loud else level for s in range(n)]


def test_rms_reads_each_second_and_tracks_loudness(tmp_path):
    path = tmp_path / "a.wav"
    rate, amps = 8000, [1000, 1000, 10000, 10000, 0]
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        for a in amps:
            frames = (a if i % 2 else -a for i in range(rate))  # square wave, RMS == a
            w.writeframes(b"".join(struct.pack("<hh", v, v) for v in frames))
        w.writeframes(struct.pack("<hh", 30000, 30000) * (rate // 2))  # half a second
    levels = ss.rms_db_per_second(path)
    assert len(levels) == 5  # the trailing half second is not a second
    assert abs(levels[0] - 20 * math.log10(1000 / 32768)) < 0.01
    assert abs((levels[2] - levels[0]) - 20.0) < 0.01
    assert levels[4] == ss.SILENCE_DB  # silence is a finite floor, not -inf


def test_held_shout_over_own_talking_level_fires():
    shouts = ss.detect_shouts(_levels(300, loud=(200, 201, 202)), _talking(300))
    assert shouts == [{"start": 200.0, "end": 203.0, "over_db": 15.0}]


def test_single_loud_second_never_fires():
    assert ss.detect_shouts(_levels(300, loud=(200,)), _talking(300)) == []


def test_loud_game_sound_with_nobody_talking_never_fires():
    words = [w for w in _talking(300) if not 195 <= w["start"] < 210]
    assert ss.detect_shouts(_levels(300, loud=range(200, 206), loud_level=0.0), words) == []


def test_baseline_is_the_speakers_own_level_not_the_silence_between():
    # Talk at -30 on even seconds, near silence on odd ones: a median over
    # every second would sit far lower and call ordinary +10 dB speech a shout.
    words = [w for w in _talking(300) if int(w["start"]) % 2 == 0 or int(w["start"]) in (201, 203)]
    levels = [TALK if s % 2 == 0 else -80.0 for s in range(300)]
    levels[200:204] = [TALK + 10] * 4
    assert ss.detect_shouts(levels, words) == []
    levels[200:204] = [TALK + 14] * 4
    assert [(s["start"], s["end"]) for s in ss.detect_shouts(levels, words)] == [(200.0, 204.0)]


def test_no_baseline_yet_means_no_shout():
    assert ss.detect_shouts(_levels(60, loud=(2, 3, 4)), _talking(60)) == []


def test_threshold_is_env_tunable(monkeypatch):
    levels, words = _levels(300, loud=(200, 201)), _talking(300)
    monkeypatch.setenv("SHOUT_DB_OVER", "20")
    assert ss.detect_shouts(levels, words) == []
    monkeypatch.setenv("SHOUT_DB_OVER", "junk")
    assert ss.shout_db_over() == 13.0
    assert len(ss.detect_shouts(levels, words)) == 1
    assert ss.detect_shouts(levels, words, db_over=16) == []


def test_window_scores_credit_the_windows_holding_the_shout():
    windows = [{"id": "a", "start": 0, "end": 90}, {"id": "b", "start": 60, "end": 150},
               {"id": "c", "start": 150, "end": 240}]
    shouts = [{"start": 100, "end": 102, "over_db": 13.0}, {"start": 70, "end": 72, "over_db": 40.0}]
    scores = ss.window_scores(windows, shouts)
    assert scores == {"a": 1.0, "b": 1.0}  # loudest shout in the window wins, capped at 1
    assert ss.window_scores(windows, shouts[:1]) == {"b": 0.5}
    assert ss.window_scores(windows, []) == {}


def test_weight_is_small_and_clamped(monkeypatch):
    assert 0 < ss.shout_weight() <= 0.2
    monkeypatch.setenv("SHOUT_WEIGHT", "5")
    assert ss.shout_weight() == 1.0
    monkeypatch.setenv("SHOUT_WEIGHT", "x")
    assert ss.shout_weight() == 0.1
