"""The download line of the Telegram job message, from the downloader to the chat."""
import io
import json

import pytest

from silentshorts.integrations import telegram_bot as tb

NOW = 1000.0


@pytest.mark.parametrize("state, line", [
    ({"what": "audio", "asking": True}, "⬇️ Asking the site for the video"),
    ({"what": "audio", "bytes": 10_000_000, "total": 20_000_000, "speed": 2_500_000, "eta": 4},
     "⬇️ Downloading audio: 50% of 20 MB, 2.5 MB/s, 0:04 left"),
    ({"what": "video", "bytes": 5_000_000, "total": None, "speed": None, "eta": None}, "⬇️ Downloading video: 5 MB"),
    ({"what": "parts", "have": 3, "of": 8}, "⬇️ Downloading: 3 of 8 video parts"),
    ({"what": "audio", "done": True, "secs": 15}, "⬇️ Audio downloaded in 0:15"),
    ({"what": "parts", "done": True, "secs": 75, "have": 7, "of": 8}, "⬇️ 7 of 8 video parts downloaded in 1:15"),
    (None, ""), ("odd", "")])
def test_download_line(state, line):
    assert tb.download_line({**state, "at": NOW} if isinstance(state, dict) else state, NOW + 5) == line


def test_a_stalled_download_is_said():
    late = tb.download_line({"what": "audio", "bytes": 1, "total": 2, "at": NOW}, NOW + 130)
    assert "Nothing new for 2:10" in late
    assert "Nothing new" not in tb.download_line({"what": "parts", "have": 1, "of": 8, "at": NOW}, NOW + 130)


def test_the_api_keeps_the_download_out_of_the_log(monkeypatch):
    app = pytest.importorskip("silentshorts.api.app")
    monkeypatch.setitem(app.jobs, "j", {"logs": [], "status": "processing"})
    lines = ["DOWNLOAD=" + json.dumps({"what": "audio", "bytes": 1}), "DOWNLOAD=broken", "Transcribing video..."]
    app.enqueue_output(io.BytesIO("\n".join(lines).encode() + b"\n"), "j")
    assert app.jobs["j"]["logs"] == ["Transcribing video..."]
    assert app.jobs["j"]["download"]["what"] == "audio" and app.jobs["j"]["download"]["at"] > 0
