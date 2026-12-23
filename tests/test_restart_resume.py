"""A restart loses no job: interrupted ones run again, finished ones reappear."""
import asyncio
import json
import signal

import httpx
import pytest

app_module = pytest.importorskip("silentshorts.api.app")
JOB = "5a1f0c3e-0000-4000-8000-000000000051"


@pytest.fixture
def out(tmp_path, monkeypatch):
    root = tmp_path / "output"
    root.mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(root))
    monkeypatch.setattr(app_module, "_running_jobs", set())
    monkeypatch.setattr(app_module, "jobs", {})
    monkeypatch.setattr(app_module, "job_queue", asyncio.Queue())
    return root


def _manifest(out, job_id, **extra):
    d = out / job_id
    d.mkdir(exist_ok=True)
    (d / app_module._RESUME_FILE).write_text(json.dumps({"cmd": ["python", "main.py"], "attempts": 0, **extra}))
    return d


def _attempts(d):
    return json.loads((d / app_module._RESUME_FILE).read_text())["attempts"]


def _status(job_id):
    async def go():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.get(f"/api/status/{job_id}")
    return asyncio.run(go())


def test_interrupted_job_is_queued_again(out):
    d = _manifest(out, JOB, webhook_url="https://hooks.example.com/x")
    app_module._resume_interrupted_jobs()
    job = app_module.jobs[JOB]
    assert job["status"] == "queued" and job["webhook_url"] == "https://hooks.example.com/x"
    # A manifest from before the package layout ran main.py as a script.
    assert job["cmd"] == ["python", "-m", "silentshorts.pipeline.main"]
    assert list(app_module.job_queue._queue) == [JOB]
    assert _attempts(d) == 1


def test_manifest_written_by_an_older_version_still_resumes(out):
    _manifest(out, JOB, priority=1, user_id=None, reservation_id=None, watermark=False,
              instance="old-host", heartbeat=1.0, via_api_key=True)
    app_module._resume_interrupted_jobs()
    assert app_module.jobs[JOB]["status"] == "queued"


def test_resumed_job_keeps_its_cut(out):
    _manifest(out, JOB, partial={"processed_minutes": 5, "total_minutes": 45,
                                 "start_seconds": 130.0, "end_seconds": 460.0, "chosen": True})
    app_module._resume_interrupted_jobs()
    env = app_module.jobs[JOB]["env"]
    assert env["MAX_SOURCE_MINUTES"] == "5.5000" and env["SOURCE_START_SECONDS"] == "130.000"


def test_resumed_job_keeps_its_layout_and_never_a_request_key(out, monkeypatch):
    monkeypatch.setenv("WHISPER_MODEL", "small")
    options = app_module._job_options({"TWEET_CARD": "1", "AUTO_HOOK": "1", "WHISPER_MODEL": "small",
                                       "GEMINI_API_KEY": "k", "TWITCH_CLIENT_SECRET": "s"})
    assert options == {"TWEET_CARD": "1", "AUTO_HOOK": "1"}
    (out / JOB).mkdir()
    app_module._write_resume_manifest(JOB, ["python"], options=options)
    app_module._resume_interrupted_jobs()
    env = app_module.jobs[JOB]["env"]
    assert env["TWEET_CARD"] == "1" and env["AUTO_HOOK"] == "1" and env["WHISPER_MODEL"] == "small"


def test_no_job_starts_while_the_server_stops(out, monkeypatch):
    monkeypatch.setattr(app_module, "_stopping", True)
    monkeypatch.setattr(app_module, "_admitting", set())
    started = []

    async def wrapper(job_id):
        started.append(job_id)
    monkeypatch.setattr(app_module, "run_job_wrapper", wrapper)
    d = _manifest(out, JOB)

    async def go():
        monkeypatch.setattr(app_module, "concurrency_semaphore", asyncio.Semaphore(1))
        app_module.job_queue.put_nowait(JOB)
        worker = asyncio.create_task(app_module.process_queue())
        await asyncio.sleep(0.05)
        worker.cancel()
    asyncio.run(go())
    assert started == [] and (d / app_module._RESUME_FILE).exists()


def test_job_already_held_is_not_queued_twice(out):
    d = _manifest(out, JOB)
    app_module.jobs[JOB] = {"status": "processing", "logs": []}
    app_module._resume_interrupted_jobs()
    assert app_module.job_queue.qsize() == 0 and _attempts(d) == 0


def test_job_that_keeps_dying_is_dropped(out):
    d = _manifest(out, JOB, attempts=app_module.MAX_RESUME_ATTEMPTS)
    app_module._resume_interrupted_jobs()
    assert JOB not in app_module.jobs and not (d / app_module._RESUME_FILE).exists()


def test_finished_job_on_disk_answers_a_status_poll(out):
    d = out / JOB
    d.mkdir()
    (d / "vid_metadata.json").write_text(json.dumps({"shorts": [{"start": 0, "end": 1}]}))
    body = _status(JOB).json()
    assert body["status"] == "completed" and body["result"]["clips"]


def test_unknown_job_is_404(out):
    assert _status(JOB).status_code == 404


def test_stop_signal_is_noted_and_handed_on(monkeypatch):
    monkeypatch.setattr(app_module, "_stopping", False)
    seen = []
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        signal.signal(signal.SIGTERM, lambda signum, frame: seen.append(signum))
        app_module._flag_stop_signals()
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert app_module._stopping is True and seen == [signal.SIGTERM]
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)


class TestGpuRoom:
    def test_needs_free_memory_when_something_runs(self, monkeypatch):
        monkeypatch.setattr(app_module, "GPU_MIN_FREE_MB", 4500)
        assert app_module.gpu_has_room(1, 3000) is False
        assert app_module.gpu_has_room(1, 5000) is True

    def test_first_job_and_cpu_hosts_always_start(self, monkeypatch):
        monkeypatch.setattr(app_module, "GPU_MIN_FREE_MB", 4500)
        assert app_module.gpu_has_room(0, 10) is True
        assert app_module.gpu_has_room(3, None) is True


def test_job_source_url_skips_the_interpreter_flag():
    job = {"cmd": ["/usr/bin/python3", "-u", "main.py", "-u", "https://www.youtube.com/watch?v=x", "-o", "out"]}
    assert app_module._job_source_url(job) == "https://www.youtube.com/watch?v=x"
    assert app_module._job_source_url({"cmd": ["/usr/bin/python3", "-u", "main.py", "-i", "file.mp4"]}) is None
    job = {"cmd": ["/usr/bin/python3", "-u", "-m", app_module.JOB_MODULE, "-u", "https://youtu.be/x", "-o", "out"]}
    assert app_module._job_source_url(job) == "https://youtu.be/x"
