"""Access control on the one endpoint that serves the untouched original.

/api/source streams the file the job was cut from, whole or a piece of it. An id
that is not a job's must never match somebody's pending upload.
"""

import asyncio
import json
import time

import httpx
import pytest

app_module = pytest.importorskip("silentshorts.api.app")

JOB_ID = "5a1f0c3e-0000-4000-8000-000000000004"


def _get(path):
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as client:
            return await client.get(path)
    return asyncio.run(_do())


@pytest.fixture()
def job(tmp_path, monkeypatch):
    """A URL-style job: the retained download sits in the job dir and is named
    by ``source_video`` in the metadata, which is what _locate_source reads."""
    out_root = tmp_path / "output"
    job_dir = out_root / JOB_ID
    job_dir.mkdir(parents=True)
    (tmp_path / "uploads").mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out_root))
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(tmp_path / "uploads"))

    (job_dir / "source.mp4").write_bytes(b"not really a video")
    # One clip and a word timeline, so the EDL endpoint has something to answer
    # with: the invariant test below is worthless if it skips.
    (job_dir / "x_metadata.json").write_text(json.dumps({
        "source_video": "source.mp4",
        "transcript": {
            "language": "en",
            "segments": [{
                "start": 0.0, "end": 30.0, "text": "hello world",
                "words": [{"word": "hello", "start": 10.0, "end": 10.4},
                          {"word": "world", "start": 11.0, "end": 11.4}],
            }],
        },
        "shorts": [{
            "start": 10.0, "end": 20.0, "title": "clip", "score": 90,
            "video_url": "/videos/x/clip_1.mp4",
        }],
    }))
    # Also in memory: the EDL endpoint answers from the live job record, so a
    # fixture that only writes disk makes this file order-dependent — the test
    # below passed only because an earlier one had triggered a disk recovery.
    app_module.jobs[JOB_ID] = {
        "status": "completed",
        "logs": [],
        "result": {"clips": [{
            "start": 10.0, "end": 20.0, "title": "clip", "score": 90,
            "video_url": "/videos/x/clip_1.mp4",
        }]},
    }
    try:
        yield job_dir
    finally:
        app_module.jobs.pop(JOB_ID, None)


