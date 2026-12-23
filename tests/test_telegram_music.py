"""Background music in the intake bot: the panel row, link and file intake, /music,
the button under a finished clip, /cut, and (last) the same against the real routes."""
import asyncio
import json
import os
import shutil
from datetime import timedelta

import httpx
import pytest

pytest.importorskip("silentshorts.api.app")   # first: clip_music alone is a circular import
from silentshorts.api import clip_music  # noqa: E402
from silentshorts.integrations import telegram_bot as tb  # noqa: E402
from test_music import JOB as REAL_JOB  # noqa: E402
from test_google_accounts import F as DRIVE  # noqa: E402
from test_google_accounts import drive_on, tick  # noqa: E402
from test_google_accounts import rig as drive_rig  # noqa: E402,F401  (fixture)
from test_music import media, web  # noqa: E402,F401  (fixtures)
from test_telegram_bot import (CHAT, JOB, KEY, N8N, SECRET, TOKEN, Rig, _every_button, cb, form, kb_datas,  # noqa: E402
                               last_json, msg, multipart_fields, ok, press, run, send, status)

SONG, OTHER = "c" * 32, "d" * 32
TRACKS = {"items": [{"id": SONG, "name": "Nice song", "duration": 61.0},
                    {"id": OTHER, "name": "Rain", "duration": 12.0}]}
MB = 1024 * 1024


@pytest.fixture
def rig(tmp_path):
    return library(Rig(tmp_path))


def library(r, tracks=TRACKS):
    r.routes["GET /api/music"] = httpx.Response(200, json=tracks)
    r.routes["POST /api/music/import"] = httpx.Response(200, json={"imported": [], "skipped": []})
    return r


def panel_s(r, mid="7"):
    return r.bot.data["panels"][str(CHAT)][mid]["s"]


def keyboard(r, method="editMessageReplyMarkup"):
    return [b for row in last_json(r, method)["reply_markup"]["inline_keyboard"] for b in row]


def toast(r):
    return last_json(r, "answerCallbackQuery").get("text")


def open_panel(r):
    send(r, msg("https://youtu.be/abc"))


