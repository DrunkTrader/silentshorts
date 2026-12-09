"""Custom timestamps on /api/process: a part of the video (source_start /
source_end) and exact clips (clip_ranges), on a job nobody is billed for."""
import asyncio

import httpx
import pytest

app_module = pytest.importorskip("silentshorts.api.app")


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    out_root = tmp_path / "output"
    up_root = tmp_path / "uploads"
    out_root.mkdir()
    up_root.mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out_root))
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(up_root))
    monkeypatch.setattr(app_module, "jobs", {})
    monkeypatch.setattr(app_module, "job_queue", asyncio.PriorityQueue())
    monkeypatch.setattr(app_module, "BILLING_ENABLED", False)

    async def _probe(url):
        return {"max_height": 1080, "duration": 45 * 60}
    monkeypatch.setattr(app_module, "_probe_youtube_quality", _probe)
    return out_root


def _post(body):
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post("/api/process", json={
                "url": "https://www.youtube.com/watch?v=long", "acknowledged": True, **body},
                headers={"X-Gemini-Key": "k"})
    return asyncio.run(_do())


def test_part_of_video_cuts_the_source_without_billing(dirs):
    resp = _post({"source_start": 130, "source_end": 460})
    assert resp.status_code == 200, resp.text
    job = app_module.jobs[resp.json()["job_id"]]
    assert job["env"]["SOURCE_START_SECONDS"] == "130.000"
    assert job["env"]["MAX_SOURCE_MINUTES"] == "5.5000"
    assert resp.json()["partial"]["start_seconds"] == 130.0


def test_part_of_video_open_end_runs_to_the_end_of_the_source(dirs):
    resp = _post({"source_start": 130})
    assert resp.status_code == 200, resp.text
    env = app_module.jobs[resp.json()["job_id"]]["env"]
    assert env["SOURCE_START_SECONDS"] == "130.000" and float(env["MAX_SOURCE_MINUTES"]) > 600


def test_part_of_video_open_start(dirs):
    resp = _post({"source_end": 460})
    assert resp.status_code == 200, resp.text
    env = app_module.jobs[resp.json()["job_id"]]["env"]
    assert "SOURCE_START_SECONDS" not in env and env["MAX_SOURCE_MINUTES"] == "7.6667"


def test_part_of_video_shorter_than_the_minimum_is_a_400(dirs):
    resp = _post({"source_start": 130, "source_end": 150})
    assert resp.status_code == 400 and "at least 60 seconds" in resp.json()["detail"]


def test_no_range_leaves_the_job_whole(dirs):
    resp = _post({})
    assert resp.status_code == 200
    env = app_module.jobs[resp.json()["job_id"]]["env"]
    assert "SOURCE_START_SECONDS" not in env and "MAX_SOURCE_MINUTES" not in env
    assert resp.json()["partial"] is None


@pytest.mark.parametrize("ranges,fragment", [
    ("not json", "JSON list"),
    ([], "JSON list"),
    ([[1, 2, 3]], "JSON list"),
    ([["a", 9]], "JSON list"),
    ([[10, 8]], "end after it starts"),
    ([[10, 12]], "5 to 90 seconds"),
    ([[10, 200]], "5 to 90 seconds"),
    ([[10, 30], [25, 50]], "overlap"),
    ([[i * 20, i * 20 + 10] for i in range(11)], "at most 10"),
])
def test_bad_clip_ranges_are_a_400(dirs, ranges, fragment):
    resp = _post({"clip_ranges": ranges})
    assert resp.status_code == 400 and fragment in resp.json()["detail"]
    assert not app_module.jobs


def test_clip_ranges_cannot_be_mixed_with_a_part_of_the_video(dirs):
    resp = _post({"clip_ranges": [[65, 100]], "source_start": 10, "source_end": 200})
    assert resp.status_code == 400 and "cannot be combined" in resp.json()["detail"]


def test_clip_ranges_reach_the_job_and_cut_the_stretch_they_cover(dirs):
    resp = _post({"clip_ranges": [[200, 240], [100, 130]]})
    assert resp.status_code == 200, resp.text
    job = app_module.jobs[resp.json()["job_id"]]
    assert job["cmd"][job["cmd"].index("--clip-ranges") + 1] == "[[100.0, 130.0], [200.0, 240.0]]"
    assert job["env"]["SOURCE_START_SECONDS"] == "100.000"
    assert job["env"]["MAX_SOURCE_MINUTES"] == "2.3333"


def test_clip_ranges_as_a_form_field_string(dirs):
    resp = _post({"clip_ranges": "[[65, 100]]"})
    assert resp.status_code == 200, resp.text
    assert "--clip-ranges" in app_module.jobs[resp.json()["job_id"]]["cmd"]


def test_no_clip_ranges_means_no_argument(dirs):
    resp = _post({})
    assert "--clip-ranges" not in app_module.jobs[resp.json()["job_id"]]["cmd"]


def test_a_short_cover_is_widened_to_the_minimum_inside_the_source():
    assert app_module.clip_ranges_cover([[5, 12], [20, 28]]) == (5, 65)
    assert app_module.clip_ranges_cover([[5, 12], [20, 28]], 40) == (0, 40)
    assert app_module.clip_ranges_cover([[300, 340], [400, 450]], 1000) == (300, 450)


def test_ranges_past_the_end_of_the_probed_source_are_a_400():
    app_module.check_clip_ranges_fit([[5, 12]], 0)
    app_module.check_clip_ranges_fit([[5, 12]], 12.4)
    with pytest.raises(app_module.HTTPException) as e:
        app_module.check_clip_ranges_fit([[5, 12], [20, 28]], 25)
    assert e.value.status_code == 400 and "only 25 s" in e.value.detail


