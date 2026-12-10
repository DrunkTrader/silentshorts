import json
import os
import re
import shutil
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from silentshorts.integrations import drive_inbox
from silentshorts.integrations.drive_inbox import Config, State, Watcher, is_video, output_name
from silentshorts.integrations.drive_rclone import (
    DriveFile, DriveLayout, Rclone, RcloneError, fetch_clip, parse_mod_time, subprocess_runner)

needs_rclone = pytest.mark.skipif(
    shutil.which("rclone") is None and not os.path.exists(os.path.expanduser("~/.local/bin/rclone")),
    reason="rclone binary not installed")


class Crash(BaseException):
    pass


class FakeApi:
    """The slice of the SilentShorts API the watcher talks to."""

    def __init__(self, out_dir, job_results=()):
        self.out_dir = out_dir
        self.results = list(job_results)
        self.jobs = {}
        self.uploads = []
        self.enqueues = []
        self.statuses = []
        self.down = False
        self.polls = 0
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        if self.down:
            raise httpx.ConnectError("down")
        path = request.url.path
        if path == "/api/process":
            body = request.read()
            name = body.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
            assert b'name="tweet_card"' not in body
            job_id = f"job{len(self.jobs) + 1}"
            outcome = self.results.pop(0) if self.results else "completed"
            self.jobs[job_id] = {"name": name, "outcome": outcome, "polls": 0, "fields": body}
            self.uploads.append(name)
            return httpx.Response(200, json={"job_id": job_id})
        if path.startswith("/api/status/"):
            job = self.jobs.get(path.rsplit("/", 1)[-1])
            if job is None:
                return httpx.Response(404)
            job["polls"] += 1
            if job["polls"] < 2:
                return httpx.Response(200, json={"status": "processing"})
            if job["outcome"] != "completed":
                return httpx.Response(200, json={"status": job["outcome"]})
            job_id = path.rsplit("/", 1)[-1]
            d = os.path.join(self.out_dir, job_id)
            os.makedirs(d, exist_ok=True)
            stem = os.path.splitext(job["name"])[0]
            with open(os.path.join(d, f"{stem}_clip_1.mp4"), "wb") as f:
                f.write(b"clip" * 10)
            with open(os.path.join(d, f"{stem}_metadata.json"), "w") as f:
                json.dump({"title": stem}, f)
            return httpx.Response(200, json={"status": "completed", "result": {"clips": [
                {"video_url": f"/videos/{job_id}/{stem}_clip_1.mp4?sig=x"}]}})
        if path == "/api/publish-queue/enqueue":
            self.enqueues.append(json.loads(request.content))
            return httpx.Response(200, json={"added": 1})
        if path == "/api/publish-queue/drive-status":
            self.statuses.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "rclone.conf"))
    monkeypatch.setenv("RCLONE_CONFIG_TESTDRIVE_TYPE", "local")
    monkeypatch.setenv("PATH", os.path.expanduser("~/.local/bin") + os.pathsep + os.environ.get("PATH", ""))
    drive = tmp_path / "drive"
    layout = DriveLayout(input=str(drive / "input_silentshorts"),
                         output=str(drive / "output_silentshorts"),
                         done=str(drive / "done_silentshorts"))
    (drive / "input_silentshorts").mkdir(parents=True)
    out = tmp_path / "api_output"
    cfg = Config(poll_seconds=0, min_age_seconds=0, job_poll_seconds=0, state_dir=str(tmp_path / "state"),
                 api_output_dir=str(out))

    def make(api=None, runner=None, **over):
        api = api or FakeApi(str(out))
        c = Config(**{**cfg.__dict__, **over})
        w = Watcher(c, Rclone("testdrive", runner=runner), layout, api.client, sleep=lambda s: None)
        return w, api

    def add(rel, data=b"x" * 100, age=3600):
        p = drive / "input_silentshorts" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        t = time.time() - age
        os.utime(p, (t, t))
        return p

    return SimpleNamespace(drive=drive, layout=layout, make=make, add=add, out=out, tmp=tmp_path)


def folder(rel, file_id=""):
    return output_name(DriveFile(path=rel, id=file_id, size=0, mod_time=datetime.now(timezone.utc)))


def drive_files(world, folder):
    root = world.drive / folder
    return sorted(str(p.relative_to(root)).replace(os.sep, "/") for p in root.rglob("*") if p.is_file()) if root.exists() else []


