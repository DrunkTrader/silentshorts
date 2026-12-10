"""The publish queue's typed view, state machine, privacy resolver and daily cap."""
from datetime import datetime, timedelta, timezone

import pytest

from silentshorts.integrations import publish_queue as pq

NOW = datetime(2030, 5, 1, 23, 59, tzinfo=timezone.utc)


@pytest.mark.parametrize("state, action, target", [
    ("pending", "schedule", "scheduled"), ("scheduled", "schedule", "scheduled"),
    ("scheduled", "unschedule", "pending"), ("pending", "skip", "skipped"),
    ("scheduled", "skip", "skipped"), ("failed", "skip", "skipped"),
    ("failed", "retry", "pending"), ("pending", "upload_now", "uploading"),
    ("scheduled", "start", "uploading"), ("uploading", "succeed", "uploaded"),
    ("uploading", "fail", "failed"), ("uploading", "interrupt", "failed"),
    ("failed", "upload_now", "uploading"),
])
def test_legal_moves(state, action, target):
    assert pq.next_state(state, action) == target


def test_every_other_move_is_refused():
    legal = {(s, a) for a, (froms, _) in pq.TRANSITIONS.items() for s in froms}
    for state in pq.STATES:
        for action in pq.TRANSITIONS:
            if (state, action) not in legal:
                with pytest.raises(pq.BadTransition):
                    pq.next_state(state, action)
    for action in ("schedule", "skip", "upload_now", "unschedule", "retry"):
        for terminal in ("uploaded", "skipped", "uploading"):
            with pytest.raises(pq.BadTransition):
                pq.next_state(terminal, action)


def test_legacy_empty_state_is_pending():
    rec = {"state": ""}
    assert pq.state_of(rec) == "pending" and pq.state_of({}) == "pending"
    assert pq.move(rec, "skip") == "skipped" and rec["state"] == "skipped"


def test_walk_checks_each_step():
    assert pq.walk("failed", ["retry", "schedule"]) == "scheduled"
    with pytest.raises(pq.BadTransition):
        pq.walk("failed", ["schedule"])


def test_item_view_normalises_a_bot_record():
    rec = {"i": 2, "title": "T", "state": "", "youtube_url": "https://youtu.be/X (kept private)",
           "forced_private": True, "requested_privacy": "public", "link": "https://x/y.mp4",
           "source": {"kind": "drive", "name": "a.mp4", "drive_output_path": "o/a/1.mp4"}}
    item = pq.Item.of("job-1:2", rec, {}, "unlisted").json()
    assert item["id"] == "job-1:2" and item["job_id"] == "job-1" and item["clip_index"] == 2
    assert item["state"] == "pending" and item["privacy"] is None
    assert item["effective_privacy"] == "unlisted" and item["category_id"] == "22"
    assert item["youtube_url"] == "https://youtu.be/X" and item["forced_private"] is True
    assert item["source"] == {"kind": "drive", "name": "a.mp4", "drive_file_id": None,
                              "drive_output_path": "o/a/1.mp4"}
    assert item["video_url"] == "https://x/y.mp4" and item["tags"] == []


def test_privacy_order_own_then_saved_then_job_then_env(monkeypatch):
    monkeypatch.delenv("YOUTUBE_DEFAULT_PRIVACY", raising=False)
    assert pq.resolve_privacy({}, {}, None) == "private"
    monkeypatch.setenv("YOUTUBE_DEFAULT_PRIVACY", "unlisted")
    assert pq.resolve_privacy({}, {}, None) == "unlisted"
    assert pq.resolve_privacy({}, {}, "public") == "public"
    assert pq.resolve_privacy({}, {"default_privacy": "private"}, "public") == "private"
    assert pq.resolve_privacy({"privacy": "public"}, {"default_privacy": "private"}, None) == "public"
    assert pq.default_privacy({"default_privacy": "bogus"}) == "unlisted"


def test_category_default_from_env(monkeypatch):
    monkeypatch.setenv("YOUTUBE_CATEGORY_ID", "24")
    assert pq.default_category() == "24"
    monkeypatch.setenv("YOUTUBE_CATEGORY_ID", "x")
    assert pq.default_category() == "22"


def test_daily_cap_counts_per_utc_day_and_resets(monkeypatch):
    monkeypatch.delenv("YOUTUBE_DAILY_CAP", raising=False)
    queue = {}
    assert [pq.reserve_upload(queue, NOW) for _ in range(6)] == [None] * 6
    why = pq.reserve_upload(queue, NOW)
    assert "6 per UTC day" in why and "00:00 UTC" in why
    assert pq.uploads_today(queue, NOW) == 6
    assert pq.reserve_upload(queue, NOW + timedelta(minutes=2)) is None
    assert queue["uploads"] == {"2030-05-02": 1}