def test_a_billed_job_reserves_only_the_covered_stretch(dirs, monkeypatch):
    seen = {}
    partial = {"processed_minutes": 2, "total_minutes": 45, "start_seconds": 100.0,
               "end_seconds": 240.0, "chosen": True}

    async def _reserve(request, url, input_path, job_id, max_minutes=None, source_range=None,
                       clip_ranges=None):
        seen["clip_ranges"], seen["source_range"] = clip_ranges, source_range
        return 7, 1, "res-1", "starter", partial
    monkeypatch.setattr(app_module, "reserve_process_minutes", _reserve)
    resp = _post({"clip_ranges": [[100, 130], [200, 240]]})
    assert resp.status_code == 200, resp.text
    assert seen == {"clip_ranges": [[100.0, 130.0], [200.0, 240.0]], "source_range": None}
    env = app_module.jobs[resp.json()["job_id"]]["env"]
    assert env["SOURCE_START_SECONDS"] == "100.000" and env["MAX_SOURCE_MINUTES"] == "2.3333"
    assert "SOURCE_CAP_MINUTES" not in env


def test_billing_probe_turns_an_out_of_range_clip_into_a_400(monkeypatch):
    from silentshorts.cloud import config as cloud_config
    monkeypatch.setattr(app_module, "_cloud_config", cloud_config)
    monkeypatch.setattr(app_module, "_metering", _FakeMetering())
    monkeypatch.setattr(app_module, "_cached_probe", lambda owner, url: 2.0)
    request = type("R", (), {"state": type("S", (), {})(), "client": None})()
    user = type("U", (), {"id": 1, "plan": "starter"})()
    with pytest.raises(app_module.HTTPException) as e:
        asyncio.run(app_module._reserve_after_job_limit(
            request, user, "https://youtu.be/x", None, "j", None, None, 1, [[100, 130]]))
    assert e.value.status_code == 400 and "only 120 s" in e.value.detail


class _FakeMetering:
    async def get_balance(self, user_id):
        return {"remaining": 100, "plan": "starter"}

    def pop_statics_bot_checked(self, url):
        return False


def _stage(seen):
    def run(client, model, prompt, schema):
        seen.append(prompt)
        return {"shorts": [{"index": 0, "viral_hook_text": "Hook A",
                            "video_title_for_youtube_short": "Title A",
                            "video_description_for_tiktok": "d", "video_description_for_instagram": "d"},
                           {"index": 1, "viral_hook_text": "Hook B",
                            "video_title_for_youtube_short": "Title B",
                            "video_description_for_tiktok": "d", "video_description_for_instagram": "d"}]}, None
    return run


TRANSCRIPT = {"language": "en", "segments": [
    {"start": 5.0, "end": 9.0, "text": "first thing said"},
    {"start": 21.0, "end": 26.0, "text": "second thing said"}]}


def test_exact_clips_skip_moment_selection(monkeypatch):
    main = pytest.importorskip("silentshorts.pipeline.main")
    seen = []

    def _no(*a, **k):
        raise AssertionError("moment selection must not run")
    monkeypatch.setattr(main, "select_clips", _no)
    monkeypatch.setattr(main, "get_viral_clips", _no)
    monkeypatch.setattr(main, "_run_gemini_stage", _stage(seen))
    out = main.exact_clips(TRANSCRIPT, 52.0, [[5, 12], [20, 28]], 0.0, "Trailer")
    assert [(s["start"], s["end"]) for s in out["shorts"]] == [(5.0, 12.0), (20.0, 28.0)]
    assert [s["video_title_for_youtube_short"] for s in out["shorts"]] == ["Title A", "Title B"]
    assert [s["viral_hook_text"] for s in out["shorts"]] == ["Hook A", "Hook B"]
    assert len(seen) == 1 and "first thing said" in seen[0] and "second thing said" in seen[0]


def test_exact_clips_are_measured_from_the_start_of_a_cut_source(monkeypatch):
    main = pytest.importorskip("silentshorts.pipeline.main")
    monkeypatch.setattr(main, "_run_gemini_stage", _stage([]))
    out = main.exact_clips(TRANSCRIPT, 140.0, [[105, 112], [120, 128]], 100.0, "T")
    assert [(s["start"], s["end"]) for s in out["shorts"]] == [(5.0, 12.0), (20.0, 28.0)]


def test_exact_clips_outside_the_video_fail_with_a_message(monkeypatch):
    main = pytest.importorskip("silentshorts.pipeline.main")
    monkeypatch.setattr(main, "_run_gemini_stage", _stage([]))
    with pytest.raises(RuntimeError, match="outside the video"):
        main.exact_clips(TRANSCRIPT, 30.0, [[5, 12], [40, 48]], 0.0, "T")


def test_exact_clips_fall_back_to_generic_titles_when_the_text_stage_fails(monkeypatch):
    main = pytest.importorskip("silentshorts.pipeline.main")

    def boom(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(main, "_run_gemini_stage", boom)
    out = main.exact_clips(TRANSCRIPT, 52.0, [[5, 12]], 0.0, "Trailer")
    assert out["shorts"][0]["video_title_for_youtube_short"].startswith("Trailer")


def test_exact_ranges_turn_off_the_audio_first_download():
    main = pytest.importorskip("silentshorts.pipeline.main")
    args = type("A", (), {"url": "https://www.youtube.com/watch?v=abc", "skip_analysis": False,
                          "transcript": None, "clip_ranges": "[[5, 12]]"})()
    assert main.use_range_download(args, {}, False) is False
    args.clip_ranges = None
    assert main.use_range_download(args, {}, False) is True