@needs_rclone
def test_nested_videos_are_processed_oldest_first_and_moved_keeping_their_path(world):
    world.add("later.mp4", age=100)
    world.add("shows/ep1/old.mov", age=5000)
    world.add("notes.txt")
    w, api = world.make()
    while w.poll_once():
        pass
    assert api.uploads == ["old.mov", "later.mp4"]
    assert drive_files(world, "done_silentshorts") == ["later.mp4", "shows/ep1/old.mov"]
    assert drive_files(world, "input_silentshorts") == ["notes.txt"]
    later, old = folder("later.mp4"), folder("shows/ep1/old.mov")
    assert drive_files(world, "output_silentshorts") == sorted([
        f"{later}/later_clip_1.mp4", f"{later}/later_metadata.json",
        f"{old}/old_clip_1.mp4", f"{old}/old_metadata.json"])
    first = api.enqueues[0]
    assert first["job_id"] == "job1"
    assert first["source"]["kind"] == "drive" and first["source"]["name"] == "old.mov"
    assert first["source"]["drive_output_path"].endswith(f"output_silentshorts/{old}")
    assert re.fullmatch(r"old-[0-9a-f]{6}", old)
    assert len(api.enqueues) == 2
    assert not os.path.exists(os.path.join(w.cfg.state_dir, "staging"))
    assert api.statuses[-1] == {"state": "idle", "current": None, "error": None}
    assert any(s["state"] == "processing" and s["current"] == "old.mov" for s in api.statuses)


@needs_rclone
def test_same_stem_in_different_folders_gets_separate_output_folders(world):
    world.add("a/movie.mp4", age=5000)
    world.add("b/movie.mp4", age=100)
    w, api = world.make()
    while w.poll_once():
        pass
    first, second = folder("a/movie.mp4"), folder("b/movie.mp4")
    assert first != second and first.startswith("movie-") and second.startswith("movie-")
    assert drive_files(world, "output_silentshorts") == sorted([
        f"{first}/movie_clip_1.mp4", f"{first}/movie_metadata.json",
        f"{second}/movie_clip_1.mp4", f"{second}/movie_metadata.json"])
    assert [e["source"]["drive_output_path"].rsplit("/", 1)[-1] for e in api.enqueues] == [first, second]


def test_the_suffix_comes_from_the_drive_id_when_there_is_one():
    assert folder("a/movie.mp4", "id-1") != folder("a/movie.mp4", "id-2")
    assert folder("a/movie.mp4", "id-1") == folder("b/movie.mp4", "id-1")
    assert folder("a/movie.mp4", "id-1") == folder("a/movie.mp4", "id-1")


@needs_rclone
def test_clip_options_come_from_env_and_no_tweet_card_is_sent(world):
    world.add("a.mp4")
    w, api = world.make(layout="split", target_clips="5")
    w.poll_once()
    fields = api.jobs["job1"]["fields"]
    assert b'name="layouts"' in fields and b"split" in fields
    assert b'name="target_clips"' in fields
    assert b"tweet_card" not in fields


@needs_rclone
def test_a_file_whose_size_changed_since_the_previous_poll_waits(world):
    world.add("grow.mp4", b"a" * 200)
    w, api = world.make()
    w._sizes = {"grow.mp4": 100}
    assert w.poll_once() is False
    assert api.uploads == []
    assert w.poll_once() is True
    assert api.uploads == ["grow.mp4"]


@needs_rclone
def test_a_file_younger_than_min_age_is_left_alone(world):
    world.add("fresh.mp4", age=5)
    world.add("aged.mp4", age=500)
    w, api = world.make(min_age_seconds=120)
    while w.poll_once():
        pass
    assert api.uploads == ["aged.mp4"]
    assert drive_files(world, "input_silentshorts") == ["fresh.mp4"]


class CrashOnce:
    def __init__(self, match):
        self.match, self.fired = match, False

    def __call__(self, argv):
        if not self.fired and self.match(list(argv)):
            self.fired = True
            raise Crash()
        return subprocess_runner(argv)