# --- the panel ----------------------------------------------------------------------
def test_the_menu_picks_a_track_and_a_volume_and_the_job_gets_them(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j-music"})
    open_panel(rig)
    assert "Music: off" in rig.texts()[-1]
    assert any(b["text"] == "Music: off" for b in keyboard(rig, "sendMessage"))
    press(rig, "m:mus")
    assert len(rig.named("POST /api/music/import")) == 1
    assert [b["text"] for b in keyboard(rig)] == [
        "✓ Off", "Nice song", "Rain", "🔗 Send a link", "📤 Send a file", "5%", "✓ 10%", "15%", "20%", "30%",
        "50%", "⌨️ Type a number", "« Back"]
    press(rig, f"mu:{SONG}")
    assert toast(rig) == "Picked Nice song."
    assert "Music: Nice song, 10%" in last_json(rig, "editMessageText")["text"]
    assert "✓ Nice song" in [b["text"] for b in keyboard(rig, "editMessageText")]
    press(rig, "mv:20")
    assert panel_s(rig)["mvol"] == 20 and panel_s(rig)["music"] == {"id": SONG, "name": "Nice song"}
    press(rig, "mv:999")
    assert panel_s(rig)["mvol"] == 20
    press(rig, "go")
    body = form(rig.named("POST /api/process")[0])
    assert body["music_id"] == SONG and body["music_volume"] == "20"
    assert rig.bot.data["job_settings"]["j-music"]["music"]["id"] == SONG


def test_off_again_sends_no_music_fields(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j"})
    open_panel(rig)
    press(rig, f"mu:{SONG}", "mu:off", "go")
    assert not {"music_id", "music_volume"} & set(form(rig.named("POST /api/process")[0]))


@pytest.mark.parametrize("typed, stored", [("12.5 %", 12.5), ("1", 1), ("100", 100)])
def test_a_typed_volume(rig, typed, stored):
    open_panel(rig)
    press(rig, "sw:mv")
    send(rig, msg(typed))
    assert panel_s(rig)["mvol"] == stored
    assert rig.texts()[-1] == f"Music volume set to {stored}%."


@pytest.mark.parametrize("typed", ["0", "101", "-3", "loud", "nan"])
def test_a_bad_typed_volume_changes_nothing(rig, typed):
    open_panel(rig)
    press(rig, "sw:mv")
    send(rig, msg(typed))
    assert panel_s(rig)["mvol"] == 10 and "from 1 to 100" in rig.texts()[-1]


@pytest.mark.parametrize("music, volume", [
    ("x", "abc"), (5, 0), ({"id": "zz", "name": "n"}, 101), ({"id": None}, True),
    ({"name": "no id"}, float("nan")), ([SONG], [10]), (None, 10 ** 400), ({"id": SONG + "0"}, {"v": 1})])
def test_bad_stored_values_fall_back(music, volume):
    s = tb.clean_settings({"music": music, "mvol": volume})
    assert s["music"] is None and s["mvol"] == 10
    assert not {"music_id", "music_volume"} & set(tb.form_fields(s))


def test_a_panel_from_before_the_feature_still_works(rig):
    open_panel(rig)
    s = panel_s(rig)
    del s["music"], s["mvol"]
    press(rig, "s:n:5")
    assert "Music: off" in last_json(rig, "editMessageText")["text"]
    press(rig, "m:mus")
    assert "✓ 10%" in [b["text"] for b in keyboard(rig)]
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j"})
    panel_s(rig).pop("mvol", None)
    panel_s(rig)["music"] = {"id": SONG, "name": "Nice song"}
    press(rig, "go")
    assert form(rig.named("POST /api/process")[0])["music_volume"] == "10"


def test_an_unreachable_library_is_said(rig):
    rig.routes["GET /api/music"] = httpx.Response(500, json={"detail": "boom"})
    open_panel(rig)
    press(rig, "m:mus")
    assert toast(rig) == "Could not read the music: boom"


# --- receiving a link or a file -------------------------------------------------------
def adds(r, name="Added"):
    r.routes["POST /api/music"] = httpx.Response(200, json={"id": OTHER, "name": name, "duration": 3.0})
    return r


@pytest.mark.parametrize("button", ["sw:ml", "sw:mf"])
def test_a_link_while_waiting_for_music_adds_it_and_starts_no_job(rig, button):
    adds(rig)
    open_panel(rig)
    press(rig, button)
    send(rig, msg("here https://youtu.be/song"))
    assert form(rig.named("POST /api/music")[0]) == {"url": "https://youtu.be/song"}
    assert rig.named("POST /api/process") == [] and len(rig.bot.data["panels"][str(CHAT)]) == 1
    assert panel_s(rig)["music"] == {"id": OTHER, "name": "Added"}
    assert "Adding the music" in rig.texts()[-2]
    assert rig.texts()[-1] == "Music added and chosen: Added (saved in /music)."
    assert "✓ Rain" in [b["text"] for b in keyboard(rig, "editMessageText")]   # the menu again


@pytest.mark.parametrize("extra, name, ext", [
    ({"audio": {"file_id": "f", "title": "Song, Pt. 2", "performer": "Artist", "file_name": "x.mp3"}},
     "Artist - Song, Pt. 2", ".mp3"),
    ({"audio": {"file_id": "f", "file_name": "गाना.m4a"}}, "गाना", ".m4a"),
    ({"voice": {"file_id": "f", "mime_type": "audio/ogg"}}, "Voice message", ".oga"),
    ({"document": {"file_id": "f", "file_name": "beat.flac", "mime_type": "application/octet-stream"}},
     "beat", ".flac"),
    ({"video": {"file_id": "f", "file_name": "clip.mp4"}}, "clip", ".mp4")])
def test_a_file_is_added_with_its_name(rig, extra, name, ext):
    adds(rig, name)
    path = "voice/file_1.oga" if "voice" in extra else f"music/f{ext}"
    rig.routes["getFile"] = ok({"file_path": path})
    rig.routes[path.rsplit("/", 1)[1]] = httpx.Response(200, content=b"SOUND")
    open_panel(rig)
    press(rig, "sw:mf")
    send(rig, msg(**extra))
    sent = rig.named("POST /api/music")[0]
    assert multipart_fields(sent) == {"name": name.encode(), "file": b"SOUND"}
    assert f'filename="telegram{ext}"'.encode() in sent.content
    assert panel_s(rig)["music"]["id"] == OTHER
    assert len(rig.bot.data["panels"][str(CHAT)]) == 1       # a video here opened no job panel


@pytest.mark.parametrize("extra", [{"audio": {"file_id": "f", "file_size": 21 * MB}},
                                   {"video": {"file_id": "f", "file_size": 21 * MB}}])
def test_over_20_mb_is_refused_with_the_other_ways(rig, extra):
    open_panel(rig)
    press(rig, "sw:mf")
    send(rig, msg(**extra))
    assert "over 20 MB" in rig.texts()[-1] and "link" in rig.texts()[-1] and "web app" in rig.texts()[-1]
    assert rig.named("getFile") == [] and rig.named("POST /api/music") == []


@pytest.mark.parametrize("update", [msg("hello"), msg(photo=[{"file_id": "p"}]),
                                    msg(document={"file_id": "d", "file_name": "a.pdf"})])
def test_something_else_while_waiting_for_music(rig, update):
    open_panel(rig)
    press(rig, "sw:mf")
    send(rig, update)
    assert rig.texts()[-1].startswith("That is not a music file or a link")
    assert rig.named("POST /api/music") == [] and rig.named("POST /api/process") == []


def test_a_command_ends_the_wait(rig):
    open_panel(rig)
    press(rig, "sw:ml")
    send(rig, msg("/presets"))
    assert rig.bot.data["awaiting"] == {} and rig.named("POST /api/music") == []


def test_a_refused_track_says_why(rig):
    rig.routes["POST /api/music"] = httpx.Response(409, json={"detail": "The library holds at most 50 tracks."})
    open_panel(rig)
    press(rig, "sw:ml")
    send(rig, msg("https://youtu.be/song"))
    assert rig.texts()[-1] == "Could not add that music: The library holds at most 50 tracks."
    assert panel_s(rig)["music"] is None


# --- /music ---------------------------------------------------------------------------
def test_music_lists_imports_and_deletes_after_a_confirm(rig):
    rig.routes["POST /api/music/import"] = httpx.Response(200, json={"imported": ["a.mp3"], "skipped": []})
    send(rig, msg("/music"))
    text = rig.texts()[-1]
    assert "Imported from the folder: a.mp3" in text and "1. Nice song (1:01)" in text
    assert "copyright claim on YouTube" in text
    assert [b["callback_data"] for b in keyboard(rig, "sendMessage")] == [
        f"md:{SONG}", f"md:{OTHER}", "ma:ml", "ma:mf"]
    rig.routes[f"DELETE /api/music/{SONG}"] = httpx.Response(200, json={"success": True})
    press(rig, f"md:{SONG}")
    assert kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]) == [
        f"my:{SONG}", "mn:"]
    press(rig, "mn:")
    assert rig.named(f"DELETE /api/music/{SONG}") == []
    press(rig, f"md:{SONG}", f"my:{SONG}", "my:../../etc")
    assert len(rig.named(f"DELETE /api/music/{SONG}")) == 1
    assert [c.method for c in rig.calls if c.method == "DELETE"] == ["DELETE"]


