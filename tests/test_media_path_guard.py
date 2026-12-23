"""/videos must hand out deliverables, not the whole working directory.

The same folder holds ``.resume.json`` (the caller's webhook secret),
``.transcript_checkpoint.json`` and ``<title>_metadata.json``.
"""
import pytest

media_files = pytest.importorskip("silentshorts.api.media_files")


def test_the_videos_mount_carries_the_allowlist():
    import os
    import shutil
    import uuid
    app_module = pytest.importorskip("silentshorts.api.app")
    from fastapi.testclient import TestClient
    mount = next(r for r in app_module.app.routes if getattr(r, "name", None) == "videos")
    job = str(uuid.uuid4())
    d = os.path.join(mount.app.directory, job)
    os.makedirs(d)
    try:
        for name in ("clip_1.mp4", "x_metadata.json", ".resume.json"):
            with open(os.path.join(d, name), "wb") as f:
                f.write(b"0123456789")
        c = TestClient(app_module.app)
        assert c.get(f"/videos/{job}/clip_1.mp4").content == b"0123456789"
        # Players seek with Range requests.
        part = c.get(f"/videos/{job}/clip_1.mp4", headers={"Range": "bytes=2-4"})
        assert part.status_code == 206 and part.content == b"234"
        assert c.get(f"/videos/{job}/x_metadata.json").status_code == 404
        assert c.get(f"/videos/{job}/.resume.json").status_code == 404
    finally:
        shutil.rmtree(d, ignore_errors=True)


class TestWhatMayLeave:
    @pytest.mark.parametrize("rel", [
        "job/clip_1.mp4", "job/subtitled_1_clip_1.mp4", "job/a.webm",
        "job/autosubs_1.ass", "job/subs.srt", "job/thumb.jpg", "job/clips.zip",
    ])
    def test_deliverables_pass(self, rel):
        assert media_files.is_servable(rel)

    @pytest.mark.parametrize("rel", [
        "job/.owner",
        "job/.resume.json",
        "job/.transcript_checkpoint.json",
        "job/My_Video_metadata.json",
        "job/clip_1.mp4.layout.json",
        "job/.instance",
        "../app.py",
        "job/../../app.py",
        "/etc/passwd",
        "",
    ])
    def test_everything_else_is_refused(self, rel):
        assert not media_files.is_servable(rel)


def test_thumbnails_mount_serves_images_only():
    """/thumbnails was a plain StaticFiles mount: any file a session left in
    its directory was public. It now shares the /videos allowlist."""
    import os
    import shutil
    import uuid
    app_module = pytest.importorskip("silentshorts.api.app")
    from fastapi.testclient import TestClient

    sid = str(uuid.uuid4())
    d = os.path.join(app_module.THUMBNAILS_DIR, sid)
    os.makedirs(d)
    try:
        for name, body in (("thumb.jpg", b"\xff\xd8jpeg"), ("session.json", b"{}"), (".secret", b"x")):
            with open(os.path.join(d, name), "wb") as f:
                f.write(body)
        c = TestClient(app_module.app)
        assert c.get(f"/thumbnails/{sid}/thumb.jpg").status_code == 200
        assert c.get(f"/thumbnails/{sid}/session.json").status_code == 404
        assert c.get(f"/thumbnails/{sid}/.secret").status_code == 404
    finally:
        shutil.rmtree(d, ignore_errors=True)
