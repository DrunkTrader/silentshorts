"""Drive videos run from Telegram: /slots, /drive, notices, file protection, clean-up."""
import json
from datetime import timedelta

import httpx
import pytest

from silentshorts.integrations import publish_queue as pq
from silentshorts.integrations import telegram_bot as tb
from test_publish_queue import CHAT, CLIP, HOOK, JOB, NOW0, UUID, Rig, api, key, run  # noqa: F401
from test_telegram_queue import press, say, sent, shown, toast

FOLDER = "1AbC_def-9"
SRC = {"kind": "drive", "name": "holiday.mp4", "drive_file_id": "f1", "drive_folder_id": FOLDER}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("PUBLISH_SLOTS", "YOUTUBE_DAILY_CAP", "YOUTUBE_DEFAULT_PRIVACY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    pq.unregister(r.bot)


def add(rig, n=2, src=SRC, **kw):
    out = run(pq.enqueue(JOB, src, [CLIP] * n, **kw))
    return out


def keeps(rig):
    """{clip index: hours it is protected for}, from the last keep of each clip."""
    out = {}
    for c in rig.calls:
        if c.url.path.endswith("/keep"):
            i = c.url.path.split("/")[-2]
            out[i] = None if c.method == "DELETE" else (
                pq.parse_when(json.loads(c.content)["until"]) - NOW0).total_seconds() / 3600
    return out


# --- /slots -----------------------------------------------------------------------
def test_slots_from_telegram_are_used_for_the_next_clips(rig, monkeypatch):
    monkeypatch.setenv("PUBLISH_SLOTS", "10:00")
    say(rig, "/slots 18:30, 8:00")
    assert "Publish times: 08:00, 18:30 (UTC)" in rig.sent_text()[-1]
    assert add(rig, 1, auto_schedule=True)["scheduled"][0]["publish_at"] == NOW0.replace(hour=18, minute=30).isoformat()
    say(rig, "/slots default")
    assert "Publish times: 10:00" in rig.sent_text()[-1]


@pytest.mark.parametrize("text", ["noon", "25:00", "9", "," * 3])
def test_a_wrong_slot_changes_nothing(rig, text):
    say(rig, "/slots 07:00")
    say(rig, f"/slots {text}")
    assert "For example: /slots 09:00 14:00 19:00" in rig.sent_text()[-1]
    assert pq.settings()["slots"] == ["07:00"]


def test_more_slots_than_the_daily_cap_is_said(rig):
    say(rig, "/slots " + " ".join(f"{h:02}:00" for h in range(8, 16)))
    assert "At most 6 uploads a day" in rig.sent_text()[-1]


def test_settings_accept_either_key(rig):
    assert pq.set_settings({"slots": ["09:15"]})["slots"] == ["09:15"]
    assert pq.set_settings({"default_privacy": "public"})["slots"] == ["09:15"]
    with pytest.raises(pq.BadValue):
        pq.set_settings({})


# --- /drive -----------------------------------------------------------------------
def test_drive_settings_are_saved_and_offered_to_the_workflow(rig):
    assert pq.view()["drive_job"] == {}
    say(rig, "/drive")
    text, buttons = shown(rig)
    assert text.startswith("Google Drive videos:") and "YouTube privacy" not in text
    assert not {"m:spl", "m:ts", "m:priv"} & set(buttons) and "go" in buttons
    press(rig, "s:lay:tweet_card", mid=7)
    assert "m:tc" in shown(rig)[1]
    press(rig, "s:n:5", mid=7)
    press(rig, "go", mid=7)
    assert toast(rig) == "Saved."
    assert not [c for c in rig.calls if c.url.path == "/api/process"]   # nothing is started
    job = pq.view()["drive_job"]
    assert job["layouts"] == "tweet_card" and job["target_clips"] == "5"
    say(rig, "/drive")
    assert "Layout: tweet card" in shown(rig)[0]


def test_a_preset_with_split_screen_does_not_leak_into_drive_videos(rig):
    rig.bot.data["presets"][str(CHAT)] = {"p": {**tb.DEFAULTS, "spl": "on", "src": {"id": "a" * 32, "name": "x"}}}
    say(rig, "/drive")
    press(rig, "l:p", mid=7)
    press(rig, "go", mid=7)
    assert rig.bot.data["queue"]["drive_settings"]["spl"] == "off"


# --- notices ----------------------------------------------------------------------
def test_the_chat_hears_about_a_drive_video(rig):
    run(pq.drive_report({"state": "processing", "current": "a.mp4", "notify": True}))
    run(pq.drive_report({"state": "error", "current": "a.mp4", "error": "no clips were found", "notify": True}))
    said = rig.sent_text()
    assert "Making clips from a.mp4" in said[0] and "no clips were found" in said[1]
    run(pq.drive_report({"state": "processing", "current": "a.mp4"}))   # the rclone watcher stays quiet
    assert len(rig.sent_text()) == 2


def test_new_clips_link_to_their_drive_folder_and_say_what_is_missing(rig):
    add(rig, 2, drive_copies=2)
    assert f"https://drive.google.com/drive/folders/{FOLDER}" in rig.sent_text()[-1]
    run(pq.enqueue("job-two", SRC, [CLIP, CLIP], drive_copies=1))
    assert "Only 1 of 2 could be saved" in rig.sent_text()[-1]


@pytest.mark.parametrize("answer, said", [
    ({"ok": True, "youtube_url": "https://youtu.be/V"}, "✅ On YouTube (private)"),
    ({"ok": False, "error": "YouTube: Forbidden"}, "⚠️ Upload failed")])
def test_a_drive_clip_reports_its_upload(rig, answer, said):
    add(rig, 1)
    rig.routes["POST /upload"] = httpx.Response(200, json=answer)

    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert said in rig.sent_text()[-1]


# --- the files stay until the clip is published --------------------------------------
def test_waiting_and_failed_drive_clips_keep_their_files(rig):
    add(rig, 2)
    assert keeps(rig) == {"0": 1464, "1": 1464}                      # 61 days, the most the API allows

    async def go():
        await pq.patch(key(0), {"publish_at": (NOW0 + timedelta(days=3)).isoformat()})
        assert keeps(rig)["0"] == 96                                 # the day after its time
        await pq.patch(key(0), {"action": "unschedule"})
        assert keeps(rig)["0"] == 1464
        rig.routes["POST /upload"] = httpx.Response(200, json={"ok": False, "error": "x"})
        await pq.patch(key(0), {"action": "upload_now"})
        await rig.settle()
        assert keeps(rig)["0"] == 1464                               # for the retry
        await pq.patch(key(1), {"action": "skip"})
        assert keeps(rig)["1"] is None
    run(go())


def test_an_uploaded_clip_frees_its_file(rig):
    add(rig, 1)

    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert keeps(rig)["0"] is None


# --- Drive clean-up -----------------------------------------------------------------
def states(rig, *names):
    for i, name in enumerate(names):
        rig.bot.data["clips"][key(i)]["state"] = name
    return [f["folder_id"] for f in pq.drive_cleanup()["folders"]]


def test_a_folder_is_cleaned_only_when_its_video_is_published(rig):
    add(rig, 2)
    assert states(rig, "uploaded", "scheduled") == []
    assert states(rig, "uploaded", "failed") == []
    assert states(rig, "skipped", "skipped") == []       # nothing was published
    assert states(rig, "uploaded", "skipped") == [FOLDER]
    assert states(rig, "uploaded", "uploaded") == [FOLDER]


def test_two_videos_with_one_name_are_separate(rig):
    add(rig, 1)
    run(pq.enqueue("job-two", {**SRC, "drive_folder_id": "other"}, [CLIP]))
    assert states(rig, "uploaded") == [FOLDER]


def test_clean_up_is_reported_once(api, rig):
    client, _ = api
    add(rig, 1)
    states(rig, "uploaded")
    assert client.get("/api/publish-queue/drive-cleanup").json() == {
        "folders": [{"folder_id": FOLDER, "name": "holiday.mp4"}]}
    assert client.post("/api/publish-queue/drive-cleaned", json={"folder_id": FOLDER}).json() == {"ok": True}
    assert "holiday.mp4 is published" in rig.sent_text()[-1]
    assert client.get("/api/publish-queue/drive-cleanup").json() == {"folders": []}
    assert client.post("/api/publish-queue/drive-cleaned", json={"folder_id": FOLDER}).status_code == 404


def test_clips_without_a_folder_are_never_cleaned(rig):
    add(rig, 1, src={**SRC, "drive_folder_id": None})
    assert states(rig, "uploaded") == []


@pytest.mark.parametrize("bad", ["../x", "a b", "https://drive.google.com/x"])
def test_a_folder_id_is_checked(rig, bad):
    with pytest.raises(pq.BadValue):
        add(rig, 1, src={**SRC, "drive_folder_id": bad})


def test_enqueue_over_http_carries_the_folder(api, rig):
    client, _ = api
    client.post("/api/publish-queue/enqueue", json={"job_id": UUID, "source": SRC, "drive_copies": 2})
    assert {i["source"]["drive_folder_id"] for i in client.get("/api/publish-queue").json()["items"]} == {FOLDER}


def test_help_fits_in_one_message_and_names_the_commands():
    assert len(tb.HELP + tb.NO_UPLOAD) < 4096
    assert "/slots" in tb.HELP and "/drive" in tb.HELP


assert sent and HOOK   # helpers shared with the other queue tests