def test_daily_cap_is_configurable(monkeypatch):
    monkeypatch.setenv("YOUTUBE_DAILY_CAP", "2")
    queue = {}
    assert pq.reserve_upload(queue, NOW) is None and pq.reserve_upload(queue, NOW) is None
    assert pq.reserve_upload(queue, NOW) is not None
    monkeypatch.setenv("YOUTUBE_DAILY_CAP", "nope")
    assert pq.daily_cap() == 6


@pytest.mark.parametrize("raw", [None, "x", {"kind": "ftp"}, {"kind": "drive", "name": 3},
                                 {"kind": "drive", "drive_output_path": "/abs/a.mp4"},
                                 {"kind": "drive", "drive_output_path": "a/../../b.mp4"}])
def test_bad_sources_are_refused(raw):
    with pytest.raises(pq.BadValue):
        pq.Source.parse(raw)


def test_source_parse_trims():
    s = pq.Source.parse({"kind": "web", "name": "  clip  "})
    assert s == pq.Source(kind="web", name="clip")


def test_validation_helpers():
    assert pq.clean_title("  <b>Hi</b>   there ") == "bHi/b there"
    for bad in ("", "   ", "x" * 101, 5, None):
        with pytest.raises(pq.BadValue):
            pq.clean_title(bad)
    assert pq.parse_tags(["#a", " b ", "a", ""]) == ["a", "b"]
    for bad in ("a", [1], ["x"] * 31 + ["y"] * 0 and [str(i) for i in range(31)]):
        with pytest.raises(pq.BadValue):
            pq.parse_tags(bad)
    assert pq.parse_privacy(None) is None and pq.parse_privacy("public") == "public"
    with pytest.raises(pq.BadValue):
        pq.parse_privacy("friends")
    with pytest.raises(pq.BadValue):
        pq.parse_default_privacy(None)
    assert pq.parse_when("2030-01-01T10:00:00Z") == datetime(2030, 1, 1, 10, tzinfo=timezone.utc)
    assert pq.parse_when("2030-01-01T10:00:00+02:00").hour == 8
    assert pq.parse_when("2030-01-01T10:00:00").tzinfo is not None
    for bad in ("soon", 5, None):
        with pytest.raises(pq.BadValue):
            pq.parse_when(bad)


# --- the bot behind the facade ----------------------------------------------------
import asyncio
import json
import sys
import types

import httpx

from silentshorts.integrations import telegram_bot as tb

CHAT = 42
JOB = "job-abc"
HOOK = "http://hook.invalid/upload"
NOW0 = datetime(2030, 5, 1, 10, 0, tzinfo=timezone.utc)
CLIP = {"video_url": f"/videos/{JOB}/a.mp4", "video_title_for_youtube_short": "Big title",
        "video_description_for_instagram": "Watch #ai #clips #ai"}


class Rig:
    def __init__(self, tmp_path, **kw):
        self.calls, self.routes, self.clock = [], {}, [NOW0]
        kw.setdefault("n8n_url", HOOK)
        kw.setdefault("n8n_secret", "hook-secret-value")
        self.bot = tb.IntakeBot("http://127.0.0.1:9", "1:tok", {CHAT},
                                lambda: httpx.AsyncClient(transport=httpx.MockTransport(self._handle)),
                                str(tmp_path / "state.json"), send_files=False, **kw)
        self.bot.now = lambda: self.clock[0]
        self.routes[f"GET /api/status/{JOB}"] = httpx.Response(200, json={"result": {"clips": [CLIP]}})
        self.routes[f"GET /videos/{JOB}/a.mp4"] = httpx.Response(200, content=b"MP4DATA")
        self.routes[f"POST /upload"] = httpx.Response(200, json={"ok": True, "youtube_url": "https://youtu.be/V"})
        pq.register(self.bot)

    def _handle(self, req):
        self.calls.append(req)
        key = req.url.path.split("/")[-1] if "api.telegram.org" in req.url.host else f"{req.method} {req.url.path}"
        return self.routes.get(key) or httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    def uploads(self):
        return [c for c in self.calls if c.url.path == "/upload"]

    def sent_text(self):
        return [json.loads(c.content)["text"] for c in self.calls
                if c.url.path.endswith("/sendMessage")]

    async def settle(self):
        while self.bot._tasks:
            await asyncio.gather(*list(self.bot._tasks))