def test_music_adds_without_a_job_panel(rig):
    adds(rig)
    press(rig, "ma:ml")
    send(rig, msg("https://youtu.be/song"))
    assert rig.named("POST /api/process") == [] and rig.bot.data["panels"].get(str(CHAT), {}) == {}
    assert rig.texts()[-2] == "Music added: Added." and rig.texts()[-1].startswith("Music (tap")


# --- presets, Drive, a track that is gone -----------------------------------------------
def test_a_preset_keeps_the_music_and_says_when_the_track_is_gone(rig):
    open_panel(rig)
    press(rig, f"mu:{SONG}", "mv:15", "sv")
    send(rig, msg("calm"))
    assert rig.bot.data["presets"][str(CHAT)]["calm"]["music"]["id"] == SONG
    send(rig, msg("/preset_default calm"))
    open_panel(rig)
    assert "Music: Nice song, 15%" in rig.texts()[-1]
    library(rig, {"items": []})
    open_panel(rig)
    assert "Music: off" in rig.texts()[-1] and "Nice song is no longer in the library" in rig.texts()[-1]
    press(rig, "l:calm")
    assert "no longer in the library" in last_json(rig, "editMessageText")["text"]


def test_a_track_deleted_before_start_asks_first(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j"})
    open_panel(rig)
    press(rig, f"mu:{SONG}")
    library(rig, {"items": []})
    press(rig, "go")
    assert rig.named("POST /api/process") == [] and "That track is gone" in toast(rig)
    assert "no longer in the library" in last_json(rig, "editMessageText")["text"]
    press(rig, "go")
    assert "music_id" not in form(rig.named("POST /api/process")[0])


def test_drive_settings_carry_the_music_and_survive_a_deleted_track(rig):
    send(rig, msg("/drive"))
    press(rig, "s:lay:tweet_card", "m:mus", f"mu:{SONG}", "mv:5")
    assert "Music: Nice song, 5%" in last_json(rig, "editMessageText")["text"]
    press(rig, "go")
    job = rig.bot.drive_job_options()
    assert job["music_id"] == SONG and job["music_volume"] == "5"

    async def check(options):
        async with rig.client() as c:
            return await rig.bot.checked_music(c, options)
    assert run(check(job)) == job
    library(rig, {"items": []})
    send(rig, msg("/drive"))
    assert "Nice song is no longer in the library" in rig.texts()[-1]
    out = run(check(job))
    assert "music_id" not in out and "music_volume" not in out and out["layouts"] == "tweet_card"
    assert "made without it" in rig.texts()[-1]
    assert "music_id" not in rig.bot.drive_job_options()


@pytest.mark.parametrize("tracks, expected", [(TRACKS, SONG), ({"items": []}, None)])
def test_the_drive_watcher_starts_videos_with_music_that_still_exists(drive_rig, tracks, expected):
    drive_on(drive_rig)
    library(drive_rig, tracks)
    drive_rig.bot.data["queue"]["drive_settings"] = {"music": {"id": SONG, "name": "Nice song"}, "mvol": 5}
    drive_rig.google.add("a.mp4", DRIVE["input"])
    assert tick(drive_rig)
    job = next(iter(drive_rig.jobs.values()))
    assert job.get("music_id") == expected and job.get("music_volume") == (expected and "5")
    assert drive_rig.google.tree(DRIVE["failed"]) == []


def test_one_drive_video_gets_the_chosen_music(rig):
    async def go():
        async with rig.client() as c:
            await rig.bot._open_panel(c, CHAT, {"drive_file": {"id": "file1", "file_name": "v.mp4"}})
    run(go())
    press(rig, f"mu:{SONG}", "go")
    assert rig.bot.data["queue"]["drive_asked"][0]["options"]["music_id"] == SONG


# --- finished clips -----------------------------------------------------------------------
class Server:
    """A finished job whose clips take music, as /api/clip/music and /api/status do."""

    def __init__(self, r, clips=3, job=JOB):
        self.r, self.job, self.bodies = r, job, []
        self.clips = [{"video_url": f"/videos/{job}/c{i}.mp4", "video_title_for_youtube_short": f"T{i}"}
                      for i in range(clips)]
        self.refuse = {}
        library(r)
        r.routes[f"GET /api/status/{job}"] = lambda req: status("completed", [dict(c) for c in self.clips])
        r.routes["POST /api/clip/music"] = self.post
        for i in range(clips):
            self.file(f"/videos/{job}/c{i}.mp4", f"PLAIN{i}")
        r.bot.jobs[str(CHAT)] = [job]

    def file(self, url, text):
        self.r.routes[f"GET {url}"] = httpx.Response(200, content=text.encode())

    def post(self, req):
        body = json.loads(req.content)
        self.bodies.append(body)
        i = body["clip_index"]
        if i in self.refuse:
            return httpx.Response(409, json={"detail": self.refuse[i]})
        clip, n = self.clips[i], len(self.bodies)
        if "music_id" in body:
            clip["music"] = {"id": body["music_id"], "name": "Nice song", "volume": body["volume"]}
        elif "volume" in body:
            clip["music"] = {**clip["music"], "volume": body["volume"]}
        else:
            clip.pop("music", None)
        clip["video_url"] = f"/videos/{self.job}/v{n}.mp4"
        self.file(clip["video_url"], f"VERSION{n}")
        return httpx.Response(200, json={"new_video_url": clip["video_url"], "music": clip.get("music")})

    def videos(self):
        return [multipart_fields(c)["video"] for c in self.r.named("sendVideo")]


def finished(tmp_path, delivered=2, track=True, **kw):
    r = Rig(tmp_path, send_files=True, n8n_url=N8N, n8n_secret=SECRET, **kw)
    server = Server(r)
    s = tb.clean_settings({"music": {"id": SONG, "name": "Nice song"}} if track else {})
    r.bot.data["job_settings"][JOB] = s

    async def go():
        async with r.client() as c:
            for i in range(delivered):
                await r.bot._deliver(c, CHAT, i, server.clips[i], JOB)
    run(go())
    return r, server


def test_music_command_changes_the_volume_of_a_job(tmp_path):
    r, server = finished(tmp_path)
    server.clips[0]["music"] = {"id": OTHER, "name": "Rain", "volume": 10}
    r.bot.data["clips"][KEY].update(title="My title", state="scheduled", at="2030-01-01T00:00:00+00:00")
    r.calls.clear()
    send(r, msg(f"/music {JOB[:8]} 15%"))
    assert server.bodies == [
        {"job_id": JOB, "clip_index": 0, "volume": 15},               # its own track, at another volume
        {"job_id": JOB, "clip_index": 1, "music_id": SONG, "volume": 15},
        {"job_id": JOB, "clip_index": 2, "music_id": SONG, "volume": 15}]
    assert server.videos() == [b"VERSION1", b"VERSION2"]              # the third is still behind Show more
    rec = r.bot.data["clips"][KEY]
    assert rec["title"] == "My title" and rec["state"] == "scheduled" and rec["at"]
    assert r.texts()[-1] == f"Music at 15% on 3 clips of job {JOB[:8]}."
    assert r.bot.data["job_settings"][JOB]["mvol"] == 15


def test_music_command_off_then_on_again_and_one_clip(tmp_path):
    r, server = finished(tmp_path)
    send(r, msg(f"/music {JOB[:8]} 20"))
    send(r, msg(f"/music {JOB[:8]} off"))
    assert server.bodies[-1] == {"job_id": JOB, "clip_index": 2}
    assert r.texts()[-1] == f"Music removed from 3 clips of job {JOB[:8]}."
    assert r.bot.data["job_settings"][JOB]["music_off"] is True
    send(r, msg(f"/music {JOB[:8]} off"))
    assert r.texts()[-1] == "There is no music to remove."
    server.bodies.clear()
    r.calls.clear()
    send(r, msg(f"/music {JOB[:8]} 3 30"))                            # an unsent clip, asked for by number
    assert server.bodies == [{"job_id": JOB, "clip_index": 2, "music_id": SONG, "volume": 30}]
    assert len(server.videos()) == 1 and f"{JOB}:2" in r.bot.data["clips"]
    assert r.bot.data["job_settings"][JOB]["music_off"] is True       # one clip does not change the job


def test_an_unsent_clip_asked_for_by_number_is_split_first(tmp_path):
    r, server = finished(tmp_path, delivered=0)
    r.bot.data["job_settings"][JOB].update(spl="on", src={"id": OTHER, "name": "Gameplay"})

    def split(req):
        server.clips[1]["video_url"] = f"/videos/{JOB}/split.mp4"
        server.file(server.clips[1]["video_url"], "SPLIT+MUSIC")
        return httpx.Response(200, json={"new_video_url": server.clips[1]["video_url"]})
    r.routes["POST /api/clip/split"] = split
    send(r, msg(f"/music {JOB[:8]} 2 15"))
    assert len(r.named("POST /api/clip/split")) == 1 and server.videos() == [b"SPLIT+MUSIC"]


def test_music_command_without_a_track_and_with_a_refusal(tmp_path):
    r, server = finished(tmp_path, track=False)
    server.clips[0]["music"] = {"id": SONG, "name": "Nice song", "volume": 10}
    server.clips[1]["music"] = {"id": SONG, "name": "Nice song", "volume": 10}
    server.refuse[0] = "The version of this clip without music is no longer on the server."
    send(r, msg(f"/music {JOB[:8]} 25"))
    assert r.texts()[-1].splitlines() == [
        f"Music at 25% on 1 clip of job {JOB[:8]}.",
        "Clip 1: The version of this clip without music is no longer on the server.",
        "Clip 3 has no music yet: choose a track with its 🎵 Music button."]


@pytest.mark.parametrize("text, said", [
    ("/music {j}", "Usage: /music"), ("/music {j} 1 2 3", "Usage: /music"), ("/music {j} 0 10", "Usage: /music"),
    ("/music {j} 300", "from 1 to 100"), ("/music {j} loud", "from 1 to 100"), ("/music zzz 10", "No such job")])
def test_music_command_refusals(tmp_path, text, said):
    r, server = finished(tmp_path, delivered=0)
    send(r, msg(text.format(j=JOB[:8])))
    assert said in r.texts()[-1] and server.bodies == []


def test_the_music_button_of_a_clip(tmp_path):
    r, server = finished(tmp_path)
    r.routes["sendMessage"] = ok({"message_id": 50})
    assert f"mc:{KEY}" in [b["callback_data"] for row in r.bot.clip_keyboard(JOB, 0, r.bot.data["clips"][KEY])
                           for b in row]
    press(r, f"mc:{KEY}")
    assert last_json(r, "sendMessage")["text"].startswith("Music for clip 1: T0\nNow: off")
    assert {"mu:off", f"mu:{SONG}", "sw:ml", "sw:mf", "mv:10", "sw:mv", "go", "x"} <= {
        b["callback_data"] for b in keyboard(r, "sendMessage")}

    def on(data, mid=50):
        async def go():
            await r.bot.handle_update(cb(data, mid=mid))
            while r.bot._tasks:
                await asyncio.gather(*list(r.bot._tasks))
        run(go())
    on("go")
    assert toast(r) is None and server.bodies == []                   # nothing to add or remove
    assert "has no music" in last_json(r, "editMessageText")["text"]

    press(r, f"mc:{KEY}")
    on("s:cap:off")                                                   # not a button of this panel
    on("m:")
    on(f"mu:{SONG}")
    on("mv:30")
    assert server.bodies == []                                        # nothing until Send
    r.calls.clear()
    on("go")
    assert server.bodies == [{"job_id": JOB, "clip_index": 0, "music_id": SONG, "volume": 30}]
    assert server.videos() == [b"VERSION1"]
    assert last_json(r, "editMessageText")["text"].endswith("✅ Music: Nice song, 30%")

    library(r, {"items": []})                                         # the track is deleted afterwards
    press(r, f"mc:{KEY}")
    on("mv:5")
    on("go")
    assert server.bodies[-1] == {"job_id": JOB, "clip_index": 0, "volume": 5}

    press(r, f"mc:{KEY}")
    on("mu:off")
    on("go")
    assert server.bodies[-1] == {"job_id": JOB, "clip_index": 0}

    r.bot.data["clips"][KEY]["state"] = "uploaded"
    before = len(r.named("sendMessage"))
    press(r, f"mc:{KEY}")
    assert "on its way to YouTube" in toast(r) and len(r.named("sendMessage")) == before


def test_a_link_from_the_clip_panel_is_chosen_there(tmp_path):
    r, server = finished(tmp_path)
    adds(r)
    r.routes["sendMessage"] = ok({"message_id": 50})
    press(r, f"mc:{KEY}")
    run(r.bot.handle_update(cb("sw:ml", mid=50)))
    send(r, msg("https://youtu.be/song"))
    assert panel_s(r, "50")["music"] == {"id": OTHER, "name": "Added"}
    assert server.bodies == [] and "Music: Added, 10%" in last_json(r, "editMessageText")["text"]


def cut_route(server):
    def cut(req):
        server.clips.append({"video_url": f"/videos/{JOB}/cut.mp4", "video_title_for_youtube_short": "Cut"})
        server.file(f"/videos/{JOB}/cut.mp4", "CUT")
        return httpx.Response(200, json={"new_video_url": f"/videos/{JOB}/cut.mp4", "clip_index": 3,
                                         "start": 80, "end": 125})
    server.r.routes["POST /api/clip/cut"] = cut


def test_a_cut_gets_the_music_of_its_job(tmp_path):
    r, server = finished(tmp_path, delivered=0)
    r.bot.data["job_settings"][JOB]["mvol"] = 25
    cut_route(server)
    send(r, msg(f"/cut {JOB[:8]} 1:20-2:05"))
    assert server.bodies == [{"job_id": JOB, "clip_index": 3, "music_id": SONG, "volume": 25}]
    assert server.videos() == [b"VERSION1"]


def test_a_cut_after_music_off_has_none(tmp_path):
    r, server = finished(tmp_path, delivered=0)
    cut_route(server)
    send(r, msg(f"/music {JOB[:8]} off"))
    send(r, msg(f"/cut {JOB[:8]} 1:20-2:05"))
    assert server.bodies == [] and server.videos() == [b"CUT"]


def test_a_cut_whose_music_fails_is_still_sent(tmp_path):
    r, server = finished(tmp_path, delivered=0)
    server.refuse[3] = "That track is not in the music library."
    cut_route(server)
    send(r, msg(f"/cut {JOB[:8]} 1:20-2:05"))
    assert server.videos() == [b"CUT"]
    caption = multipart_fields(r.named("sendVideo")[0])["caption"].decode()
    assert "No background music: That track is not in the music library." in caption


def test_a_queued_clip_uploads_the_version_it_has_at_upload_time(tmp_path):
    r, server = finished(tmp_path, delivered=1)
    now = r.bot.now()
    r.bot.data["clips"][KEY].update(state="scheduled", at=(now + timedelta(hours=1)).isoformat())
    send(r, msg(f"/music {JOB[:8]} 1 15"))                            # changed after it was queued
    r.routes["POST /webhook/abc-secret-path"] = httpx.Response(200, json={"ok": True, "youtube_url": "y"})
    r.bot.now = lambda: now + timedelta(hours=2)

    async def go():
        await r.bot.run_due()
        while r.bot._tasks:
            await asyncio.gather(*list(r.bot._tasks))
    run(go())
    assert multipart_fields(r.named("POST /webhook/abc-secret-path")[0])["video"] == b"VERSION1"


def test_callback_data_fits_64_bytes(tmp_path):
    r = Rig(tmp_path, n8n_url=N8N, n8n_secret=SECRET)
    job = "0123456789abcdef0123456789abcdef0123"
    s = tb.clean_settings({"music": {"id": "f" * 32, "name": "é" * 64}})
    items = [{"id": c * 32, "name": "é" * 120} for c in "0123456789abcdef"]
    boards = [r.bot.music_keyboard(s, items, [tb._btn("b", "m:")]),
              r.bot.clip_keyboard(job, 99, {"state": ""}), r.bot.clip_keyboard(job, 99, {"state": "scheduled"})]
    buttons = [b for board in boards for row in board for b in row] + _every_button(r.bot, job)
    assert any(b["callback_data"] == f"mc:{job}:99" for b in buttons)
    for b in buttons:
        assert len(b["callback_data"].encode()) <= 64, b
    assert len(f"my:{'f' * 32}") <= 64


def test_the_extensions_are_the_ones_the_server_takes():
    assert tb.MUSIC_EXT == clip_music.EXTENSIONS


# --- against the real routes ---------------------------------------------------------------
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_bot_and_the_real_routes(web, media, tmp_path):
    """Telegram is faked; SilentShorts is the app itself, with real ffmpeg."""
    app = httpx.ASGITransport(app=web.app)
    videos, said, posted = [], [], []

    async def handle(req):
        if "api.telegram.org" in req.url.host:
            name = req.url.path.rsplit("/", 1)[-1]
            if name == "getFile":
                return ok({"file_path": "music/loud.wav"})
            if name == "loud.wav":
                return httpx.Response(200, content=(media / "loud.wav").read_bytes())
            if name == "sendVideo":
                videos.append(multipart_fields(req)["video"])
            if name in ("sendMessage", "editMessageText"):
                said.append(json.loads(req.content)["text"])
            return ok({"message_id": 7})
        if req.url.path.startswith("/videos/"):   # the static mount points at the real output folder
            return httpx.Response(200, content=(web.out / os.path.basename(req.url.path)).read_bytes())
        response = await app.handle_async_request(req)
        if req.url.path.startswith("/api/clip/music"):
            posted.append(response.status_code)
        return response

    bot = tb.IntakeBot("http://localhost:8010", TOKEN, {CHAT},
                       lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)),
                       str(tmp_path / "state.json"))
    bot.jobs[str(CHAT)] = [REAL_JOB]
    bot.data["job_settings"][REAL_JOB] = tb.clean_settings({})

    async def go(update):
        await bot.handle_update(update)
        while bot._tasks:
            await asyncio.gather(*list(bot._tasks))

    def current():
        return web.get(f"/api/status/{REAL_JOB}").json()["result"]["clips"][0]

    async def story():
        await go(msg(f"/clips {REAL_JOB[:8]}"))
        await go(msg("/music"))
        await go(cb("ma:mf"))
        await go(msg(audio={"file_id": "f", "title": "Beep", "performer": "Me"}))
        await go(cb(f"mc:{REAL_JOB}:0"))
        track = web.get("/api/music").json()["items"][0]
        await go(cb(f"mu:{track['id']}"))
        await go(cb("go"))
        assert current()["music"]["volume"] == 10 and current()["music"]["name"] == "Me - Beep"
        await go(msg(f"/music {REAL_JOB[:8]} 30"))
        assert current()["music"]["volume"] == 30
        web.delete(f"/api/music/{track['id']}")
        await go(msg(f"/music {REAL_JOB[:8]} 1 20"))
        assert current()["music"]["volume"] == 20
        await go(msg(f"/music {REAL_JOB[:8]} off"))
        assert "music" not in current()

    asyncio.run(story())
    assert posted == [200, 200, 200, 200]
    assert len(videos) == 5 and len(set(videos)) == 4     # plain, three music versions, plain again
    assert videos[0] == videos[-1]
    assert said[-1] == f"Music removed from 1 clip of job {REAL_JOB[:8]}."
