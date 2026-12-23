"""Background music: the real loudness of a mix, and a layer that survives every edit."""
import json
import os
import re
import shutil
import subprocess

import pytest

app_module = pytest.importorskip("silentshorts.api.app")
from starlette.testclient import TestClient  # noqa: E402

from silentshorts.api import clip_music  # noqa: E402
from silentshorts.render import music  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
JOB = "5a1f0c3e-0000-4000-8000-0000000000aa"


def ff(*args):
    res = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-y", *map(str, args)], capture_output=True)
    assert res.returncode == 0, res.stderr[-600:]
    return res.stderr.decode("utf-8", "replace")


def level(path, start=1.0, length=1.5):
    """Loudness in LUFS of a stretch, away from the fades: what a listener hears, so
    the same for one channel and for two."""
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", ff(
        "-ss", start, "-t", length, "-i", path, "-vn", "-af", "ebur128=framelog=quiet", "-f", "null", "-"))[-1])


def picture(path):
    """A checksum of the video stream."""
    got = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy", "-f", "md5", "-"],
                         capture_output=True).stdout
    assert got.startswith(b"MD5=")
    return got


def clip_file(path, sound="anullsrc=r=48000:cl=stereo", seconds=5):
    audio = ["-f", "lavfi", "-i", sound, "-c:a", "aac"] if sound else []
    ff("-f", "lavfi", "-i", f"testsrc=s=160x284:r=10:d={seconds}", *audio, "-t", seconds, "-pix_fmt", "yuv420p", path)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    clip_file(d / "silent.mp4")
    clip_file(d / "mute.mp4", sound=None)
    clip_file(d / "talk.mp4", sound="sine=f=300:r=48000")
    ff("-f", "lavfi", "-i", "sine=f=880:r=44100:d=2", "-af", "volume=-9dB", d / "quiet.mp3")
    ff("-f", "lavfi", "-i", "sine=f=880:r=44100:d=2", d / "loud.wav")
    ff("-f", "lavfi", "-i", "anullsrc=d=2", d / "nothing.wav")
    return d


# --- the mix ---------------------------------------------------------------------------
def test_the_percentage_is_the_loudness_whatever_the_song(media, tmp_path):
    heard = {}
    for song in ("quiet.mp3", "loud.wav"):
        info = music.prepare(str(media / song), str(tmp_path / "t.m4a"), 60)
        for percent in (100, 20, 10):
            music.mix(str(media / "silent.mp4"), str(tmp_path / "t.m4a"), str(tmp_path / "o.mp4"), percent, info["gain_db"])
            heard[song, percent] = level(tmp_path / "o.mp4")
        assert heard[song, 100] == pytest.approx(music.LUFS, abs=1.5)
    for song in ("quiet.mp3", "loud.wav"):
        assert heard[song, 10] - heard[song, 100] == pytest.approx(-20, abs=1.5)
        assert heard[song, 20] - heard[song, 10] == pytest.approx(6, abs=0.7)
    assert heard["quiet.mp3", 10] == pytest.approx(heard["loud.wav", 10], abs=0.7)


def test_the_voice_and_the_picture_stay_as_they_are(media, tmp_path):
    info = music.prepare(str(media / "loud.wav"), str(tmp_path / "t.m4a"), 60)
    music.mix(str(media / "talk.mp4"), str(tmp_path / "t.m4a"), str(tmp_path / "o.mp4"), 10, info["gain_db"])
    assert level(tmp_path / "o.mp4") == pytest.approx(level(media / "talk.mp4"), abs=0.7)
    assert picture(tmp_path / "o.mp4") == picture(media / "talk.mp4")


def test_a_short_song_loops_and_a_clip_without_sound_gets_music(media, tmp_path):
    info = music.prepare(str(media / "loud.wav"), str(tmp_path / "t.m4a"), 60)   # 2 s of song, 5 s of clip
    music.mix(str(media / "mute.mp4"), str(tmp_path / "t.m4a"), str(tmp_path / "o.mp4"), 50, info["gain_db"])
    assert level(tmp_path / "o.mp4", 2.5, 0.8) == pytest.approx(level(tmp_path / "o.mp4", 0.8, 0.8), abs=1)
    assert music._probe(str(tmp_path / "o.mp4"))[0] == pytest.approx(5, abs=0.15)


@pytest.mark.parametrize("raw, value", [(None, 10), ("", 10), ("15%", 15), (7.5, 7.5), ("100", 100)])
def test_volume(raw, value):
    assert music.volume(raw) == value


@pytest.mark.parametrize("raw", ["0", "101", "loud", "nan", -5, True])
def test_a_bad_volume_is_refused(raw):
    with pytest.raises(music.MusicError):
        music.volume(raw)


