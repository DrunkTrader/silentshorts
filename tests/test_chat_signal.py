"""YouTube live-chat replay spikes as a hint for the moment picker."""
import json
import os
import sys
import types

import pytest

from silentshorts.selection import chat_signal as cs

URL = "https://www.youtube.com/watch?v=abcdefghijk"


def _chat(seconds=900, per_bucket=2, extra=None):
    """``per_bucket`` messages in every 10 s bucket, plus ``extra``: {bucket_start: [texts]}."""
    msgs = [{"t_seconds": b + i, "text": "hi"} for b in range(0, seconds, 10) for i in range(per_bucket)]
    for start, texts in (extra or {}).items():
        msgs += [{"t_seconds": start + 0.5, "text": t} for t in texts]
    return msgs


def test_volume_spike_places_the_moment_before_the_reaction():
    moments = cs.detect_chat_moments(_chat(extra={600: ["!"] * 8}))
    assert moments == [{"start": 588.0, "end": 598.0, "score": 0.5, "triggers": 1}]


def test_spike_needs_the_ratio_and_five_messages():
    assert cs.detect_chat_moments(_chat(per_bucket=1, extra={600: ["!"] * 3})) == []  # 4 messages
    assert cs.detect_chat_moments(_chat(per_bucket=4, extra={600: ["!"] * 5})) == []  # 9 < 2.5 x 4
    assert len(cs.detect_chat_moments(_chat(per_bucket=4, extra={600: ["!"] * 6}))) == 1


def test_a_quiet_chat_still_needs_five_messages():
    msgs = [{"t_seconds": 600 + i, "text": "wow"} for i in range(5)]
    assert len(cs.detect_chat_moments(msgs)) == 1
    assert cs.detect_chat_moments(msgs[:4]) == []


def test_first_five_minutes_never_fire():
    assert cs.detect_chat_moments(_chat(extra={290: ["!"] * 20, 100: ["lol"] * 20})) == []


def test_hype_words_fire_without_a_volume_spike():
    # 6 a bucket: a spike needs 15. 4 hype of 12 is a third.
    base = _chat(per_bucket=6)
    hype = ["LOL", "clip it", "omg", "\U0001F602"] + ["hi"] * 2
    moments = cs.detect_chat_moments(base + [{"t_seconds": 605, "text": t} for t in hype])
    assert [(m["start"], m["triggers"]) for m in moments] == [(588.0, 1)]
    # under a third, or words that only contain the letters, do not count
    assert cs.detect_chat_moments(base + [{"t_seconds": 605, "text": t} for t in hype + ["hi"]]) == []
    fake = ["lollipop", "eclipse", "omgosh", "\U0001F602"] + ["hi"] * 2
    assert cs.detect_chat_moments(base + [{"t_seconds": 605, "text": t} for t in fake]) == []


def test_close_triggers_merge_into_one_stronger_moment():
    merged = cs.detect_chat_moments(_chat(extra={600: ["!"] * 8, 630: ["!"] * 8}))
    assert merged == [{"start": 588.0, "end": 628.0, "score": 0.75, "triggers": 2}]
    apart = cs.detect_chat_moments(_chat(extra={600: ["!"] * 8, 650: ["!"] * 8}))
    assert [m["score"] for m in apart] == [0.5, 0.5]
    both = cs.detect_chat_moments(_chat(extra={600: ["lol"] * 20}))  # spike AND hype
    assert both[0]["triggers"] == 2 and both[0]["score"] > 0.5


def test_delay_is_env_tunable_and_clamped(monkeypatch):
    monkeypatch.setenv("CHAT_DELAY_SECONDS", "30")
    assert cs.detect_chat_moments(_chat(extra={600: ["!"] * 8}))[0]["start"] == 570.0
    assert cs.detect_chat_moments(_chat(extra={600: ["!"] * 8}), delay=900)[0]["start"] == 0.0


def test_bad_messages_are_skipped():
    assert cs.detect_chat_moments([None, {"text": "x"}, {"t_seconds": "nan?"}, {"t_seconds": -5},
                                   {"t_seconds": float("nan")}, {"t_seconds": float("inf")}]) == []
    assert cs.detect_chat_moments([]) == []


def test_window_scores_credit_the_window_holding_the_moment():
    windows = [{"id": "a", "start": 0, "end": 90}, {"id": "b", "start": 560, "end": 650},
               {"id": "c", "start": 595, "end": 680}]
    moments = [{"start": 588.0, "end": 598.0, "score": 0.5}, {"start": 600.0, "end": 640.0, "score": 0.75}]
    assert cs.window_scores(windows, moments) == {"b": 0.75, "c": 0.75}
    assert cs.window_scores(windows, moments[:1]) == {"b": 0.5}
    assert cs.window_scores(windows, []) == {}
    assert 0 < cs.chat_weight() <= 0.2


def _replay_line(ms, *items):
    return json.dumps({"replayChatItemAction": {"videoOffsetTimeMsec": str(ms), "actions": [
        {"addChatItemAction": {"item": it}} for it in items]}})


