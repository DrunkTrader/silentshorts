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