def form_of(req):
    boundary = req.headers["content-type"].split("boundary=")[1].encode()
    out = {}
    for part in req.content.split(b"--" + boundary)[1:-1]:
        head, _, val = part.strip(b"\r\n").partition(b"\r\n\r\n")
        out[head.split(b'name="')[1].split(b'"')[0].decode()] = val.decode(errors="replace")
    return out


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    pq.unregister(r.bot)


def drive(path="out/a/1.mp4"):
    return {"kind": "drive", "name": "a.mp4", "drive_file_id": "f1", "drive_output_path": path}


def run(coro):
    return asyncio.run(coro)


def key(i=0):
    return f"{JOB}:{i}"


def test_facade_is_off_without_a_bot():
    assert not pq.running()
    with pytest.raises(pq.BotOff):
        pq.view()


def test_enqueue_adds_pending_items_once_and_tells_the_chats(rig):
    async def go():
        assert await pq.enqueue(JOB, drive(), [CLIP, {**CLIP, "video_title_for_youtube_short": "B"}]) == 2
        assert await pq.enqueue(JOB, drive(), [CLIP, CLIP]) == 0
    run(go())
    items = {i["id"]: i for i in pq.view()["items"]}
    assert set(items) == {key(0), key(1)}
    first = items[key(0)]
    assert first["state"] == "pending" and first["privacy"] is None and first["attempts"] == 0
    assert first["tags"] == ["ai", "clips"] and first["category_id"] == "22"
    assert first["source"]["drive_output_path"] == "out/a/1.mp4"
    assert len(rig.sent_text()) == 1 and "2 new clips" in rig.sent_text()[0]
    assert tb.IntakeBot("x", "t", {1}, lambda: None, str(rig.bot.state_path)).data["clips"][key(0)]["state"] == "pending"


def test_enqueue_validates(rig):
    with pytest.raises(pq.BadValue):
        run(pq.enqueue("../x", drive(), [CLIP]))
    with pytest.raises(pq.BadValue):
        run(pq.enqueue(JOB, {"kind": "nope"}, [CLIP]))
    assert pq.view()["items"] == [] and rig.sent_text() == []


def seed(rig, n=1, **kw):
    run(pq.enqueue(JOB, drive(), [CLIP] * 1 if n == 1 else [{**CLIP, "video_title_for_youtube_short": f"T{i}"} for i in range(n)]))
    rig.calls.clear()
    rig.bot.data["clips"][key()].update(kw)


def test_patch_schedule_edit_unschedule_skip(rig):
    seed(rig)
    when = (NOW0 + timedelta(hours=3)).isoformat()
    async def go():
        item = await pq.patch(key(), {"action": "schedule", "publish_at": when, "title": " New  title ",
                                      "privacy": "unlisted", "tags": ["x", "#y"], "description": "d"})
        assert item["state"] == "scheduled" and item["publish_at"] == when
        assert item["title"] == "New title" and item["privacy"] == "unlisted" and item["tags"] == ["x", "y"]
        later = (NOW0 + timedelta(hours=5)).isoformat()
        assert (await pq.patch(key(), {"publish_at": later}))["publish_at"] == later
        assert (await pq.patch(key(), {"action": "unschedule"}))["state"] == "pending"
        assert (await pq.patch(key(), {"privacy": None}))["privacy"] is None
        assert (await pq.patch(key(), {"action": "skip"}))["state"] == "skipped"
    run(go())


def test_patch_errors(rig):
    seed(rig)
    soon = (NOW0 + timedelta(hours=3)).isoformat()
    cases = [("nope", {"title": "x"}, pq.NotFound),
             (key(), {"action": "explode"}, pq.BadValue), (key(), {"color": "red"}, pq.BadValue),
             (key(), {"privacy": "friends"}, pq.BadValue), (key(), {"title": ""}, pq.BadValue),
             (key(), {"action": "schedule"}, pq.BadValue),
             (key(), {"action": "schedule", "publish_at": "soon"}, pq.BadValue),
             (key(), {"action": "schedule", "publish_at": (NOW0 - timedelta(hours=1)).isoformat()}, pq.BadValue),
             (key(), {"action": "unschedule"}, pq.BadTransition),
             (key(), {"action": "retry"}, pq.BadTransition),
             (key(), {"action": "skip", "publish_at": soon}, pq.BadValue),
             ([], {}, pq.NotFound)]
    async def go():
        for k, body, err in cases:
            with pytest.raises(err):
                await pq.patch(k if isinstance(k, str) else key(9), body)
        with pytest.raises(pq.BadValue):
            await pq.patch(key(), [])
    run(go())
    rec = rig.bot.data["clips"][key()]
    assert rec["state"] == "pending" and rec["title"] == "Big title"