# --- the library and the clips over HTTP ---------------------------------------------------
@pytest.fixture
def web(media, tmp_path, monkeypatch):
    out = tmp_path / "output" / JOB
    out.mkdir(parents=True)
    (tmp_path / "uploads").mkdir()
    (tmp_path / "in").mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(clip_music, "IMPORT_DIR", str(tmp_path / "in"))
    shutil.copy(media / "talk.mp4", out / "m_clip_1.mp4")
    clip = {"start": 0.0, "end": 5.0, "video_url": f"/videos/{JOB}/m_clip_1.mp4"}
    (out / "m_metadata.json").write_text(json.dumps({"shorts": [clip], "transcript": {"language": "en", "segments": [
        {"start": 0.0, "end": 5.0, "text": "hi", "words": [{"word": "hi", "start": 1.0, "end": 1.5}]}]}}))
    monkeypatch.setitem(app_module.jobs, JOB, {"status": "completed", "logs": [], "result": {"clips": [dict(clip)]}})
    monkeypatch.setattr(app_module, "_rerender_locks", {})

    def burn(src, dst, *_a, **_k):
        shutil.copy(src, dst)
        return True
    monkeypatch.setattr(app_module, "_burn_caption_style", burn)
    monkeypatch.setattr(app_module, "add_hook_to_video", lambda src, text, dst, **k: shutil.copy(src, dst))
    client = TestClient(app_module.app, base_url="http://localhost:8010")
    client.out = out
    return client


def add_song(web, media, song="loud.wav", **data):
    with open(media / song, "rb") as f:
        r = web.post("/api/music", files={"file": (song, f)}, data=data)
    assert r.status_code == 200, r.text
    return r.json()


def served(web):
    clip = app_module.jobs[JOB]["result"]["clips"][0]
    saved = json.loads((web.out / "m_metadata.json").read_text())["shorts"][0]
    assert saved["video_url"] == clip["video_url"] and saved.get("music") == clip.get("music")
    name = os.path.basename(clip["video_url"])
    assert (web.out / name).exists() and len(re.findall(r"music_\d{13}_", name)) == bool(clip.get("music"))
    # What a restart would serve is what is served now.
    assert app_module._canonical_clip_file(str(web.out), "m", 0) == name
    return name


def post(web, path, **body):
    r = web.post(path, json={"job_id": JOB, "clip_index": 0, **body})
    assert r.status_code == 200, r.text
    assert os.path.basename(r.json()["new_video_url"]) == served(web)
    return served(web)


def test_library(web, media):
    song = add_song(web, media, name="  My   song ")
    assert song["name"] == "My song" and song["duration"] == pytest.approx(2, abs=0.2)
    assert [t["id"] for t in web.get("/api/music").json()["items"]] == [song["id"]]
    assert web.get(f"/api/music/{song['id']}/audio").content[4:8] == b"ftyp"
    assert "path" not in song and isinstance(song["gain_db"], float)
    assert web.delete(f"/api/music/{song['id']}").status_code == 200
    assert web.get(f"/api/music/{song['id']}/audio").status_code == 404
    assert os.listdir(clip_music.folder()) == ["index.json"]


@pytest.mark.parametrize("name, content, code", [("nothing.wav", None, 415), ("a.txt", b"x", 415), ("a.mp3", b"not sound", 415)])
def test_files_without_sound_are_refused(web, media, name, content, code):
    body = content if content is not None else (media / name).read_bytes()
    r = web.post("/api/music", files={"file": (name, body)})
    assert r.status_code == code and r.json()["detail"]
    assert web.get("/api/music").json()["items"] == []


def test_a_link_adds_its_sound(web, media, monkeypatch):
    from silentshorts.pipeline import main

    async def fine(url):
        return None
    asked = {}

    def download(url, work, **kw):
        asked.update(kw)
        return shutil.copy(media / "loud.wav", os.path.join(work, "a.wav")), "Nice song"
    monkeypatch.setattr(app_module, "_validate_source_url", fine)
    monkeypatch.setattr(app_module, "DISABLE_YOUTUBE_URL", False)
    monkeypatch.setattr(main, "download_youtube_video", download)
    r = web.post("/api/music", data={"url": "https://youtu.be/x"})
    assert r.status_code == 200 and r.json()["name"] == "Nice song"
    assert asked["audio_only"] and asked["cap_minutes"] == 15


def test_the_import_folder(web, media):
    shutil.copy(media / "loud.wav", os.path.join(clip_music.IMPORT_DIR, "From server.wav"))
    with open(os.path.join(clip_music.IMPORT_DIR, "bad.mp3"), "w") as f:
        f.write("no")
    assert web.post("/api/music/import").json() == {"imported": ["From server.wav"], "skipped": ["bad.mp3"]}
    assert os.listdir(clip_music.IMPORT_DIR) == ["bad.mp3"]
    assert [t["name"] for t in web.get("/api/music").json()["items"]] == ["From server"]