@needs_rclone
@pytest.mark.parametrize("where", ["clip_copy", "move"])
def test_a_crash_midway_converges_without_reprocessing_or_duplicates(world, where):
    world.add("sub/movie.mp4")
    if where == "clip_copy":
        match = lambda a: a[1] == "copyto" and "output_silentshorts" in a[-1]
    else:
        match = lambda a: a[1] == "moveto"
    w, api = world.make(runner=CrashOnce(match))
    with pytest.raises(Crash):
        w.poll_once()
    assert drive_files(world, "done_silentshorts") == []

    w2, _ = world.make(api=api)
    assert w2.poll_once() is True
    assert w2.poll_once() is False
    assert api.uploads == ["movie.mp4"]
    assert len(api.enqueues) == 1
    out = folder("sub/movie.mp4")
    assert drive_files(world, "output_silentshorts") == [f"{out}/movie_clip_1.mp4", f"{out}/movie_metadata.json"]
    assert drive_files(world, "done_silentshorts") == ["sub/movie.mp4"]
    assert drive_files(world, "input_silentshorts") == []


@needs_rclone
def test_a_crash_after_enqueue_does_not_enqueue_again(world):
    world.add("m.mp4")
    w, api = world.make(runner=CrashOnce(lambda a: a[1] == "moveto"))
    with pytest.raises(Crash):
        w.poll_once()
    assert len(api.enqueues) == 1
    w2, _ = world.make(api=api)
    w2.poll_once()
    assert len(api.enqueues) == 1
    assert drive_files(world, "done_silentshorts") == ["m.mp4"]


@needs_rclone
def test_a_failing_job_stays_in_input_and_is_quarantined_after_three_attempts(world):
    world.add("bad.mp4")
    world.add("good.mp4", age=10)
    api = FakeApi(str(world.out), job_results=["failed", "failed", "failed"])
    w, _ = world.make(api=api)
    for _ in range(3):
        assert w.poll_once() is False
    assert api.uploads == ["bad.mp4"] * 3
    entry = next(e for e in w.ledger.files.values() if e["path"] == "bad.mp4")
    assert entry["state"] == State.FAILED.value and entry["attempts"] == 3
    assert drive_files(world, "input_silentshorts") == ["bad.mp4", "good.mp4"]
    assert api.statuses[-1]["state"] == "error" and "bad.mp4" in api.statuses[-1]["error"]

    assert w.poll_once() is True
    assert api.uploads[-1] == "good.mp4"
    assert api.uploads.count("bad.mp4") == 3
    assert drive_files(world, "input_silentshorts") == ["bad.mp4"]
    w2, _ = world.make(api=api)
    assert w2.poll_once() is False
    assert api.uploads.count("bad.mp4") == 3


@needs_rclone
def test_attempts_survive_a_restart(world):
    world.add("bad.mp4")
    api = FakeApi(str(world.out), job_results=["failed"] * 3)
    for _ in range(3):
        w, _ = world.make(api=api)
        w.poll_once()
    assert api.uploads == ["bad.mp4"] * 3
    w, _ = world.make(api=api)
    assert w.poll_once() is False
    assert len(api.uploads) == 3


@needs_rclone
def test_api_outage_does_not_burn_attempts_or_crash(world):
    world.add("a.mp4")
    api = FakeApi(str(world.out))
    api.down = True
    w, _ = world.make(api=api)
    for _ in range(5):
        assert w.poll_once() is False
    entry = next(iter(w.ledger.files.values()))
    assert entry["attempts"] == 0 and entry["state"] != State.FAILED.value
    api.down = False
    assert w.poll_once() is True
    assert drive_files(world, "done_silentshorts") == ["a.mp4"]


@needs_rclone
def test_a_lost_job_is_resubmitted_as_a_new_attempt(world):
    world.add("a.mp4")
    api = FakeApi(str(world.out))
    w, _ = world.make(api=api, runner=CrashOnce(lambda a: a[1] == "copyto" and "output_silentshorts" in a[-1]))
    with pytest.raises(Crash):
        w.poll_once()
    shutil.rmtree(world.out)
    w2, _ = world.make(api=api)
    assert w2.poll_once() is False
    assert w2.poll_once() is True
    assert api.uploads == ["a.mp4", "a.mp4"]


@needs_rclone
def test_missing_input_folder_is_an_empty_inbox(world):
    shutil.rmtree(world.drive / "input_silentshorts")
    w, api = world.make()
    assert w.poll_once() is False
    assert api.uploads == []


