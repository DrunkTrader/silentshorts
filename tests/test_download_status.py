"""The download line of the Telegram job message, from the downloader to the chat."""
import io
import json

import pytest

from silentshorts.integrations import telegram_bot as tb

NOW = 1000.0


@pytest.mark.parametrize("state, line", [
    ({"what": "audio", "asking": True}, "⏳ Downloading audio: asking the site for it"),
    ({"what": "audio", "bytes": 10_000_000, "total": 20_000_000, "speed": 2_500_000, "eta": 4},
     "⏳ Downloading audio: 50% of 20 MB, 2.5 MB/s, 0:04 left"),
    ({"what": "video", "bytes": 5_000_000, "total": None, "speed": None, "eta": None}, "⏳ Downloading video: 5 MB"),
    ({"what": "parts", "have": 3, "of": 8}, "⏳ Downloading 3 of 8 video parts"),
    ({"what": "video", "done": True, "secs": 28}, "✅ Downloading video 0:28"),
    ({"what": "parts", "done": True, "secs": 75, "have": 7, "of": 8}, "✅ Downloading 7 of 8 video parts 1:15")])
def test_download_line(state, line):
    assert tb.download_line({**state, "at": NOW}, NOW + 5) == line


def test_a_stalled_download_is_said():
    late = tb.download_line({"what": "audio", "bytes": 1, "total": 2, "at": NOW}, NOW + 130)
    assert "Nothing new for 2:10" in late
    assert "Nothing new" not in tb.download_line({"what": "parts", "have": 1, "of": 8, "at": NOW}, NOW + 130)


LOG = [("Job x queued.", 0), ("Download attempt: fallback", 1), ("Video downloaded", 29), ("Transcribing video...", 30),
       ("Analyzing with local LLM", 190)]


def steps(status, upto, now, download):
    logs, times = zip(*[(line, NOW + t) for line, t in LOG if t <= upto])
    return tb.stage_text("h", status, list(logs), list(times), NOW + now, download=download).splitlines()[1:]


def test_the_steps_are_in_the_order_they_happen():
    done = {"what": "video", "done": True, "secs": 28, "at": NOW + 29}
    assert steps("processing", 1, 11, {"what": "video", "bytes": 1_000_000, "total": 2_000_000, "at": NOW + 11}) == [
        "✅ Queued 0:01", "⏳ Downloading video: 50% of 2 MB", "· Transcribing", "· Picking moments", "· Rendering",
        "Total 0:11"]
    assert steps("processing", 190, 200, done) == [
        "✅ Queued 0:01", "✅ Downloading video 0:28", "✅ Transcribing 2:40", "⏳ Picking moments (0:10 so far)",
        "· Rendering", "Total 3:20"]
    assert steps("processing", 190, 200, {"what": "parts", "have": 1, "of": 4, "at": NOW + 200, "before": {
        **done, "what": "audio"}}) == [
        "✅ Queued 0:01", "✅ Downloading audio 0:28", "✅ Transcribing 2:40", "⏳ Picking moments (0:10 so far)",
        "⏳ Downloading 1 of 4 video parts", "· Rendering", "Total 3:20"]
    assert steps("cancelled", 1, 11, {"what": "video", "bytes": 1, "total": 2})[1:3] == [
        "🛑 Downloading video", "· Transcribing"]


def test_the_headline_says_downloading_until_there_is_speech():
    body = {"logs": ["Download attempt: fallback"], "download": {"what": "video", "bytes": 1}}
    assert tb.IntakeBot._head("j", "processing", 1, body) == "Job j: downloading"
    body["logs"].append("Transcribing video...")
    assert tb.IntakeBot._head("j", "processing", 1, body) == "Job j: transcribing"


def test_an_upload_has_no_download_step():
    assert not any("Downloading" in line for line in steps("processing", 190, 200, None))


def test_the_second_download_keeps_the_first(monkeypatch):
    app = pytest.importorskip("silentshorts.api.app")
    monkeypatch.setitem(app.jobs, "j", {"logs": [], "status": "processing"})
    for d in ({"what": "audio", "asking": True}, {"what": "audio", "done": True, "secs": 9},
              {"what": "parts", "have": 0, "of": 4}, {"what": "parts", "have": 1, "of": 4}):
        app.enqueue_output(io.BytesIO(f"DOWNLOAD={json.dumps(d)}\n".encode()), "j")
    assert [(d["what"], d.get("done", False)) for d in tb.downloads(app.jobs["j"]["download"])] == [
        ("audio", True), ("parts", False)]


def test_the_api_keeps_the_download_out_of_the_log(monkeypatch):
    app = pytest.importorskip("silentshorts.api.app")
    monkeypatch.setitem(app.jobs, "j", {"logs": [], "status": "processing"})
    lines = ["DOWNLOAD=" + json.dumps({"what": "audio", "bytes": 1}), "DOWNLOAD=broken", "Transcribing video..."]
    app.enqueue_output(io.BytesIO("\n".join(lines).encode() + b"\n"), "j")
    assert app.jobs["j"]["logs"] == ["Transcribing video..."]
    assert app.jobs["j"]["download"]["what"] == "audio" and app.jobs["j"]["download"]["at"] > 0