def test_music_stays_the_last_layer_through_edits(web, media):
    song = add_song(web, media)
    first = post(web, "/api/clip/music", music_id=song["id"], volume=10)
    low = level(web.out / first, 1, 1.5)
    assert first.endswith("_m_clip_1.mp4")
    captioned = post(web, "/api/subtitle", input_filename=first)
    assert re.fullmatch(r"music_\d{13}_subtitled_\d+_m_clip_1\.mp4", captioned)
    hooked = post(web, "/api/hook", input_filename=captioned, text="Look")
    assert re.fullmatch(r"music_\d{13}_subtitled_\d+_hooked_\d+_m_clip_1\.mp4", hooked)
    plain = post(web, "/api/subtitle/remove")          # without input_filename: the clip as it is
    assert re.fullmatch(r"music_\d{13}_hooked_\d+_m_clip_1\.mp4", plain)
    post(web, "/api/clip/music", volume=60)             # the same track, louder
    assert app_module.jobs[JOB]["result"]["clips"][0]["music"]["volume"] == 60
    again = post(web, "/api/clip/music", volume=10)
    assert level(web.out / again, 1, 1.5) == pytest.approx(low, abs=0.3)
    assert re.fullmatch(r"hooked_\d+_m_clip_1\.mp4", post(web, "/api/clip/music"))


def test_a_hook_does_not_bring_captions_to_a_clip_without_them(web, media):
    song = add_song(web, media)
    name = post(web, "/api/clip/music", music_id=song["id"])
    assert re.fullmatch(r"music_\d{13}_hooked_\d+_m_clip_1\.mp4", post(web, "/api/hook", input_filename=name, text="x"))
    assert app_module.jobs[JOB]["result"]["clips"][0]["music"]["volume"] == 10


def test_a_deleted_track_stays_in_the_clips_that_have_it(web, media):
    song = add_song(web, media)
    post(web, "/api/clip/music", music_id=song["id"])
    web.delete(f"/api/music/{song['id']}")
    post(web, "/api/subtitle")
    post(web, "/api/clip/music", volume=30)
    r = web.post("/api/clip/music", json={"job_id": JOB, "clip_index": 0, "music_id": song["id"]})
    assert r.status_code == 404


def test_music_is_never_stacked_when_the_file_below_is_gone(web, media):
    song = add_song(web, media)
    name = post(web, "/api/clip/music", music_id=song["id"])
    os.remove(web.out / "m_clip_1.mp4")
    for body in ({"volume": 50}, {}):
        r = web.post("/api/clip/music", json={"job_id": JOB, "clip_index": 0, **body})
        assert r.status_code == 409 and "no longer" in r.json()["detail"]
    assert os.path.basename(app_module.jobs[JOB]["result"]["clips"][0]["video_url"]) == name


def test_refusals(web, media):
    def code(**body):
        return web.post("/api/clip/music", json={"job_id": JOB, "clip_index": 0, **body}).status_code
    song = add_song(web, media)
    assert code(music_id="nope") == 404 and code(music_id=song["id"], volume=300) == 400
    assert code(volume=20) == 409 and code(music_id=song["id"], clip_index=4) == 404
    app_module.jobs[JOB]["status"] = "processing"
    assert code(music_id=song["id"]) == 409


# --- a new job --------------------------------------------------------------------------------
def test_a_job_carries_its_music_to_the_pipeline(web, media, monkeypatch):
    song = add_song(web, media)
    monkeypatch.setattr(app_module, "_enqueue_job", lambda j: None)
    monkeypatch.setattr(app_module.llm_backend, "active", lambda: True)
    monkeypatch.setattr(app_module, "MIN_SOURCE_SECONDS", 0)

    def job(**fields):
        return web.post("/api/process", files={"file": ("v.mp4", (media / "talk.mp4").read_bytes())},
                        data={"acknowledged": "true", **fields})
    r = job(music_id=song["id"], music_volume="15")
    assert r.status_code == 200, r.text
    ours = app_module.jobs.pop(r.json()["job_id"])
    raw = ours["env"][music.ENV]
    assert json.loads(raw)["volume"] == 15
    monkeypatch.setenv(music.ENV, raw)
    name, record = music.for_job(str(web.out), "m_clip_1.mp4")
    assert music.is_mixed(name) and record == {"id": song["id"], "name": "loud", "volume": 15, "gain_db": record["gain_db"]}
    assert job(music_id="nope").status_code == 404 and job(music_id=song["id"], music_volume="0").status_code == 400
    monkeypatch.delenv(music.ENV)
    plain = app_module.jobs.pop(job().json()["job_id"])
    assert music.ENV not in plain["env"]


def test_a_job_whose_track_is_gone_still_delivers(web, monkeypatch, capsys):
    monkeypatch.setenv(music.ENV, json.dumps({"id": "x", "name": "n", "volume": 10, "gain_db": 0, "path": "/gone"}))
    assert music.for_job(str(web.out), "m_clip_1.mp4") == ("m_clip_1.mp4", None)
    assert "music skipped" in capsys.readouterr().out