def test_a_failed_patch_changes_nothing(rig):
    seed(rig)
    async def go():
        with pytest.raises(pq.BadTransition):
            await pq.patch(key(), {"title": "Changed", "action": "unschedule"})
    run(go())
    assert rig.bot.data["clips"][key()]["title"] == "Big title"


def test_uploaded_and_uploading_items_are_frozen(rig):
    seed(rig, state="uploaded")
    async def go():
        for body in ({"title": "x"}, {"action": "skip"}, {"action": "upload_now"}, {"action": "retry"}):
            with pytest.raises(pq.BadTransition):
                await pq.patch(key(), body)
    run(go())


def test_retry_goes_pending_or_scheduled(rig):
    seed(rig, state="failed", error="boom")
    when = (NOW0 + timedelta(hours=2)).isoformat()
    async def go():
        item = await pq.patch(key(), {"action": "retry"})
        assert item["state"] == "pending" and item["error"] is None
        rig.bot.data["clips"][key()]["state"] = "failed"
        item = await pq.patch(key(), {"action": "retry", "publish_at": when})
        assert item["state"] == "scheduled" and item["publish_at"] == when
    run(go())


def test_upload_now_runs_the_upload_and_records_the_outcome(rig):
    seed(rig)
    async def go():
        item = await pq.patch(key(), {"action": "upload_now"})
        assert item["state"] == "uploading" and item["attempts"] == 1
        await rig.settle()
    run(go())
    item = pq.get_item(key())
    assert item["state"] == "uploaded" and item["youtube_url"] == "https://youtu.be/V"
    assert item["forced_private"] is False and item["requested_privacy"] == "private"
    f = form_of(rig.uploads()[0])
    assert f["video"] == "MP4DATA" and f["category"] == "22" and "language" not in f
    assert f["title"] == "Big title" and f["tags"] == "ai,clips" and f["privacy"] == "private"


def test_upload_now_refused_when_uploads_are_off(tmp_path):
    r = Rig(tmp_path, n8n_url="")
    try:
        seed(r)
        with pytest.raises(pq.BadTransition, match="off"):
            run(pq.patch(key(), {"action": "upload_now"}))
    finally:
        pq.unregister(r.bot)


def test_language_is_sent_when_set(rig):
    seed(rig, language="pt-BR", category_id="10")
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    f = form_of(rig.uploads()[0])
    assert f["language"] == "pt-BR" and f["category"] == "10"


def test_default_privacy_is_resolved_when_the_upload_fires(rig):
    seed(rig)
    when = (NOW0 + timedelta(hours=1)).isoformat()
    async def go():
        item = await pq.patch(key(), {"action": "schedule", "publish_at": when})
        assert item["effective_privacy"] == "private"
        assert pq.set_settings({"default_privacy": "public"})["default_privacy"] == "public"
        assert pq.get_item(key())["effective_privacy"] == "public"
        rig.clock[0] = NOW0 + timedelta(hours=2)
        await rig.bot.run_due()
        await rig.settle()
    run(go())
    assert form_of(rig.uploads()[0])["privacy"] == "public"
    assert pq.get_item(key())["state"] == "uploaded"


def test_own_privacy_beats_the_default(rig):
    seed(rig, privacy="unlisted")
    pq.set_settings({"default_privacy": "public"})
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert form_of(rig.uploads()[0])["privacy"] == "unlisted"


def test_forced_private_is_recorded_and_warned(rig, caplog):
    seed(rig, privacy="public")
    rig.routes["POST /upload"] = httpx.Response(200, json={
        "ok": True, "youtube_url": "https://youtu.be/V (YouTube kept it private)",
        "forced_private": True, "requested_privacy": "public", "privacy": "private"})
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    with caplog.at_level("WARNING", logger="telegram_bot"):
        run(go())
    item = pq.get_item(key())
    assert item["forced_private"] is True and item["requested_privacy"] == "public"
    assert item["youtube_url"] == "https://youtu.be/V"
    assert pq.settings()["forced_private_seen"] is True
    assert any("private" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)


def test_failed_upload_keeps_the_error(rig):
    seed(rig)
    rig.routes["POST /upload"] = httpx.Response(200, json={"ok": False, "error": "quota"})
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    item = pq.get_item(key())
    assert item["state"] == "failed" and item["error"] == "quota" and item["attempts"] == 1


