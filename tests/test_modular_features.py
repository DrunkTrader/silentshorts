"""Every optional feature can be switched off, or break, and the main workflow still delivers clips.

Behaviour under test: ``silentshorts.features`` switches wired into
``main.get_viral_clips`` / ``select_clips``. Existing neighbours: test_clip_floor
(same canned-stage driver), test_features (the registry itself).
"""
import json

import pytest

from silentshorts import features

main = pytest.importorskip("silentshorts.pipeline.main")


def _transcript(n=40):
    segs = [{"start": i * 15.0, "end": i * 15.0 + 15.0, "text": f"sentence {i} with enough words",
             "words": [{"word": f"w{i}", "start": i * 15.0, "end": i * 15.0 + 0.4}]} for i in range(n)]
    return {"language": "es", "segments": segs}


def _clip(start, wid, title="GTA 5 insane chase"):
    return {"start": start, "end": start + 30.0, "source_window_id": wid, "predicted_score": 80,
            "video_description_for_tiktok": "d", "video_description_for_instagram": "d",
            "video_title_for_youtube_short": title, "viral_hook_text": "h", "why": "because"}


def _run(monkeypatch, moments=None):
    def stage(client, model, prompt, schema):
        if schema is main.gemini_worker.ScoreResponse:
            payload = json.loads(prompt.split("WINDOWS_JSON:")[-1].split("Return only:")[0])
            return {"windows": [{"id": w["id"], "start": 0, "end": 90, "score": 90 - n, "reason": "r"}
                                for n, w in enumerate(payload)]}, None
        wins = json.loads(prompt.split("CANDIDATE_WINDOWS_JSON:")[-1].split("Return only:")[0])
        ids = [i for w in wins for i in w.get("ids", [w["id"]])]
        return {"shorts": [_clip(n * 120, i) for n, i in enumerate(ids)]}, None

    monkeypatch.setattr(main, "_run_gemini_stage", stage)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(main.genai, "Client", lambda api_key=None: object())
    out = main.select_clips(_transcript(), 600.0, "v.mp4", moments=moments)[0]
    return (out or {}).get("shorts", [])


SHOUT = [{"start": 100.0, "end": 104.0, "over_db": 20.0}]
CHAT = [{"start": 400.0, "end": 410.0, "score": 0.75, "triggers": 2}]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("DISABLED_FEATURES", "ENABLED_FEATURES", "CHANNEL_URL", "GAME_NAME"):
        monkeypatch.delenv(k, raising=False)


@pytest.mark.parametrize("name", sorted(features.OPTIONAL))
def test_job_still_delivers_with_one_feature_off(monkeypatch, name):
    monkeypatch.setenv("DISABLED_FEATURES", name)
    monkeypatch.setenv("GAME_NAME", "GTA 6")
    assert len(_run(monkeypatch, {"shouts": SHOUT, "chat": CHAT})) >= 3


def test_job_still_delivers_with_every_optional_feature_off(monkeypatch):
    monkeypatch.setenv("DISABLED_FEATURES", ",".join(features.OPTIONAL))
    assert len(_run(monkeypatch, {"shouts": SHOUT, "chat": CHAT})) >= 3


def test_game_pin_rewrites_wrong_game_in_titles(monkeypatch):
    monkeypatch.setenv("GAME_NAME", "GTA 6")
    assert all("GTA 6" in c["video_title_for_youtube_short"] for c in _run(monkeypatch))


def test_a_broken_channel_hint_does_not_fail_the_job(monkeypatch):
    monkeypatch.setenv("ENABLED_FEATURES", "channel_scoring")
    monkeypatch.setenv("CHANNEL_URL", "https://www.youtube.com/@x")

    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(main.channel_signal, "fetch_channel_context", boom)
    assert len(_run(monkeypatch)) >= 3
