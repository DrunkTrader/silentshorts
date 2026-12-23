"""Clipping only a stretch of the source (``source_start`` / ``source_end``)."""
import asyncio
import json
import os
import shutil
import subprocess

import httpx
import pytest
from fastapi import HTTPException

app_module = pytest.importorskip("silentshorts.api.app")


class TestPlanSourceRange:
    def test_no_range_or_the_whole_video_is_an_ordinary_job(self):
        assert app_module.plan_source_range(45, None) is None
        assert app_module.plan_source_range(45, (0, None)) is None
        assert app_module.plan_source_range(45, (None, 45 * 60)) is None
        # Past the end is clamped to it: still the whole video.
        assert app_module.plan_source_range(45, (0, 99999)) is None

    def test_a_stretch_is_kept_in_seconds(self):
        assert app_module.plan_source_range(45, (120, 420)) == {
            "start_seconds": 120.0, "end_seconds": 420.0}
        assert app_module.plan_source_range(45, ("600", None)) == {
            "start_seconds": 600.0, "end_seconds": 2700.0}

    @pytest.mark.parametrize("rng", [(10, 40), (500, 100), ("a", 100)])
    def test_too_short_backwards_or_garbage_is_a_400(self, rng):
        with pytest.raises(HTTPException) as e:
            app_module.plan_source_range(45, rng)
        assert e.value.status_code == 400


def _process(body):
    async def go():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.post("/api/process", json=body, headers={"X-Gemini-Key": "test-key"})
            status = await c.get(f"/api/status/{r.json()['job_id']}") if r.status_code == 200 else None
            return r, status
    return asyncio.run(go())


@pytest.fixture()
def out(tmp_path, monkeypatch):
    for name, attr in (("output", "OUTPUT_DIR"), ("uploads", "UPLOAD_DIR")):
        (tmp_path / name).mkdir()
        monkeypatch.setattr(app_module, attr, str(tmp_path / name))
    monkeypatch.setattr(app_module, "jobs", {})
    monkeypatch.setattr(app_module, "job_queue", asyncio.Queue())

    async def probe(url):
        return {"max_height": 1080, "duration": 45 * 60}
    monkeypatch.setattr(app_module, "_probe_youtube_quality", probe)
    return tmp_path / "output"


def test_picked_stretch_reaches_the_job_the_status_and_the_manifest(out):
    r, status = _process({"url": "https://www.youtube.com/watch?v=ok", "acknowledged": True,
                          "source_start": 130, "source_end": 460})
    assert r.status_code == 200, r.text
    job_id, partial = r.json()["job_id"], r.json()["partial"]
    assert (partial["start_seconds"], partial["end_seconds"]) == (130.0, 460.0)
    env = app_module.jobs[job_id]["env"]
    assert env["MAX_SOURCE_MINUTES"] == "5.5000" and env["SOURCE_START_SECONDS"] == "130.000"
    assert status.json()["partial"] == partial
    assert json.loads((out / job_id / app_module._RESUME_FILE).read_text())["partial"] == partial


def test_whole_video_job_carries_no_cut(out):
    r, _ = _process({"url": "https://www.youtube.com/watch?v=ok", "acknowledged": True})
    env = app_module.jobs[r.json()["job_id"]]["env"]
    assert r.json()["partial"] is None
    assert "MAX_SOURCE_MINUTES" not in env and "SOURCE_START_SECONDS" not in env


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg")
def test_cut_from_a_start_offset_happens_once(tmp_path):
    main = pytest.importorskip("silentshorts.pipeline.main")
    path = str(tmp_path / "src.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-t", "150", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
        "-c:a", "aac", "-shortest", path], check=True)

    def seconds():
        return float(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1", path]).decode().strip())

    # A resumed job runs the same cut again on the already-cut file: no-op.
    for _ in range(2):
        main.cap_source_duration(path, 1, start_seconds=30)
        assert 59 <= seconds() <= 62
    assert os.path.exists(f"{path}.range")