def _text(*runs):
    return {"liveChatTextMessageRenderer": {"message": {"runs": list(runs)}}}


def _write_replay(path):
    path.write_text("\n".join([
        _replay_line(61500, _text({"text": "that was "}, {"emoji": {"emojiId": "\U0001F602"}})),
        "not json",
        _replay_line(62000, _text({"emoji": {"emojiId": "UCx/abc", "isCustomEmoji": True,
                                             "shortcuts": [":kekw:"]}}),
                     {"liveChatMembershipItemRenderer": {"headerSubtext": {}}}),
        _replay_line(-3000, _text({"text": "before the stream"})),
    ]), encoding="utf-8")


def test_parse_live_chat_reads_text_and_emoji(tmp_path):
    p = tmp_path / "x.live_chat.json"
    _write_replay(p)
    assert cs.parse_live_chat(p) == [{"t_seconds": 61.5, "text": "that was \U0001F602"},
                                     {"t_seconds": 62.0, "text": ":kekw:"}]


@pytest.fixture
def fake_ydl(monkeypatch):
    """A stand-in for yt_dlp (not installed in the light CI env)."""
    from silentshorts.api import security_utils
    from silentshorts.pipeline import ssrf_guard, yt_clients
    for var in ("STATIC_PROXY_URLS", "PROXY_URL", "DIRECT_FIRST", "YOUTUBE_COOKIES",
                "BGUTIL_BASE_URL", "BGUTIL_SCRIPT_PATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(security_utils, "assert_public_url", lambda url: url)
    monkeypatch.setattr(yt_clients, "js_runtimes", lambda: {})
    state = {"calls": [], "fail": None, "stream": True}

    class YoutubeDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=True):
            state["calls"].append({**self.opts, "guarded": ssrf_guard.active()})
            if state["fail"]:
                raise Exception(state["fail"])
            if state["stream"]:
                from pathlib import Path
                _write_replay(Path(self.opts["outtmpl"].replace("%(ext)s", "live_chat.json")))
            return {"id": "abcdefghijk"}

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YoutubeDL))
    return state


def test_fetch_reads_the_replay_inside_the_ssrf_guard(fake_ydl, tmp_path):
    msgs = cs.fetch_live_chat(URL, str(tmp_path))
    assert [m["text"] for m in msgs] == ["that was \U0001F602", ":kekw:"]
    call = fake_ydl["calls"][0]
    assert call["guarded"] and call["skip_download"] and call["noplaylist"]
    assert call["subtitleslangs"] == ["live_chat"] and call["writesubtitles"]
    assert list(tmp_path.iterdir()) == []  # the replay is not left in the job dir


def test_fetch_is_empty_for_a_video_that_was_never_a_stream(fake_ydl, tmp_path):
    fake_ydl["stream"] = False
    assert cs.fetch_live_chat(URL, str(tmp_path)) == []
    assert len(fake_ydl["calls"]) == 1  # a clean extraction is a verdict, not a route failure


def test_fetch_never_raises_and_skips_non_youtube(fake_ydl, tmp_path):
    fake_ydl["fail"] = "HTTP Error 500"
    assert cs.fetch_live_chat(URL, str(tmp_path)) == []
    fake_ydl["calls"].clear()
    assert cs.fetch_live_chat("https://example.com/video.mp4", str(tmp_path)) == []
    assert cs.fetch_live_chat("https://www.youtube.com/@somechannel", str(tmp_path)) == []
    assert fake_ydl["calls"] == []


def test_fetch_routes_free_first_and_paid_only_when_allowed_and_warranted(fake_ydl, tmp_path, monkeypatch):
    monkeypatch.setenv("STATIC_PROXY_URLS", "http://static.invalid:1")
    monkeypatch.setenv("PROXY_URL", "http://paid.invalid:1")
    monkeypatch.setenv("YOUTUBE_COOKIES", "# Netscape HTTP Cookie File\n")

    cookie_copies = []

    def routes():
        cookie_copies.extend(c["cookiefile"] for c in fake_ydl["calls"] if "cookiefile" in c)
        out = [(c.get("proxy"), "cookiefile" in c) for c in fake_ydl["calls"]]
        fake_ydl["calls"].clear()
        return out

    fake_ydl["fail"] = "Sign in to confirm you're not a bot"
    cs.fetch_live_chat(URL, str(tmp_path))
    assert routes() == [("http://static.invalid:1", True)]  # paid is off by default
    cs.fetch_live_chat(URL, str(tmp_path), allow_paid=True)
    assert routes() == [("http://static.invalid:1", True), ("http://paid.invalid:1", True)]
    fake_ydl["fail"] = "Private video"  # the same on every IP: never worth paying for
    cs.fetch_live_chat(URL, str(tmp_path), allow_paid=True)
    assert routes() == [("http://static.invalid:1", True)]
    assert cookie_copies and not any(os.path.exists(c) for c in cookie_copies)
    assert not any(os.path.dirname(c) == str(tmp_path) for c in cookie_copies)  # never in the job dir