class TestSelfHostStaysOpen:
    def test_source_is_served_without_a_token(self, job):
        r = _get(f"/api/source/{JOB_ID}")
        assert r.status_code == 200
        assert r.content == b"not really a video"

    def test_source_url_hands_back_the_plain_path(self, job):
        r = _get(f"/api/source-url/{JOB_ID}")
        assert r.status_code == 200
        # No secret to sign with off-billing, so no query string to mint.
        assert r.json()["url"] == f"/api/source/{JOB_ID}"

    def test_missing_source_is_a_404_not_a_500(self, tmp_path, monkeypatch):
        monkeypatch.setattr(app_module, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(app_module, "UPLOAD_DIR", str(tmp_path))
        assert _get("/api/source/5a1f0c3e-0000-4000-8000-0000000000ff").status_code == 404


class TestSignature:
    pass


class TestRetainedSourceSweep:
    """SOURCE_RETENTION_SECONDS drops the retained download ahead of the job."""

    def test_is_a_no_op_at_the_default(self, job, monkeypatch):
        # Default equals the job clock: the source lives and dies with its job,
        # exactly as before the knob existed.
        monkeypatch.setattr(app_module, "SOURCE_RETENTION_SECONDS",
                            app_module.JOB_RETENTION_SECONDS)
        assert list(app_module._sweep_retained_sources()) == []
        assert (job / "source.mp4").exists()

    def test_drops_the_download_once_it_is_older_than_the_knob(self, job, monkeypatch):
        monkeypatch.setattr(app_module, "SOURCE_RETENTION_SECONDS", 60)
        monkeypatch.setattr(app_module, "JOB_RETENTION_SECONDS", 3600)
        assert list(app_module._sweep_retained_sources(now=time.time() + 120)) == [JOB_ID]
        assert not (job / "source.mp4").exists()
        # The clips and the metadata are the deliverable and must survive.
        assert (job / "x_metadata.json").exists()

    def test_keeps_a_download_that_is_still_young(self, job, monkeypatch):
        monkeypatch.setattr(app_module, "SOURCE_RETENTION_SECONDS", 3600)
        monkeypatch.setattr(app_module, "JOB_RETENTION_SECONDS", 86400)
        assert list(app_module._sweep_retained_sources()) == []
        assert (job / "source.mp4").exists()

    def test_survives_a_job_dir_with_no_metadata(self, tmp_path, monkeypatch):
        monkeypatch.setattr(app_module, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(app_module, "SOURCE_RETENTION_SECONDS", 1)
        monkeypatch.setattr(app_module, "JOB_RETENTION_SECONDS", 3600)
        (tmp_path / "half-written-job").mkdir()
        (tmp_path / "loose-file.txt").write_text("not a job dir")
        assert list(app_module._sweep_retained_sources(now=time.time() + 120)) == []


class TestSourceUrlNeverMintsBlind:
    """The minter must not hand a signed URL to a job it cannot identify."""

    def test_self_host_still_answers_for_an_unknown_job(self, tmp_path, monkeypatch):
        # Off billing there is no owner and no secret, and the preview has to
        # keep working, so an unknown id is not something to refuse.
        monkeypatch.setattr(app_module, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(app_module, "UPLOAD_DIR", str(tmp_path))
        r = _get("/api/source-url/5a1f0c3e-0000-4000-8000-0000000000ff")
        assert r.status_code == 200
        assert r.json()["url"] == "/api/source/5a1f0c3e-0000-4000-8000-0000000000ff"


class TestIdsThatAreNotJobs:
    """Reserved upload slots sit in uploads/ as pending_<uuid>_<name>, and the
    source lookup globs uploads/<job_id>_*. An id like "pending" used to match
    that glob and stream another user's unpublished upload to anyone, with no
    login. Only uuid4 ids are jobs."""

    @pytest.fixture()
    def cloud_with_pending_upload(self, tmp_path, monkeypatch):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        (tmp_path / "output").mkdir()
        (uploads / "pending_aaaa_secret.mp4").write_bytes(b"VICTIM-BYTES")
        monkeypatch.setattr(app_module, "OUTPUT_DIR", str(tmp_path / "output"))
        monkeypatch.setattr(app_module, "UPLOAD_DIR", str(uploads))
        monkeypatch.setattr(app_module, "jobs", {})

        return uploads

    @pytest.mark.parametrize("bad_id", ["pending", "pending_aaaa", "..", "x", "A" * 36])
    def test_source_refuses_ids_that_are_not_uuids(self, cloud_with_pending_upload, bad_id):
        r = _get(f"/api/source/{bad_id}")
        assert r.status_code == 404
        assert b"VICTIM" not in r.content

    @pytest.mark.parametrize("bad_id", ["pending", "..", "x"])
    def test_source_url_refuses_ids_that_are_not_uuids(self, cloud_with_pending_upload, bad_id):
        assert _get(f"/api/source-url/{bad_id}").status_code == 404

    def test_self_host_refuses_them_too(self, cloud_with_pending_upload, monkeypatch):
        # A path-shaped id is never a job, billing or not.
        assert _get("/api/source/pending").status_code == 404

    def test_locator_never_returns_a_pending_upload(self, cloud_with_pending_upload):
        assert app_module._locate_source_for_range("pending") == (None, 0.0)
        assert app_module._locate_source_for_range("pending_aaaa") == (None, 0.0)

    def test_locator_skips_pending_files_even_for_a_uuid_prefix(self, tmp_path, monkeypatch):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        monkeypatch.setattr(app_module, "UPLOAD_DIR", str(uploads))
        monkeypatch.setattr(app_module, "OUTPUT_DIR", str(tmp_path / "output"))
        (uploads / f"pending_{JOB_ID}_clip.mp4").write_bytes(b"x")
        assert app_module._locate_source_for_range(JOB_ID) == (None, 0.0)


@pytest.mark.parametrize("method,path", [
    ("get", "/api/status/pending"),
    ("post", "/api/jobs/pending/cancel"),
    ("get", "/api/jobs/pending/download-all"),
    ("post", "/api/jobs/pending/clips/0/keep"),
    ("delete", "/api/jobs/pending/clips/0/keep"),
    ("get", "/api/clip/pending/0/transcript"),
    ("get", "/api/clip/pending/0/edl"),
    ("get", "/api/clip/pending/0/scenes"),
])
def test_every_job_path_route_refuses_a_non_uuid_id(method, path):
    """The check is a route dependency (valid_job_id), so a route that reaches
    a job's files cannot forget it."""
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await getattr(c, method)(path)
    r = asyncio.run(_do())
    assert r.status_code == 404
    assert r.json() == {"detail": "Not found"}
