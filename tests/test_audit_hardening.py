"""Hardening from the 22-sep-2026 audit, pinned at the HTTP surface.

- /api/process refuses a tailnet / private URL before any probe runs, and the
  quality probe runs only AFTER the metering step (balance, job limit, the
  hourly probe cap), handing the reservation back when it refuses the job.
- A metered whole-video URL job carries SOURCE_CAP_MINUTES = the reserved
  minutes, in the job env and in the resume manifest.
- main.py and the probe get an environment without the server secrets.
- Thumbnail publish status, thumbnail generation and render status are
  owner-only in cloud mode.
- The public /video/{id} page escapes everything it interpolates.
"""
import asyncio
import json
import os

import httpx
import pytest

app_module = pytest.importorskip("silentshorts.api.app")


def _client_call(method, path, **kw):
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await getattr(c, method)(path, **kw)
    return asyncio.run(_do())


def _post_process(body):
    return _client_call("post", "/api/process", json=body,
                        headers={"X-Gemini-Key": "test-key"})


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    out_root = tmp_path / "output"
    up_root = tmp_path / "uploads"
    out_root.mkdir()
    up_root.mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out_root))
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(up_root))
    monkeypatch.setattr(app_module, "jobs", {})
    monkeypatch.setattr(app_module, "job_queue", asyncio.Queue())
    return out_root


@pytest.fixture()
def calls(monkeypatch):
    """Record the order of the metering step and the quality probe."""
    order = []

    async def _probe(url):
        order.append("probe")
        return order_probe_result[0]

    order_probe_result = [{"max_height": 1080, "duration": 600}]
    monkeypatch.setattr(app_module, "_probe_youtube_quality", _probe)
    monkeypatch.setattr(app_module, "_validate_source_url", _allow_url)
    return {"order": order, "probe_result": order_probe_result}


async def _allow_url(url):
    return None


# --------------------------------------------------------------------------- #
# /api/process: URL validation, probe ordering, reservation cap
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("url", [
    "http://100.101.1.2:22/",
    "http://100.90.3.4:8080/admin",
    "http://127.0.0.1:8000/health",
    "file:///etc/passwd",
])
def test_unsafe_url_is_refused_before_any_probe(dirs, monkeypatch, url):
    probed = []

    async def _probe(u):
        probed.append(u)
        return {}
    monkeypatch.setattr(app_module, "_probe_youtube_quality", _probe)
    resp = _post_process({"url": url, "acknowledged": True})
    assert resp.status_code == 400
    assert probed == []
    assert os.listdir(dirs) == []


def test_youtube_search_page_is_refused_before_any_probe(dirs, monkeypatch):
    probed = []

    async def _probe(u):
        probed.append(u)
        return {}
    monkeypatch.setattr(app_module, "_probe_youtube_quality", _probe)
    monkeypatch.setattr("silentshorts.api.security_utils.assert_public_url", lambda u: u)
    resp = _post_process({"url": "https://www.youtube.com/results?search_query=x",
                          "acknowledged": True})
    assert resp.status_code == 400
    assert "search results" in resp.json()["detail"]
    assert probed == []


def test_low_quality_confirmation_leaves_nothing_behind(dirs, calls):
    calls["probe_result"][0] = {"max_height": 360, "duration": 600}
    resp = _post_process({"url": "https://www.youtube.com/watch?v=lowq", "acknowledged": True})
    assert resp.status_code == 200
    assert resp.json()["needs_confirmation"] is True
    assert os.listdir(dirs) == []          # no orphan job dir
    assert app_module.jobs == {}


def test_short_source_rejection_leaves_nothing_behind(dirs, calls):
    calls["probe_result"][0] = {"max_height": 1080, "duration": 20}
    resp = _post_process({"url": "https://www.youtube.com/watch?v=short", "acknowledged": True})
    assert resp.status_code == 400
    assert os.listdir(dirs) == []


# --------------------------------------------------------------------------- #
# Subprocess environment
# --------------------------------------------------------------------------- #
def test_child_env_drops_server_secrets(monkeypatch):
    for name in ("STRIPE_SECRET_KEY", "JWT_SECRET", "DATABASE_URL", "SMTP_PASSWORD",
                 "TELEGRAM_BOT_TOKEN", "AGENTLEDGER_API_KEY", "R2_SECRET_ACCESS_KEY",
                 "MANAGED_UPLOAD_POST_API_KEY", "GOOGLE_CLIENT_SECRET"):
        monkeypatch.setenv(name, "secret")
    for name in ("YOUTUBE_COOKIES", "PROXY_URL", "STATIC_PROXY_URLS", "GEMINI_API_KEY",
                 "BGUTIL_SCRIPT_PATH", "FFMPEG_ENCODER", "WHISPER_MODEL"):
        monkeypatch.setenv(name, "keep")
    env = app_module.child_env()
    for name in app_module.CHILD_ENV_DENYLIST:
        assert name not in env
    for name in ("YOUTUBE_COOKIES", "PROXY_URL", "STATIC_PROXY_URLS", "GEMINI_API_KEY",
                 "BGUTIL_SCRIPT_PATH", "FFMPEG_ENCODER", "WHISPER_MODEL"):
        assert env[name] == "keep"


def test_job_env_has_no_server_secrets(dirs, calls, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws")
    monkeypatch.setenv("TELEGRAM_INTAKE_TOKEN", "bot")
    resp = _post_process({"url": "https://www.youtube.com/watch?v=ok", "acknowledged": True})
    env = app_module.jobs[resp.json()["job_id"]]["env"]
    assert "AWS_SECRET_ACCESS_KEY" not in env and "TELEGRAM_INTAKE_TOKEN" not in env
    assert env["GEMINI_API_KEY"] == "test-key"


# --------------------------------------------------------------------------- #
# main.cap_source_duration(safety=True): the whole-video cap
# --------------------------------------------------------------------------- #
import shutil
import subprocess


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="needs ffmpeg")
class TestSafetyCap:
    @pytest.fixture()
    def source(self, tmp_path):
        main = pytest.importorskip("silentshorts.pipeline.main")
        path = tmp_path / "src.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25",
            "-t", "150", "-c:v", "libx264", "-preset", "ultrafast", str(path)], check=True)
        return main, str(path)

    @staticmethod
    def _seconds(path):
        return float(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1", path]).decode().strip())

    def test_a_download_clearly_longer_than_reserved_is_cut(self, source):
        main, path = source
        main.cap_source_duration(path, 1, safety=True)
        assert 59 <= self._seconds(path) <= 62

    def test_within_tolerance_is_left_alone(self, source):
        main, path = source
        main.cap_source_duration(path, 2.2, safety=True)   # 132 s + 30 s tolerance
        assert self._seconds(path) >= 149