def test_daily_cap_refuses_manual_uploads(rig, monkeypatch):
    monkeypatch.setenv("YOUTUBE_DAILY_CAP", "2")
    seed(rig, n=3)
    async def go():
        for i in (0, 1):
            await pq.patch(key(i), {"action": "upload_now"})
        with pytest.raises(pq.BadTransition, match="Daily upload limit"):
            await pq.patch(key(2), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert pq.settings()["uploads_today"] == 2 and pq.get_item(key(2))["state"] == "pending"
    rig.clock[0] = NOW0 + timedelta(days=1)
    assert pq.settings()["uploads_today"] == 0


def test_the_telegram_button_respects_the_cap(rig, monkeypatch):
    monkeypatch.setenv("YOUTUBE_DAILY_CAP", "1")
    seed(rig, n=2)
    async def go():
        assert rig.bot.begin_upload(key(0)) is None
        assert "Daily upload limit" in rig.bot.begin_upload(key(1))
        await rig.settle()
    run(go())
    assert rig.bot.data["clips"][key(1)]["state"] == "pending"


def test_scheduler_holds_scheduled_clips_over_the_cap_and_says_so_once(rig, monkeypatch):
    monkeypatch.setenv("YOUTUBE_DAILY_CAP", "1")
    seed(rig, n=3)
    rig.routes[f"GET /api/status/{JOB}"] = httpx.Response(200, json={"result": {"clips": [CLIP] * 3}})
    when = (NOW0 + timedelta(hours=1)).isoformat()
    async def go():
        for i in range(3):
            await pq.patch(key(i), {"action": "schedule", "publish_at": when})
        rig.calls.clear()
        rig.clock[0] = NOW0 + timedelta(hours=2)
        for _ in range(3):
            await rig.bot.run_due()
        await rig.settle()
    run(go())
    states = [pq.get_item(key(i))["state"] for i in range(3)]
    assert states.count("uploaded") == 1 and states.count("scheduled") == 2
    assert len(rig.uploads()) == 1
    assert sum("Daily upload limit" in t for t in rig.sent_text()) == 1
    rig.clock[0] = NOW0 + timedelta(days=1, hours=2)
    async def next_day():
        await rig.bot.run_due()
        await rig.settle()
    run(next_day())
    assert [pq.get_item(key(i))["state"] for i in range(3)].count("uploaded") == 2


def test_run_due_fires_only_scheduled_items(rig):
    seed(rig, n=2)
    async def go():
        await pq.patch(key(0), {"action": "schedule", "publish_at": (NOW0 + timedelta(hours=1)).isoformat()})
        rig.clock[0] = NOW0 + timedelta(hours=2)
        await rig.bot.run_due()
        await rig.settle()
    run(go())
    assert pq.get_item(key(0))["state"] == "uploaded" and pq.get_item(key(1))["state"] == "pending"
    assert len(rig.uploads()) == 1


def test_stale_uploading_becomes_failed_interrupted_at_startup(rig):
    seed(rig, n=2)
    rig.bot.data["clips"][key(0)]["state"] = "uploading"
    assert rig.bot.reconcile() == 1
    item = pq.get_item(key(0))
    assert item["state"] == "failed" and item["error"] == "interrupted"
    assert pq.get_item(key(1))["state"] == "pending"
    assert rig.bot.reconcile() == 0


def test_run_reconciles_and_registers_then_unregisters(tmp_path):
    r = Rig(tmp_path)
    pq.unregister(r.bot)
    seed_rec = {"i": 0, "title": "t", "state": "uploading"}
    r.bot.data["clips"][key()] = seed_rec
    stop = asyncio.Event()
    seen = {}
    async def go():
        task = asyncio.create_task(r.bot.run(stop))
        await asyncio.sleep(0.05)
        seen["running"] = pq.running()
        seen["state"] = pq.get_item(key())["state"]
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    run(go())
    assert seen == {"running": True, "state": "failed"} and not pq.running()


def test_old_telegram_records_show_as_pending_telegram_items(rig):
    rig.bot.data["clips"][f"{JOB}:3"] = {"chat": CHAT, "i": 3, "title": "T", "state": "", "msg": 5}
    item = pq.get_item(f"{JOB}:3")
    assert item["state"] == "pending" and item["source"]["kind"] == "telegram"


def test_drive_clip_is_fetched_from_drive_when_the_local_file_is_gone(rig, monkeypatch, tmp_path):
    seed(rig)
    rig.routes[f"GET /api/status/{JOB}"] = httpx.Response(404, json={"detail": "Job not found"})
    asked = {}
    def fetch_clip(path, dest, name=None):
        asked.update(path=path, name=name)
        out = tmp_path / "dl.mp4"
        out.write_bytes(b"FROMDRIVE")
        return str(out)
    monkeypatch.setitem(sys.modules, "silentshorts.integrations.drive_rclone",
                        types.SimpleNamespace(fetch_clip=fetch_clip))
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert asked == {"path": "out/a/1.mp4", "name": "a.mp4"}
    f = form_of(rig.uploads()[0])
    assert f["video"] == "FROMDRIVE" and f["title"] == "Big title" and f["description"] == "Watch #ai #clips #ai"
    assert pq.get_item(key())["state"] == "uploaded"


class FakeDrive:
    def __init__(self):
        self.copied = []

    def spec(self, path):
        return f"remote:{path}"

    def copyto(self, src, dst):
        self.copied.append(src)
        with open(dst, "wb") as f:
            f.write(b"FROMDRIVE")


@pytest.mark.parametrize("forget_name", [False, True])
def test_the_clip_file_name_is_fetched_from_the_drive_folder(rig, monkeypatch, forget_name):
    from silentshorts.integrations import drive_rclone
    seed(rig)
    if forget_name:
        del rig.bot.data["clips"][key()]["file_name"]
    else:
        assert rig.bot.data["clips"][key()]["file_name"] == "a.mp4"
    rig.routes[f"GET /api/status/{JOB}"] = httpx.Response(404, json={})
    fake = FakeDrive()
    monkeypatch.setattr(drive_rclone.Rclone, "from_env", classmethod(lambda cls, env=None, runner=None: fake))
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert fake.copied == ["remote:out/a/1.mp4/a.mp4"]
    assert form_of(rig.uploads()[0])["video"] == "FROMDRIVE" and pq.get_item(key())["state"] == "uploaded"


def test_local_file_wins_over_drive(rig, monkeypatch):
    seed(rig)
    def boom(*a):
        raise AssertionError("drive must not be used")
    monkeypatch.setitem(sys.modules, "silentshorts.integrations.drive_rclone", types.SimpleNamespace(fetch_clip=boom))
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert form_of(rig.uploads()[0])["video"] == "MP4DATA"


def test_missing_drive_module_fails_clearly(rig, monkeypatch):
    seed(rig)
    rig.routes[f"GET /api/status/{JOB}"] = httpx.Response(404, json={})
    monkeypatch.setitem(sys.modules, "silentshorts.integrations.drive_rclone", None)
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    item = pq.get_item(key())
    assert item["state"] == "failed" and "Drive fetch is not installed" in item["error"]
    assert rig.uploads() == []


def test_drive_fetch_errors_become_the_failure_text(rig, monkeypatch):
    seed(rig)
    rig.routes[f"GET /api/status/{JOB}"] = httpx.Response(404, json={})
    def fetch_clip(path, dest, name=None):
        raise RuntimeError("rclone said no")
    monkeypatch.setitem(sys.modules, "silentshorts.integrations.drive_rclone", types.SimpleNamespace(fetch_clip=fetch_clip))
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert "rclone said no" in pq.get_item(key())["error"]


def test_telegram_clip_without_a_drive_path_does_not_try_drive(rig, monkeypatch):
    seed(rig)
    rig.bot.data["clips"][key()]["source"] = {"kind": "telegram", "name": ""}
    rig.routes[f"GET /api/status/{JOB}"] = httpx.Response(404, json={})
    async def go():
        await pq.patch(key(), {"action": "upload_now"})
        await rig.settle()
    run(go())
    assert pq.get_item(key())["error"] == "could not read the clip from SilentShorts"


def test_settings_and_drive_status(rig):
    assert pq.settings() == {"default_privacy": "private", "daily_cap": 6, "uploads_today": 0,
                             "forced_private_seen": False}
    assert pq.view()["drive"]["state"] == "idle" and pq.view()["drive"]["last_sync"] is None
    assert pq.drive_status({"state": "processing", "current": "a.mp4"}) == {"ok": True}
    d = pq.view()["drive"]
    assert d["enabled"] and d["state"] == "processing" and d["current"] == "a.mp4"
    pq.drive_status({"state": "idle"})
    assert pq.view()["drive"]["last_sync"] == NOW0.isoformat()
    pq.drive_status({"state": "error", "error": "rclone failed"})
    assert pq.view()["drive"]["error"] == "rclone failed"
    for bad in ({"state": "busy"}, None, {}):
        with pytest.raises(pq.BadValue):
            pq.drive_status(bad)
    for bad in ({}, {"default_privacy": "friends"}, None):
        with pytest.raises(pq.BadValue):
            pq.set_settings(bad)


def test_default_privacy_survives_a_restart(rig, tmp_path):
    pq.set_settings({"default_privacy": "unlisted"})
    again = tb.IntakeBot("x", "t", {1}, lambda: None, str(tmp_path / "state.json"))
    assert again.data["queue"]["default_privacy"] == "unlisted"


def test_pending_and_uploading_records_survive_pruning(rig):
    seed(rig)
    rig.bot.data["clips"][key()]["state"] = "pending"
    for n in range(520):
        rig.bot.data["clips"][f"old:{n}"] = {"i": n, "title": "t", "state": "uploaded"}
    rig.bot._save()
    assert key() in rig.bot.data["clips"] and len(rig.bot.data["clips"]) <= 501


def test_a_drive_clip_without_a_telegram_message_does_not_break_the_tick(rig):
    seed(rig)
    async def go():
        await pq.patch(key(), {"action": "schedule", "publish_at": (NOW0 + timedelta(minutes=5)).isoformat()})
        rig.clock[0] = NOW0 + timedelta(hours=1)
        await rig.bot.run_due()
        await rig.settle()
    run(go())
    assert pq.get_item(key())["state"] == "uploaded"


# --- HTTP endpoints -----------------------------------------------------------------
UUID = "0f6c1b2a-3d4e-4f50-8a9b-0c1d2e3f4a5b"


@pytest.fixture
def api(rig, monkeypatch):
    app_module = pytest.importorskip("silentshorts.api.app")
    from fastapi.testclient import TestClient
    monkeypatch.setattr(app_module, "BILLING_ENABLED", False)
    monkeypatch.setitem(app_module.jobs, UUID, {
        "status": "completed", "logs": [], "result": {"clips": [
            {**CLIP, "video_url": f"/videos/{UUID}/a.mp4"}, {**CLIP, "video_url": f"/videos/{UUID}/b.mp4"}]}})
    monkeypatch.setattr(app_module, "_assert_job_owner", _async_none)
    return TestClient(app_module.app, raise_server_exceptions=False), app_module


async def _async_none(*a, **k):
    return None


def test_endpoints_are_404_under_billing(api, monkeypatch):
    client, app_module = api
    monkeypatch.setattr(app_module, "BILLING_ENABLED", True)
    assert client.get("/api/publish-queue").status_code == 404
    assert client.put("/api/publish-queue/settings", json={"default_privacy": "public"}).status_code == 404
    assert client.post("/api/publish-queue/enqueue", json={}).status_code == 404
    assert client.post("/api/publish-queue/drive-status", json={"state": "idle"}).status_code == 404
    assert client.patch(f"/api/publish-queue/{key()}", json={}).status_code == 404


def test_endpoints_are_503_when_the_bot_is_off(api, rig):
    client, _ = api
    pq.unregister(rig.bot)
    for call in (lambda: client.get("/api/publish-queue"),
                 lambda: client.put("/api/publish-queue/settings", json={"default_privacy": "public"}),
                 lambda: client.post("/api/publish-queue/enqueue", json={"job_id": UUID}),
                 lambda: client.post("/api/publish-queue/drive-status", json={"state": "idle"}),
                 lambda: client.patch(f"/api/publish-queue/{key()}", json={})):
        r = call()
        assert r.status_code == 503 and r.json() == {"detail": "bot not running"}


def test_enqueue_list_patch_settings_round_trip(api, rig):
    client, _ = api
    body = {"job_id": UUID, "source": drive()}
    assert client.post("/api/publish-queue/enqueue", json=body).json() == {"added": 2}
    assert client.post("/api/publish-queue/enqueue", json=body).json() == {"added": 0}
    listing = client.get("/api/publish-queue").json()
    assert [i["id"] for i in listing["items"]] == [f"{UUID}:0", f"{UUID}:1"]
    assert set(listing) == {"items", "settings", "drive"}
    assert set(listing["items"][0]) == {
        "id", "job_id", "clip_index", "title", "description", "tags", "category_id", "language",
        "privacy", "effective_privacy", "publish_at", "state", "youtube_url", "forced_private",
        "requested_privacy", "error", "attempts", "source", "video_url"}
    assert listing["items"][0]["video_url"] == f"/videos/{UUID}/a.mp4"
    when = (NOW0 + timedelta(hours=1)).isoformat()
    r = client.patch(f"/api/publish-queue/{UUID}:0", json={"action": "schedule", "publish_at": when})
    assert r.status_code == 200 and r.json()["state"] == "scheduled"
    assert client.put("/api/publish-queue/settings", json={"default_privacy": "unlisted"}).json()[
        "default_privacy"] == "unlisted"
    assert client.get("/api/publish-queue").json()["items"][1]["effective_privacy"] == "unlisted"
    assert client.post("/api/publish-queue/drive-status", json={"state": "processing"}).json() == {"ok": True}
    assert client.get("/api/publish-queue").json()["drive"]["state"] == "processing"


def test_endpoint_error_codes(api, rig):
    client, _ = api
    client.post("/api/publish-queue/enqueue", json={"job_id": UUID, "source": drive()})
    url = f"/api/publish-queue/{UUID}:0"
    assert client.patch("/api/publish-queue/nope:0", json={"title": "x"}).status_code == 404
    assert client.patch(url, json={"privacy": "friends"}).status_code == 400
    assert client.patch(url, json={"action": "unschedule"}).status_code == 409
    assert client.patch(url, content=b"not json").status_code == 400
    assert client.put("/api/publish-queue/settings", json={"default_privacy": "x"}).status_code == 400
    assert client.post("/api/publish-queue/drive-status", json={"state": "x"}).status_code == 400
    assert client.post("/api/publish-queue/enqueue", json={"job_id": "../etc", "source": drive()}).status_code == 400
    assert client.post("/api/publish-queue/enqueue", json={"job_id": UUID, "source": {"kind": "x"}}).status_code == 400
    assert client.post("/api/publish-queue/enqueue", json={"job_id": "1" * 8 + UUID[8:], "source": drive()}).status_code == 404


# --- end to end: finished job -> pending -> scheduled -> fired -> uploaded --------------
def test_end_to_end_through_the_api(api, rig):
    client, _ = api
    assert client.post("/api/publish-queue/enqueue", json={"job_id": UUID, "source": drive()}).json() == {"added": 2}
    first = f"{UUID}:0"
    assert client.get("/api/publish-queue").json()["items"][0]["state"] == "pending"
    rig.routes[f"GET /api/status/{UUID}"] = httpx.Response(200, json={"result": {"clips": [
        {**CLIP, "video_url": f"/videos/{UUID}/a.mp4"}, {**CLIP, "video_url": f"/videos/{UUID}/b.mp4"}]}})
    rig.routes[f"GET /videos/{UUID}/a.mp4"] = httpx.Response(200, content=b"CLIPBYTES")
    when = rig.clock[0] + timedelta(hours=1)
    r = client.patch(f"/api/publish-queue/{first}", json={"action": "schedule", "publish_at": when.isoformat()})
    assert r.status_code == 200 and r.json()["state"] == "scheduled"
    run(rig.bot.run_due())
    assert rig.uploads() == []
    rig.clock[0] = when + timedelta(seconds=5)
    async def fire():
        await rig.bot.run_due()
        await rig.settle()
    run(fire())
    got = client.get("/api/publish-queue").json()["items"][0]
    assert got["state"] == "uploaded" and got["youtube_url"] == "https://youtu.be/V"
    assert len(rig.uploads()) == 1 and form_of(rig.uploads()[0])["video"] == "CLIPBYTES"
    assert client.get("/api/publish-queue").json()["items"][1]["state"] == "pending"


def test_end_to_end_through_the_telegram_callbacks(api, rig):
    client, _ = api
    client.post("/api/publish-queue/enqueue", json={"job_id": UUID, "source": drive()})
    rig.routes[f"GET /api/status/{UUID}"] = httpx.Response(200, json={"result": {"clips": [
        {**CLIP, "video_url": f"/videos/{UUID}/a.mp4"}]}})
    rig.routes[f"GET /videos/{UUID}/a.mp4"] = httpx.Response(200, content=b"CLIPBYTES")
    item = f"{UUID}:0"
    def press(data):
        async def go():
            await rig.bot.handle_update({"update_id": 2, "callback_query": {
                "id": "q", "from": {"id": CHAT}, "data": data,
                "message": {"message_id": 9, "chat": {"id": CHAT}}}})
            await rig.settle()
        run(go())
    press(f"qa:h:{item}")
    confirm = [json.loads(c.content) for c in rig.calls if c.url.path.endswith("/sendMessage")][-1]
    yes = next(b["callback_data"] for row in confirm["reply_markup"]["inline_keyboard"]
               for b in row if b["callback_data"].startswith("qy:"))
    press(yes)
    shown = client.get("/api/publish-queue").json()["items"][0]
    assert shown["state"] == "scheduled" and shown["publish_at"] == (rig.clock[0] + timedelta(hours=1)).isoformat()
    rig.clock[0] += timedelta(hours=1, seconds=5)
    async def fire():
        await rig.bot.run_due()
        await rig.settle()
    run(fire())
    got = client.get("/api/publish-queue").json()["items"][0]
    assert got["state"] == "uploaded" and got["youtube_url"] == "https://youtu.be/V"
    assert len(rig.uploads()) == 1