@needs_rclone
def test_sigterm_style_stop_leaves_the_job_resumable(world):
    world.add("a.mp4")
    api = FakeApi(str(world.out))
    w, _ = world.make(api=api)
    w.sleep = lambda s: w.stop.set()
    assert w.poll_once() is False
    entry = next(iter(w.ledger.files.values()))
    assert entry["state"] == State.PROCESSING.value and entry["job_id"] == "job1"
    assert entry["attempts"] == 0
    w2, _ = world.make(api=api)
    w2.poll_once()
    assert api.uploads == ["a.mp4"]
    assert drive_files(world, "done_silentshorts") == ["a.mp4"]


def test_status_reports_never_break_the_loop(world):
    world.add("a.mp4")
    api = FakeApi(str(world.out))
    original = api.handle

    def handle(request):
        if request.url.path.endswith("drive-status"):
            raise httpx.ConnectError("nope")
        return original(request)
    api.client = httpx.Client(transport=httpx.MockTransport(handle))
    w, _ = world.make(api=api)
    assert w.poll_once() is True


class FakeRunner:
    def __init__(self, stdout="[]", returncode=0, stderr=""):
        self.calls = []
        self.proc = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    def __call__(self, argv):
        self.calls.append(list(argv))
        return self.proc


def test_lsjson_builds_the_command_and_parses_rows():
    rows = [{"Path": "a/b.mp4", "ID": "FILEID", "Size": 12, "ModTime": "2025-03-04T05:06:07.123456789Z"}]
    r = FakeRunner(json.dumps(rows))
    files = Rclone("gd", runner=r).lsjson("input_silentshorts")
    assert r.calls[0][:4] == ["rclone", "lsjson", "gd:input_silentshorts", "-R"]
    assert "--files-only" in r.calls[0]
    f = files[0]
    assert (f.path, f.name, f.id, f.size) == ("a/b.mp4", "b.mp4", "FILEID", 12)
    assert f.mod_time.year == 2025 and f.mod_time.microsecond == 123456


def test_lsjson_of_a_missing_folder_is_empty_and_other_errors_raise():
    assert Rclone(runner=FakeRunner(returncode=3)).lsjson("x") == []
    with pytest.raises(RcloneError):
        Rclone(runner=FakeRunner(returncode=1, stderr="boom")).lsjson("x")


def test_transfer_commands():
    r = FakeRunner()
    d = Rclone("gd", runner=r)
    d.copyto("a", "b")
    d.moveto("c", "d")
    d.copy("e", "f")
    assert [c[1:] for c in r.calls] == [["copyto", "a", "b"], ["moveto", "c", "d"], ["copy", "e", "f"]]


def test_fetch_clip_copies_to_dest(tmp_path):
    def runner(argv):
        open(argv[-1], "wb").write(b"v")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    d = Rclone("gd", runner=runner)
    local = fetch_clip("output_silentshorts/ep/clip1.mp4", str(tmp_path / "dest"), drive=d)
    assert local == os.path.join(str(tmp_path / "dest"), "clip1.mp4") and os.path.isfile(local)
    local2 = fetch_clip("output_silentshorts/ep/", str(tmp_path / "d2"), name="clip2.mp4", drive=d)
    assert os.path.basename(local2) == "clip2.mp4"


def test_parse_mod_time_handles_odd_input():
    assert parse_mod_time("2025-01-01T00:00:00Z").year == 2025
    assert parse_mod_time("garbage").year == 1970


def test_is_video_filters_extensions_and_done_output_folders():
    lay = DriveLayout()
    assert is_video("a/b.MP4", lay) and is_video("x.m4v", lay)
    assert not is_video("a/b.txt", lay)
    assert not is_video("done_silentshorts/b.mp4", lay)
    assert not is_video("x/output_silentshorts/b.mp4", lay)


def test_config_from_env_defaults_and_overrides():
    c = Config.from_env({})
    assert c.poll_seconds == 120 and c.min_age_seconds == 120 and c.api_base == "http://127.0.0.1:8000"
    c = Config.from_env({"DRIVE_POLL_SECONDS": "5", "DRIVE_MIN_AGE_SECONDS": "9", "PORT": "9001",
                         "DRIVE_LAYOUT": "fill", "DRIVE_TARGET_CLIPS": "4"})
    assert (c.poll_seconds, c.min_age_seconds, c.api_base, c.layout, c.target_clips) == (
        5, 9, "http://127.0.0.1:9001", "fill", "4")
    assert DriveLayout.from_env({"DRIVE_DONE": "d"}).done == "d"
    assert Rclone.from_env({}).remote == "gdrive"
