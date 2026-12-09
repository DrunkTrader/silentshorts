"""Intake bot: httpx.MockTransport only, no network, no real token."""
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest

from silentshorts.integrations import telegram_bot as tb

TOKEN = "11:fake_token_for_tests"
CHAT = 42
API = "http://127.0.0.1:9"


class Rig:
    """Records every request; `routes` maps 'METHOD path-or-tg-method' to a handler."""

    def __init__(self, tmp_path, **kw):
        self.calls, self.routes = [], {}
        self.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        kw.setdefault("send_files", False)
        self.bot = tb.IntakeBot(API, TOKEN, {CHAT}, self.client,
                                str(tmp_path / "state.json"), **kw)
        self.bot.sleep = self._nosleep

    async def _nosleep(self, s):
        return None

    def _handle(self, req: httpx.Request):
        self.calls.append(req)
        if "api.telegram.org" in req.url.host:
            key = req.url.path.split("/")[-1]
        else:
            key = f"{req.method} {req.url.path}"
        h = self.routes.get(key)
        if h is None:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
        return h(req) if callable(h) else h

    def named(self, key):
        return [c for c in self.calls if c.url.path.endswith("/" + key) or f"{c.method} {c.url.path}" == key]

    def texts(self):
        return [json.loads(c.content)["text"] for c in self.named("sendMessage")]


def msg(text=None, chat=CHAT, user=None, **extra):
    m = {"chat": {"id": chat}, "from": {"id": chat if user is None else user}}
    if text is not None:
        m["text"] = text
    m.update(extra)
    return {"update_id": 1, "message": m}


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def run(coro):
    return asyncio.run(coro)


def ok(result):
    return httpx.Response(200, json={"ok": True, "result": result})


def test_disabled_without_token_or_allowlist():
    base = {"TELEGRAM_INTAKE_TOKEN": "t", "TELEGRAM_ALLOWED_CHAT_IDS": "1"}
    assert tb.enabled(base, False)
    assert not tb.enabled({**base, "TELEGRAM_INTAKE_TOKEN": ""}, False)
    assert not tb.enabled({**base, "TELEGRAM_ALLOWED_CHAT_IDS": " , "}, False)
    assert not tb.enabled({"TELEGRAM_INTAKE_TOKEN": "t"}, False)
    assert not tb.enabled(base, True)


def test_unlisted_chat_gets_no_reply_and_no_api_call(rig):
    run(rig.bot.handle_update(msg("https://youtu.be/abc", chat=999)))
    run(rig.bot.handle_update(msg("/help", chat=999)))
    assert rig.calls == []
    assert rig.bot.ignored == 2


def cb(data, chat=CHAT, user=CHAT, mid=7):
    return {"update_id": 2, "callback_query": {
        "id": "q1", "from": {"id": user}, "data": data,
        "message": {"message_id": mid, "chat": {"id": chat}}}}


def form(req):
    return {k: v[0] for k, v in parse_qs(req.content.decode()).items()}


def last_json(rig, method):
    return json.loads(rig.named(method)[-1].content)


def press(rig, *datas, wait=False):
    """Callbacks in one loop; background tasks are awaited (wait) or cancelled."""
    async def go():
        for d in datas:
            await rig.bot.handle_update(cb(d))
        while wait and rig.bot._tasks:
            await asyncio.gather(*list(rig.bot._tasks))
        for t in list(rig.bot._tasks):
            t.cancel()
    run(go())


def test_url_message_opens_panel_and_start_queues_job(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "abcdef12-3456", "status": "queued"})
    run(rig.bot.handle_update(msg("watch this https://youtu.be/abc, please")))
    assert rig.named("POST /api/process") == []  # nothing queued before Start
    panel = last_json(rig, "sendMessage")
    assert "https://youtu.be/abc" in panel["text"] and "Captions: default" in panel["text"]
    press(rig, "go")
    body = form(rig.named("POST /api/process")[0])
    assert body == {"url": "https://youtu.be/abc", "acknowledged": "true", "output_format": "vertical",
                    "layouts": "auto", "clip_min_seconds": "30", "clip_max_seconds": "60",
                    "captions": "default", "auto_hook": "true", "auto_hook_style": "pill",
                    "language": "auto", "hindi_script": "hinglish"}
    assert "Queued job abcdef12" in rig.texts()[-1]
    assert rig.bot.jobs[str(CHAT)] == ["abcdef12-3456"]
    assert rig.bot.data["job_settings"]["abcdef12-3456"]["priv"] == "private"
    assert rig.bot.data["panels"][str(CHAT)] == {}


def test_start_sends_exactly_the_chosen_fields(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j1"})
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "s:cap:off", "s:lay:split", "s:fmt:square", "s:hook:off", "s:n:5",
          "s:len:60-90", "s:lng:hi", "s:hs:devanagari", "s:priv:public", "go")
    assert form(rig.named("POST /api/process")[0]) == {
        "url": "https://youtu.be/abc", "acknowledged": "true", "output_format": "square",
        "layouts": "split", "clip_min_seconds": "60", "clip_max_seconds": "90",
        "captions": "false", "auto_hook": "false", "target_clips": "5",
        "language": "hi", "hindi_script": "devanagari"}
    assert rig.bot.data["job_settings"]["j1"]["priv"] == "public"


def test_tweet_card_layout_is_offered_and_forces_vertical(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j2"})
    run(rig.bot.handle_update(msg("https://example.com/clip.mp4")))
    press(rig, "s:fmt:square", "s:lay:tweet_card")
    panel = last_json(rig, "editMessageText")
    assert "Layout: tweet card" in panel["text"] and "Tweet Card needs it" in panel["text"]
    press(rig, "s:fmt:horizontal")
    assert "Tweet Card needs vertical" in last_json(rig, "answerCallbackQuery")["text"]
    press(rig, "go")
    body = form(rig.named("POST /api/process")[0])
    assert body["layouts"] == "tweet_card" and body["output_format"] == "vertical"
def test_old_preset_with_tweet_card_and_square_is_cleaned(rig):
    s = tb.clean_settings({**tb.DEFAULTS, "lay": "tweet_card", "fmt": "square"})
    assert s["lay"] == "tweet_card" and s["fmt"] == "vertical"
def test_language_buttons_and_old_presets(rig):
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    panel = last_json(rig, "sendMessage")
    assert "Language: auto" in panel["text"] and "Hindi text: hinglish" in panel["text"]
    press(rig, "m:lng")
    labels = [b["text"] for row in last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]
              for b in row]
    assert "✓ auto" in labels and "English" in labels and "Hindi" in labels
    press(rig, "s:lng:hi")
    assert "Language: Hindi" in last_json(rig, "editMessageText")["text"]
    press(rig, "s:lng:fr", "s:hs:latin")  # not offered: ignored
    s = rig.bot.data["panels"][str(CHAT)]["7"]["s"]
    assert s["lng"] == "hi" and s["hs"] == "hinglish"
    # a preset saved before these settings existed loads with their defaults
    old = {k: v for k, v in tb.DEFAULTS.items() if k not in ("lng", "hs")}
    assert tb.clean_settings(old)["lng"] == "auto" and tb.clean_settings(old)["hs"] == "hinglish"
    assert tb.clean_settings({"lng": "hi", "hs": "devanagari"})["hs"] == "devanagari"


def test_button_toggle_edits_panel_in_place(rig):
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "m:cap")
    sub = last_json(rig, "editMessageReplyMarkup")
    assert sub["message_id"] == 7
    labels = [b["text"] for row in sub["reply_markup"]["inline_keyboard"] for b in row]
    assert "✓ default" in labels and "hormozi" in labels and "off" in labels
    press(rig, "s:cap:hormozi")
    ed = last_json(rig, "editMessageText")
    assert ed["message_id"] == 7 and "Captions: hormozi" in ed["text"]
    assert any(b["text"] == "Captions: hormozi" for row in ed["reply_markup"]["inline_keyboard"] for b in row)
    press(rig, "s:cap:bogus")  # not an offered value: ignored
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["cap"] == "hormozi"
    assert len(rig.named("answerCallbackQuery")) == 3
    press(rig, "x")
    assert last_json(rig, "editMessageText")["text"] == "Cancelled."
    assert rig.bot.data["panels"][str(CHAT)] == {}


def test_callbacks_from_unlisted_chat_or_user_are_silent(rig):
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    rig.calls.clear()
    run(rig.bot.handle_update(cb("s:cap:off", chat=999, user=CHAT)))
    run(rig.bot.handle_update(cb("s:cap:off", chat=CHAT, user=999)))
    run(rig.bot.handle_update(cb("go", chat=CHAT, user=999)))
    assert rig.calls == []
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["cap"] == "default"


def _every_button(bot, job_id):
    s = dict(tb.DEFAULTS)
    boards = [bot.panel_keyboard(s), bot.presets_keyboard(CHAT),
              bot.clip_keyboard(job_id, 99, {"state": ""}),
              [[tb._btn("y", "ow:y"), tb._btn("n", "ow:n")]]]
    boards += [bot.option_keyboard(s, k) for k in {**tb.OPTIONS, **tb.SPLIT_OPTIONS}]
    long_items = [{"id": c * 32, "name": "é" * 80} for c in "0123456789abcdef"]
    s_on = {**s, "spl": "on", "src": {"id": "f" * 32, "name": "é" * 64}}
    boards += [bot.split_keyboard(s_on), bot.split_keyboard(s), bot.source_keyboard(),
               bot.pick_keyboard(long_items), bot.library_keyboard(long_items), bot.panel_keyboard(s_on)]
    boards += [bot.cancel_keyboard(job_id, w) for w in "sl"] + [bot.confirm_keyboard(job_id, w) for w in "sl"]
    key = f"{job_id}:99"
    boards += [bot.clip_keyboard(job_id, 99, {"state": "scheduled"}),
               bot.schedule_keyboard(key, datetime(2026, 1, 1, tzinfo=timezone.utc)),
               # the confirmation (epoch up to year 2286 is 10 digits) and a /scheduled row
               [[tb._btn("y", f"qy:{10 ** 10 - 1}:{key}"), tb._btn("n", f"qn:{key}")]],
               [[tb._btn("x", f"qx:{key}")]]]
    return [b for board in boards for row in board for b in row]


def test_callback_data_fits_64_bytes(tmp_path):
    r = Rig(tmp_path, n8n_url="http://n8n.local/hook", n8n_secret="S")
    r.bot._presets_of(CHAT)[tb.preset_name("é" * 40)] = dict(tb.DEFAULTS)
    r.bot._presets_of(CHAT)[tb.preset_name("x" * 80)] = dict(tb.DEFAULTS)
    buttons = _every_button(r.bot, "0123456789abcdef0123456789abcdef0123")
    assert len(buttons) > 80
    for b in buttons:
        assert len(b["callback_data"].encode()) <= 64, b


def test_api_refusal_is_reported(rig):
    rig.routes["POST /api/process"] = httpx.Response(400, json={"detail": "URL not allowed"})
    run(rig.bot.handle_update(msg("https://10.0.0.1/x")))
    press(rig, "go")
    assert "URL not allowed" in rig.texts()[-1]


def test_expired_panel_says_so(rig):
    press(rig, "go")
    assert "expired" in last_json(rig, "answerCallbackQuery")["text"]
    assert rig.named("POST /api/process") == []


def test_non_url_text_gets_help_not_job(rig):
    run(rig.bot.handle_update(msg("hello there")))
    assert rig.named("POST /api/process") == []
    assert "/schedule" in rig.texts()[0]


def test_large_file_rejected_with_message(rig):
    run(rig.bot.handle_update(msg(video={"file_id": "f", "file_size": 21 * 1024 * 1024})))
    assert rig.named("getFile") == []
    assert "link" in rig.texts()[0]


def test_video_file_posts_multipart(rig, monkeypatch):
    made = []
    real = tb.tempfile.mkstemp

    def spy(*a, **k):
        fd, p = real(*a, **k)
        made.append(p)
        return fd, p
    monkeypatch.setattr(tb.tempfile, "mkstemp", spy)
    rig.routes["getFile"] = ok({"file_path": "videos/f.mp4"})
    rig.routes["GET /file/bot" + TOKEN + "/videos/f.mp4"] = httpx.Response(200, content=b"x" * 100)
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j" * 12})
    run(rig.bot.handle_update(msg(video={"file_id": "f", "file_size": 100, "file_name": "a.mp4"})))
    assert rig.named("getFile") == [] and "a.mp4" in rig.texts()[0]  # panel first
    press(rig, "s:fmt:horizontal", "go")
    req = rig.named("POST /api/process")[0]
    assert req.headers["content-type"].startswith("multipart/form-data")
    assert b'name="file"' in req.content and b"acknowledged" in req.content
    assert b'name="output_format"\r\n\r\nhorizontal' in req.content
    assert made and not os.path.exists(made[0])


def status(st, clips=None, logs=None):
    body = {"status": st, "logs": logs or [], "result": {"clips": clips} if clips is not None else None}
    return httpx.Response(200, json=body)


def test_progress_edits_single_message_and_sends_clips_on_completion(tmp_path):
    rig = Rig(tmp_path, public_url="https://pub.example")
    seq = iter([status("queued"), status("queued"), status("processing"), status("processing"),
                status("completed", [
                    {"video_title_for_youtube_short": "A", "video_url": "/videos/j/a.mp4",
                     "download_url": "https://pub.example/videos/j/a.mp4?exp=1&sig=zz"},
                    {"video_title_for_youtube_short": "B", "video_url": "/videos/j/b.mp4"}])])
    rig.routes["GET /api/status/jobjobjob"] = lambda r: next(seq)
    run(rig.bot.track(CHAT, "jobjobjob", 7))
    edits = [json.loads(c.content)["text"] for c in rig.named("editMessageText")]
    assert len(edits) == 2 and "processing" in edits[0] and "2 clips" in edits[1]
    assert all(json.loads(c.content)["message_id"] == 7 for c in rig.named("editMessageText"))
    sent = rig.texts()
    assert "https://pub.example/videos/j/a.mp4?exp=1&sig=zz" in sent[0]
    assert "https://pub.example/videos/j/b.mp4" in sent[1]


def test_failed_job_reports_error_without_logs(rig):
    rig.routes["GET /api/status/jj"] = status(
        "failed", logs=["secret /srv/output/jj/x.log traceback", "Process failed with exit code 1"])
    run(rig.bot.track(CHAT, "jj", 7))
    t = json.loads(rig.named("editMessageText")[0].content)["text"]
    assert "exit code 1" in t and "/srv" not in t and "traceback" not in t
    rig.calls.clear()
    rig.routes["GET /api/status/jj"] = status("failed", logs=["boom at /srv/x"])
    run(rig.bot.track(CHAT, "jj", 7))
    t = json.loads(rig.named("editMessageText")[0].content)["text"]
    assert "/srv" not in t


def test_clip_files_are_sent_from_loopback_with_signature(tmp_path):
    rig = Rig(tmp_path, send_files=True)
    rig.routes["GET /videos/j/a.mp4"] = httpx.Response(200, content=b"v" * 10)
    clip = {"video_url": "/videos/j/a.mp4", "download_url": "https://pub.example/videos/j/a.mp4?exp=1&sig=zz"}
    run(_deliver(rig, clip))
    get = rig.named("GET /videos/j/a.mp4")[0]
    assert str(get.url) == API + "/videos/j/a.mp4?exp=1&sig=zz"
    assert len(rig.named("sendVideo")) == 1 and rig.named("sendDocument") == []


def test_video_falls_back_to_document(tmp_path):
    rig = Rig(tmp_path, send_files=True)
    rig.routes["GET /videos/j/a.mp4"] = httpx.Response(200, content=b"v")
    rig.routes["sendVideo"] = httpx.Response(200, json={"ok": False, "description": "no"})
    run(_deliver(rig, {"video_url": "/videos/j/a.mp4"}))
    assert len(rig.named("sendDocument")) == 1


async def _deliver(rig, clip):
    async with rig.client() as c:
        await rig.bot._deliver(c, CHAT, 0, clip)


def test_media_links_use_signed_download_url_when_secret_configured(tmp_path):
    rig = Rig(tmp_path, public_url="https://pub.example")
    signed = "https://pub.example/videos/j/a.mp4?exp=9&sig=abc"
    run(_deliver(rig, {"video_url": "/videos/j/a.mp4", "download_url": signed}))
    assert rig.texts() == [f"1. Clip 1\n{signed}"]
    # No public URL: a relative signed path is never turned into a link.
    rig2 = Rig(tmp_path)
    run(_deliver(rig2, {"video_url": "/videos/j/a.mp4", "download_url": "/videos/j/a.mp4?exp=9&sig=abc"}))
    assert "videos" not in rig2.texts()[0]


def sched_rig(tmp_path, **kw):
    r = Rig(tmp_path, tz="Europe/Paris", upload_key="K", profile="prof", **kw)
    r.bot.jobs[str(CHAT)] = ["abcdef12-long"]
    return r


def future():
    return (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d %H:%M")


def test_schedule_posts_iso_with_timezone_and_profile(tmp_path):
    r = sched_rig(tmp_path)
    r.routes["POST /api/social/post"] = httpx.Response(200, json={"success": True})
    run(r.bot.handle_update(msg(f"/schedule abcdef12 2 tiktok,youtube {future()}")))
    req = r.named("POST /api/social/post")[0]
    body = json.loads(req.content)
    assert req.headers["X-Upload-Post-Key"] == "K"
    assert body["job_id"] == "abcdef12-long" and body["clip_index"] == 1
    assert body["platforms"] == ["tiktok", "youtube"] and body["user_id"] == "prof"
    assert body["timezone"] == "Europe/Paris"
    assert datetime.fromisoformat(body["scheduled_date"]).utcoffset() in (timedelta(hours=1), timedelta(hours=2))
    assert "Scheduled" in r.texts()[0]


def test_schedule_rejects_past_and_bad_platform(tmp_path):
    r = sched_rig(tmp_path)
    run(r.bot.handle_update(msg("/schedule abcdef12 1 tiktok 2001-01-01 10:00")))
    run(r.bot.handle_update(msg(f"/schedule abcdef12 1 myspace {future()}")))
    run(r.bot.handle_update(msg(f"/schedule nope 1 tiktok {future()}")))
    assert r.named("POST /api/social/post") == []
    assert "past" in r.texts()[0] and "Platforms" in r.texts()[1] and "know" in r.texts()[2]


def test_unknown_timezone_falls_back_to_utc():
    dt, used = tb.parse_when("2030-01-01 10:00", "Not/AZone")
    assert used == "UTC" and dt.utcoffset() == timedelta(0)


def test_scheduled_lists_sorted(tmp_path):
    r = sched_rig(tmp_path)
    r.routes["GET /api/social/scheduled"] = httpx.Response(200, json={"scheduled_posts": [
        {"job_id": "zzzz2222", "platform": "youtube", "scheduled_date": "2030-02-01T10:00:00"},
        {"job_id": "aaaa1111", "platform": "tiktok", "scheduled_date": "2030-01-01T10:00:00"}]})
    run(r.bot.handle_update(msg("/scheduled")))
    out = r.texts()[0]
    assert out.index("aaaa1111") < out.index("zzzz2222")
    assert r.named("GET /api/social/scheduled")[0].url.params["user"] == "prof"


def test_cancel_calls_delete_with_user_param(tmp_path):
    r = sched_rig(tmp_path)
    r.routes["GET /api/social/scheduled"] = httpx.Response(200, json={"scheduled_posts": [
        {"job_id": "xxxxaaaa1111", "platform": "tiktok", "scheduled_date": "2030-01-01"}]})
    r.routes["DELETE /api/social/scheduled/xxxxaaaa1111"] = httpx.Response(200, json={"success": True})
    run(r.bot.handle_update(msg("/cancel aaaa1111")))
    d = r.named("DELETE /api/social/scheduled/xxxxaaaa1111")[0]
    assert d.url.params["user"] == "prof"
    assert r.texts()[0] == "Cancelled."


def test_cancel_unknown_id_is_reported(tmp_path):
    r = sched_rig(tmp_path)
    r.routes["GET /api/social/scheduled"] = httpx.Response(200, json={"scheduled_posts": []})
    run(r.bot.handle_update(msg("/cancel nothing")))
    assert "No scheduled post" in r.texts()[0]
    assert not [c for c in r.calls if c.method == "DELETE"]


def _poll_rig(tmp_path, responses):
    rig = Rig(tmp_path)
    seq = iter(responses)
    stop = asyncio.Event()

    def h(req):
        try:
            return next(seq)
        except StopIteration:
            stop.set()
            return ok([])
    rig.routes["getUpdates"] = h
    return rig, stop


def test_update_offset_persists_and_skips_old_updates(tmp_path):
    rig, stop = _poll_rig(tmp_path, [ok([{"update_id": 10, "message": {"chat": {"id": 999}}}])])
    run(rig.bot.run(stop))
    assert rig.bot.offset == 11
    rig2 = Rig(tmp_path)  # same state file: a restart
    assert rig2.bot.offset == 11
    rig2.routes["getUpdates"] = lambda r: (stop2.set(), ok([]))[1]
    stop2 = asyncio.Event()
    run(rig2.bot.run(stop2))
    assert json.loads(rig2.named("getUpdates")[0].content)["offset"] == 11


def test_409_getupdates_backs_off_once(tmp_path, caplog):
    rig, stop = _poll_rig(tmp_path, [httpx.Response(409, json={}), httpx.Response(409, json={})])
    slept = []

    async def sl(s):
        slept.append(s)
    rig.bot.sleep = sl
    with caplog.at_level(logging.INFO, logger="telegram_bot"):
        run(rig.bot.run(stop))
    assert slept[:2] == [30, 30]
    assert len([r for r in caplog.records if "another poller" in r.getMessage()]) == 1


def test_token_never_in_logs_or_errors(tmp_path, caplog, capsys):
    rig = Rig(tmp_path)

    def boom(req):
        raise httpx.ConnectError(f"cannot reach {req.url}")
    rig.routes["getUpdates"] = boom
    rig.routes["sendMessage"] = boom
    stop = asyncio.Event()

    async def sl(s):
        stop.set()
    rig.bot.sleep = sl
    with caplog.at_level(logging.DEBUG):
        run(rig.bot.run(stop))
        run(rig.bot.handle_update(msg("/help")))
    out = capsys.readouterr()
    text = caplog.text + out.out + out.err
    assert "polling error" in text and "telegram sendMessage failed" in text
    assert TOKEN not in text and "fake_token_for_tests" not in text


def test_run_from_env_silences_httpx_request_logs(caplog):
    """httpx logs request URLs at INFO; Bot API URLs contain the token."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    caplog.set_level(logging.INFO)
    asyncio.run(tb.run_from_env(env={"TELEGRAM_INTAKE_TOKEN": TOKEN,
                                     "TELEGRAM_ALLOWED_CHAT_IDS": ""}))
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"ok": True}))) as c:
            await c.get(f"https://api.telegram.org/bot{TOKEN}/getMe")
    asyncio.run(call())
    assert TOKEN not in caplog.text


# --- presets ---------------------------------------------------------------
def _say_name(rig, name):
    run(rig.bot.handle_update(msg(name)))


def test_preset_save_load_overwrite_delete_default(tmp_path):
    rig = Rig(tmp_path)
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "s:hook:dark", "sv")
    assert "name" in rig.texts()[-1]
    _say_name(rig, "  My/Talk!!  preset ")
    assert rig.texts()[-1] == "Saved preset MyTalk preset."
    assert rig.bot.data["presets"][str(CHAT)]["MyTalk preset"]["hook"] == "dark"

    # Overwrite asks first; "No" keeps the old settings.
    press(rig, "s:hook:red", "sv")
    _say_name(rig, "MyTalk preset")
    ask = last_json(rig, "sendMessage")
    assert "Overwrite" in ask["text"] and ask["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "ow:y"
    press(rig, "ow:n")
    assert rig.bot.data["presets"][str(CHAT)]["MyTalk preset"]["hook"] == "dark"
    press(rig, "sv")
    _say_name(rig, "MyTalk preset")
    press(rig, "ow:y")
    assert rig.bot.data["presets"][str(CHAT)]["MyTalk preset"]["hook"] == "red"
    assert "Saved preset" in last_json(rig, "editMessageText")["text"]

    # Load: list as buttons, then apply.
    press(rig, "s:hook:off", "ld")
    names = [b["callback_data"] for row in last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]
             for b in row]
    assert "l:MyTalk preset" in names
    press(rig, "l:MyTalk preset")
    assert "Hook: red" in last_json(rig, "editMessageText")["text"]

    # Default: new panels start from it; persisted across a restart.
    run(rig.bot.handle_update(msg("/preset_default MyTalk preset")))
    run(rig.bot.handle_update(msg("/presets")))
    assert "MyTalk preset (default)" in rig.texts()[-1]
    rig2 = Rig(tmp_path)
    run(rig2.bot.handle_update(msg("https://youtu.be/xyz")))
    assert "Hook: red" in rig2.texts()[-1]

    run(rig2.bot.handle_update(msg("/preset_delete MyTalk preset")))
    assert rig2.bot.data["presets"][str(CHAT)] == {} and str(CHAT) not in rig2.bot.data["default_preset"]
    run(rig2.bot.handle_update(msg("https://youtu.be/xyz")))
    assert "Hook: pill" in rig2.texts()[-1]
    run(rig2.bot.handle_update(msg("/preset_default nope")))
    assert "No preset" in rig2.texts()[-1]


def test_preset_name_is_sanitised_and_bounded():
    assert tb.preset_name("a\nb\x00c<script>") == "abcscript"
    assert len(tb.preset_name("é" * 100).encode()) <= tb.NAME_BYTES
    assert tb.preset_name("!!!") == ""


def test_command_or_link_does_not_become_a_preset_name(rig):
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "sv")
    run(rig.bot.handle_update(msg("https://youtu.be/other")))
    assert rig.bot.data["presets"].get(str(CHAT), {}) == {}
    assert "youtu.be/other" in rig.texts()[-1]  # a new panel instead


def test_load_with_no_presets_says_so(rig):
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "ld")
    assert "No presets" in last_json(rig, "answerCallbackQuery")["text"]


def test_stale_preset_values_fall_back_to_defaults():
    assert tb.clean_settings({"hook": "gone_style", "n": "5"}) == {**tb.DEFAULTS, "n": "5"}


# --- approval and n8n upload --------------------------------------------------
JOB = "jobid-1234"
N8N = "http://n8n.local/webhook/abc-secret-path"
SECRET = "s3cr3t-value"
CLIP = {"video_url": "/videos/jobid-1234/a.mp4", "video_title_for_youtube_short": "Big title",
        "video_description_for_instagram": "Watch this #ai #n8n #ai"}


def up_rig(tmp_path, **kw):
    kw.setdefault("n8n_url", N8N)
    kw.setdefault("n8n_secret", SECRET)
    r = Rig(tmp_path, send_files=True, **kw)
    r.routes["GET /videos/jobid-1234/a.mp4"] = httpx.Response(200, content=b"MP4DATA")
    r.routes[f"GET /api/status/{JOB}"] = status("completed", [CLIP])
    r.bot.data["job_settings"][JOB] = {**tb.DEFAULTS, "priv": "unlisted"}
    return r


def deliver_job(r):
    async def go():
        async with r.client() as c:
            await r.bot._deliver(c, CHAT, 0, CLIP, JOB)
    run(go())


def multipart_fields(req):
    ctype = req.headers["content-type"]
    boundary = ctype.split("boundary=")[1].encode()
    out = {}
    for part in req.content.split(b"--" + boundary)[1:-1]:
        head, _, val = part.strip(b"\r\n").partition(b"\r\n\r\n")
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        out[name] = val
    return out


def test_clip_has_approval_buttons_and_upload_posts_exact_contract(tmp_path):
    r = up_rig(tmp_path)
    r.routes["POST /webhook/abc-secret-path"] = httpx.Response(200, json={
        "ok": True, "drive_link": "https://drive.example/f", "youtube_url": "https://youtu.be/NEW"})
    deliver_job(r)
    sent = r.named("sendVideo")[0]
    kb = json.loads(multipart_fields(sent)["reply_markup"])["inline_keyboard"]
    datas = [b["callback_data"] for row in kb for b in row]
    assert datas == [f"u:{JOB}:0", f"k:{JOB}:0", f"t:{JOB}:0", f"q:{JOB}:0"]
    press(r, f"u:{JOB}:0", wait=True)
    post = r.named("POST /webhook/abc-secret-path")[0]
    assert post.headers["X-SilentShorts-Secret"] == SECRET
    assert post.headers["content-type"].startswith("multipart/form-data")
    f = multipart_fields(post)
    assert set(f) == {"video", "title", "description", "tags", "privacy", "job_id", "clip_index"}
    assert f["video"] == b"MP4DATA" and f["title"] == b"Big title"
    assert f["description"] == b"Watch this #ai #n8n #ai" and f["tags"] == b"ai,n8n"
    assert f["privacy"] == b"unlisted" and f["job_id"] == JOB.encode() and f["clip_index"] == b"0"
    caps = [json.loads(c.content)["caption"] for c in r.named("editMessageCaption")]
    assert "⏳ Uploading…" in caps[0]
    assert "✅ On YouTube: https://youtu.be/NEW (Drive: https://drive.example/f)" in caps[-1]
    assert last_json(r, "editMessageCaption")["reply_markup"]["inline_keyboard"] == []


def test_no_double_upload(tmp_path):
    r = up_rig(tmp_path)
    r.routes["POST /webhook/abc-secret-path"] = httpx.Response(200, json={
        "ok": True, "drive_link": "d", "youtube_url": "https://youtu.be/NEW"})
    deliver_job(r)
    press(r, f"u:{JOB}:0")
    press(r, f"u:{JOB}:0")  # still uploading (task cancelled by press())
    assert "Already uploading" in last_json(r, "answerCallbackQuery")["text"]
    r.bot.data["clips"][f"{JOB}:0"]["state"] = ""
    press(r, f"u:{JOB}:0", wait=True)
    press(r, f"u:{JOB}:0")
    assert "Already uploaded: https://youtu.be/NEW" == last_json(r, "answerCallbackQuery")["text"]
    assert len(r.named("POST /webhook/abc-secret-path")) == 1


def test_upload_hidden_when_webhook_unset(tmp_path):
    r = up_rig(tmp_path, n8n_url="")
    deliver_job(r)
    assert "reply_markup" not in multipart_fields(r.named("sendVideo")[0])
    run(r.bot.handle_update(msg("/help")))
    assert "N8N_UPLOAD_WEBHOOK_URL is not set" in r.texts()[-1]
    press(r, f"u:{JOB}:0")
    assert r.named("POST /webhook/abc-secret-path") == []


def test_edit_title_then_upload_uses_it(tmp_path):
    r = up_rig(tmp_path)
    r.routes["POST /webhook/abc-secret-path"] = httpx.Response(200, json={"ok": True, "youtube_url": "y"})
    deliver_job(r)
    press(r, f"t:{JOB}:0")
    assert "new title" in r.texts()[-1]
    run(r.bot.handle_update(msg("  A   better\ntitle " + "x" * 200)))
    rec = r.bot.data["clips"][f"{JOB}:0"]
    assert rec["title"].startswith("A better title x") and len(rec["title"]) == 100
    assert last_json(r, "editMessageCaption")["caption"].startswith("1. A better title")
    press(r, f"u:{JOB}:0", wait=True)
    assert multipart_fields(r.named("POST /webhook/abc-secret-path")[0])["title"] == rec["title"].encode()


def test_skip_removes_buttons(tmp_path):
    r = up_rig(tmp_path)
    deliver_job(r)
    press(r, f"k:{JOB}:0")
    ed = last_json(r, "editMessageCaption")
    assert "⏭ Skipped" in ed["caption"] and ed["reply_markup"]["inline_keyboard"] == []


def test_n8n_error_surfaces_without_secrets(tmp_path, caplog):
    r = up_rig(tmp_path)
    r.routes["POST /webhook/abc-secret-path"] = httpx.Response(200, json={
        "ok": False, "error": f"quota exceeded calling {N8N} with {SECRET}"})
    deliver_job(r)
    press(r, f"u:{JOB}:0", wait=True)
    cap = last_json(r, "editMessageCaption")["caption"]
    assert "Upload failed: quota exceeded" in cap and SECRET not in cap and N8N not in cap
    # Network failure: the exception text (with the URL) never reaches the chat or logs.
    def boom(req):
        raise httpx.ConnectError(f"cannot reach {req.url} {SECRET}")
    r.routes["POST /webhook/abc-secret-path"] = boom
    with caplog.at_level(logging.DEBUG):
        press(r, f"u:{JOB}:0", wait=True)
    cap = last_json(r, "editMessageCaption")["caption"]
    assert "did not answer" in cap
    for text in (cap, caplog.text):
        assert SECRET not in text and "abc-secret-path" not in text and TOKEN not in text
    # A failed upload offers the buttons again.
    assert last_json(r, "editMessageCaption")["reply_markup"]["inline_keyboard"]


def test_clip_callbacks_from_unlisted_user_are_silent(tmp_path):
    r = up_rig(tmp_path)
    deliver_job(r)
    r.calls.clear()
    run(r.bot.handle_update(cb(f"u:{JOB}:0", user=999)))
    assert r.calls == []


def test_upload_disabled_when_webhook_secret_missing(monkeypatch, tmp_path):
    """A webhook URL without its secret must not be used (fail closed)."""
    seen = {}

    async def fake_run(self, stop, is_active):
        seen["url"] = self.n8n_url

    monkeypatch.setattr(tb.IntakeBot, "run", fake_run)
    base = {"TELEGRAM_INTAKE_TOKEN": TOKEN, "TELEGRAM_ALLOWED_CHAT_IDS": str(CHAT),
            "TELEGRAM_STATE_PATH": str(tmp_path / "s.json"),
            "N8N_UPLOAD_WEBHOOK_URL": "http://127.0.0.1:9/hook"}
    asyncio.run(tb.run_from_env(env=dict(base)))
    assert seen["url"] == ""
    asyncio.run(tb.run_from_env(env={**base, "N8N_WEBHOOK_SECRET": "s3cret"}))
    assert seen["url"] == "http://127.0.0.1:9/hook"


# --- split screen -------------------------------------------------------------
LIB_ID, LIB_ID2 = "a" * 32, "b" * 32
LIB = {"items": [{"id": LIB_ID, "name": "Gameplay", "duration": 30.0, "has_audio": True},
                 {"id": LIB_ID2, "name": "Rain", "duration": 12.0, "has_audio": False}]}


def send(rig, update, wait=True):
    """One update; background tasks awaited (wait) or cancelled."""
    async def go():
        await rig.bot.handle_update(update)
        while wait and rig.bot._tasks:
            await asyncio.gather(*list(rig.bot._tasks))
        for t in list(rig.bot._tasks):
            t.cancel()
    run(go())


def panel_s(rig, mid="7"):
    return rig.bot.data["panels"][str(CHAT)][mid]["s"]


def kb_datas(markup):
    return [b["callback_data"] for row in markup for b in row]


def test_split_submenu_forces_vertical_and_needs_a_source(rig):
    rig.routes["GET /api/slot-uploads"] = httpx.Response(200, json=LIB)
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    assert "Split screen: off" in rig.texts()[-1]
    press(rig, "s:fmt:square", "m:spl")
    datas = kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"])
    assert {"s:spl:off", "s:spl:on", "m:src", "m:pos", "m:rat", "m:aud", "m:off", "m:"} <= set(datas)
    press(rig, "s:spl:on")
    ed = last_json(rig, "editMessageText")
    assert "Format: vertical (split screen needs it)" in ed["text"]
    assert "Split screen: on, extra video not picked yet at the bottom" in ed["text"]
    assert panel_s(rig)["fmt"] == "vertical"
    press(rig, "s:fmt:horizontal")
    assert "needs vertical" in last_json(rig, "answerCallbackQuery")["text"]
    assert panel_s(rig)["fmt"] == "vertical"
    press(rig, "go")
    assert "Pick the extra video" in last_json(rig, "answerCallbackQuery")["text"]
    assert rig.named("POST /api/process") == []
    # Position / ratio / audio / offset menus, and their Back goes to the split menu.
    press(rig, "m:off")
    datas = kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"])
    assert datas == ["s:off:0", "s:off:10", "s:off:30", "s:off:60", "sw:o", "m:spl"]
    press(rig, "s:pos:top", "s:rat:60/40", "s:aud:mix", "s:off:30", "s:rat:70/30")
    assert {k: panel_s(rig)[k] for k in ("pos", "rat", "aud", "off")} == {
        "pos": "top", "rat": "60/40", "aud": "mix", "off": "30"}


def test_typed_offset_is_validated(rig):
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "sw:o")
    run(rig.bot.handle_update(msg("-3")))
    assert "not a number" in rig.texts()[-1] and panel_s(rig)["off"] == "0"
    press(rig, "sw:o")
    run(rig.bot.handle_update(msg("12.50")))
    assert panel_s(rig)["off"] == "12.5" and "12.5 s" in rig.texts()[-1]
    assert tb.parse_offset("nan") is None and tb.parse_offset("1e9") is None


def test_library_source_preset_and_deleted_item(tmp_path):
    rig = Rig(tmp_path)
    rig.routes["GET /api/slot-uploads"] = httpx.Response(200, json=LIB)
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "s:spl:on", "m:src")
    assert kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]) == [
        "sl", "sw:v", "sw:u", "m:spl"]
    press(rig, "sl")
    assert kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]) == [
        f"sp:{LIB_ID}", f"sp:{LIB_ID2}", "m:src"]
    press(rig, f"sp:{LIB_ID}", "s:rat:60/40", "sv")
    run(rig.bot.handle_update(msg("gp")))
    saved = rig.bot.data["presets"][str(CHAT)]["gp"]
    assert saved["src"] == {"id": LIB_ID, "name": "Gameplay"} and saved["spl"] == "on"
    assert set(saved) == set(tb.DEFAULTS)  # an id and a name, never file bytes
    run(rig.bot.handle_update(msg("/preset_default gp")))
    # Still in the library: split stays on.
    run(rig.bot.handle_update(msg("https://youtu.be/two")))
    assert "Split screen: on, extra video Gameplay at the bottom, 60/40" in rig.texts()[-1]
    # Deleted since: the panel says so and split is off for this run only.
    rig.routes["GET /api/slot-uploads"] = httpx.Response(200, json={"items": []})
    run(rig.bot.handle_update(msg("https://youtu.be/three")))
    text = rig.texts()[-1]
    assert "no longer in the library" in text and "Split screen: off" in text
    assert rig.bot.data["presets"][str(CHAT)]["gp"]["spl"] == "on"
    # Loading the preset on a panel checks again.
    press(rig, "l:gp")
    assert "no longer in the library" in last_json(rig, "editMessageText")["text"]
    # A picked item gone since the list was shown.
    press(rig, f"sp:{LIB_ID}")
    assert "gone" in last_json(rig, "answerCallbackQuery")["text"]


def _tg_file(rig, size=100):
    rig.routes["getFile"] = ok({"file_path": "videos/f.mp4"})
    rig.routes["f.mp4"] = httpx.Response(200, content=b"x" * size)  # Telegram routes key on the last segment


def test_sent_video_becomes_the_extra_source(rig):
    _tg_file(rig)
    rig.routes["POST /api/slot-uploads"] = httpx.Response(200, json={"id": LIB_ID2, "name": "loop"})
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "s:spl:on", "sw:v")
    assert "20 MB" in rig.texts()[-1]
    run(rig.bot.handle_update(msg(video={"file_id": "f", "file_size": 21 * 1024 * 1024})))
    assert "over 20 MB" in rig.texts()[-1] and rig.named("getFile") == []
    press(rig, "sw:v")
    run(rig.bot.handle_update(msg(video={"file_id": "f", "file_size": 100, "file_name": "loop.mp4"})))
    up = rig.named("POST /api/slot-uploads")[0]
    f = multipart_fields(up)
    assert f["name"] == b"loop" and f["file"] == b"x" * 100
    assert b'filename="telegram.mp4"' in up.content
    assert panel_s(rig)["src"] == {"id": LIB_ID2, "name": "loop"}
    assert len(rig.bot.data["panels"][str(CHAT)]) == 1  # no second panel for the video
    assert rig.named("POST /api/process") == []


def test_link_goes_to_the_api_and_the_bot_never_fetches_it(rig):
    rig.routes["POST /api/slot-uploads"] = httpx.Response(200, json={"id": LIB_ID, "name": "Some title"})
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "s:spl:on", "sw:u")
    rig.calls.clear()
    send(rig, msg("here https://www.youtube.com/watch?v=extra1"))
    hosts = {c.url.host for c in rig.calls}
    assert hosts <= {"api.telegram.org", "127.0.0.1"}
    (up,) = rig.named("POST /api/slot-uploads")
    assert form(up) == {"url": "https://www.youtube.com/watch?v=extra1"}
    assert panel_s(rig)["src"] == {"id": LIB_ID, "name": "Some title"}
    assert len(rig.bot.data["panels"][str(CHAT)]) == 1  # the link did not open a new panel
    assert "Extra video ready: Some title" in rig.texts()[-1]
    # A refusal is reported.
    rig.routes["POST /api/slot-uploads"] = httpx.Response(400, json={"detail": "This link is a playlist."})
    press(rig, "sw:u")
    send(rig, msg("https://www.youtube.com/playlist?list=x"))
    assert "Could not use that link: This link is a playlist." in rig.texts()[-1]


def test_library_lists_imports_and_deletes(rig):
    rig.routes["POST /api/slot-uploads/import"] = httpx.Response(
        200, json={"imported": ["new.mp4"], "skipped": ["bad.mp4"]})
    rig.routes["GET /api/slot-uploads"] = httpx.Response(200, json=LIB)
    run(rig.bot.handle_update(msg("/library")))
    assert [c.url.path for c in rig.calls if "127.0.0.1" in c.url.host] == [
        "/api/slot-uploads/import", "/api/slot-uploads"]
    out = last_json(rig, "sendMessage")
    assert "Imported from the folder: new.mp4" in out["text"] and "bad.mp4" in out["text"]
    assert "1. Gameplay (30 s)" in out["text"] and "2. Rain (12 s)" in out["text"]
    assert kb_datas(out["reply_markup"]["inline_keyboard"]) == [f"lx:{LIB_ID}", f"lx:{LIB_ID2}"]
    rig.routes[f"DELETE /api/slot-uploads/{LIB_ID}"] = httpx.Response(200, json={"success": True})
    rig.routes["GET /api/slot-uploads"] = httpx.Response(200, json={"items": LIB["items"][1:]})
    press(rig, f"lx:{LIB_ID}")
    assert len(rig.named(f"DELETE /api/slot-uploads/{LIB_ID}")) == 1
    ed = last_json(rig, "editMessageText")
    assert "Gameplay" not in ed["text"] and "Rain" in ed["text"]
    assert last_json(rig, "answerCallbackQuery")["text"] == "Deleted."
    press(rig, "lx:../../etc")
    assert not [c for c in rig.calls if c.method == "DELETE" and "etc" in str(c.url)]


def test_save_caption_adds_to_library(rig):
    _tg_file(rig)
    rig.routes["POST /api/slot-uploads"] = httpx.Response(200, json={"id": LIB_ID, "name": "My Loop"})
    run(rig.bot.handle_update(msg(video={"file_id": "f", "file_size": 100}, caption="/save  My/Loop!")))
    assert multipart_fields(rig.named("POST /api/slot-uploads")[0])["name"] == b"MyLoop"
    assert rig.texts()[-1] == "Saved My Loop in the library."
    assert rig.bot.data["panels"].get(str(CHAT), {}) == {}
    run(rig.bot.handle_update(msg(video={"file_id": "f", "file_size": 100}, caption="/save !!")))
    assert "Add a name" in rig.texts()[-1]


def test_new_messages_and_callbacks_from_unlisted_sender_are_silent(rig):
    send(rig, msg("/library", user=999))
    send(rig, msg("https://youtu.be/abc", user=999))
    run(rig.bot.handle_update(msg(video={"file_id": "f", "file_size": 1}, caption="/save x", user=999)))
    for data in ("sl", f"sp:{LIB_ID}", "sw:u", f"lx:{LIB_ID}", "m:spl", "s:spl:on"):
        run(rig.bot.handle_update(cb(data, user=999)))
        run(rig.bot.handle_update(cb(data, chat=999)))
    assert rig.calls == []


SPLIT_JOB = "splitjob-1"
PLAIN = {"video_url": f"/videos/{SPLIT_JOB}/a.mp4", "video_title_for_youtube_short": "T"}
SPLIT = {"video_url": f"/videos/{SPLIT_JOB}/recut_1_x_a.mp4", "video_title_for_youtube_short": "T"}


def split_rig(tmp_path, split_response=None, **settings):
    r = Rig(tmp_path, send_files=True, n8n_url=N8N, n8n_secret=SECRET)
    done = {"split": False}

    def do_split(req):
        if split_response is not None:
            return split_response
        done["split"] = True
        return httpx.Response(200, json={"success": True, "new_video_url": SPLIT["video_url"]})
    r.routes["POST /api/clip/split"] = do_split
    r.routes[f"GET /api/status/{SPLIT_JOB}"] = lambda req: status(
        "completed", [SPLIT if done["split"] else PLAIN])
    r.routes[f"GET {PLAIN['video_url']}"] = httpx.Response(200, content=b"PLAINDATA")
    r.routes[f"GET {SPLIT['video_url']}"] = httpx.Response(200, content=b"SPLITDATA")
    r.bot.data["job_settings"][SPLIT_JOB] = tb.clean_settings({
        **tb.DEFAULTS, "spl": "on", "src": {"id": LIB_ID, "name": "Gameplay"}, "off": "10", **settings})
    return r


@pytest.mark.parametrize("pos,rat,top,bottom,ratio", [
    ("bottom", "50/50", "source", "upload", "50/50"),
    ("bottom", "60/40", "source", "upload", "60/40"),
    ("top", "50/50", "upload", "source", "50/50"),
    ("top", "60/40", "upload", "source", "40/60"),  # 60% stays on the main clip
])
def test_split_applied_after_completion_with_exact_body(tmp_path, pos, rat, top, bottom, ratio):
    r = split_rig(tmp_path, pos=pos, rat=rat, aud="extra")
    run(r.bot.track(CHAT, SPLIT_JOB, 7))
    body = json.loads(r.named("POST /api/clip/split")[0].content)
    extra = {"kind": "upload", "upload_id": LIB_ID, "offset_s": 10.0}
    assert body == {"job_id": SPLIT_JOB, "clip_index": 0, "slots": {
        "top": extra if top == "upload" else {"kind": "source"},
        "bottom": extra if bottom == "upload" else {"kind": "source"},
        "ratio": ratio, "audio": "upload", "loop": True}}
    assert multipart_fields(r.named("sendVideo")[0])["video"] == b"SPLITDATA"
    # Approval and the n8n upload use the split file.
    r.routes["POST /webhook/abc-secret-path"] = httpx.Response(200, json={"ok": True, "youtube_url": "y"})
    press(r, f"u:{SPLIT_JOB}:0", wait=True)
    assert multipart_fields(r.named("POST /webhook/abc-secret-path")[0])["video"] == b"SPLITDATA"


def test_split_failure_sends_plain_clip_with_short_note(tmp_path):
    r = split_rig(tmp_path, split_response=httpx.Response(
        500, json={"detail": "ffmpeg failed: /srv/app/output/x " + TOKEN}))
    run(r.bot.track(CHAT, SPLIT_JOB, 7))
    sent = multipart_fields(r.named("sendVideo")[0])
    assert sent["video"] == b"PLAINDATA"
    cap = sent["caption"].decode()
    assert "Split screen failed (the render failed), so this is the plain clip." in cap
    assert "/srv" not in cap and TOKEN not in cap
    # A 4xx detail is safe to show.
    r2 = split_rig(tmp_path / "b", split_response=httpx.Response(
        404, json={"detail": "Upload not found in your library"}))
    run(r2.bot.track(CHAT, SPLIT_JOB, 7))
    assert "Upload not found in your library" in multipart_fields(r2.named("sendVideo")[0])["caption"].decode()


def test_split_off_job_never_calls_split(tmp_path):
    r = split_rig(tmp_path, spl="off")
    run(r.bot.track(CHAT, SPLIT_JOB, 7))
    assert r.named("POST /api/clip/split") == []
    assert multipart_fields(r.named("sendVideo")[0])["video"] == b"PLAINDATA"


def test_start_with_split_remembers_it_per_job(rig):
    rig.routes["GET /api/slot-uploads"] = httpx.Response(200, json=LIB)
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j-split"})
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "s:fmt:square", "s:spl:on", f"sp:{LIB_ID}", "s:pos:top", "go")
    assert form(rig.named("POST /api/process")[0])["output_format"] == "vertical"
    js = rig.bot.data["job_settings"]["j-split"]
    assert js["spl"] == "on" and js["src"]["id"] == LIB_ID and js["pos"] == "top"


# --- cancelling jobs -------------------------------------------------------------
CJ = "0123abcd-1111-2222-3333-444455556666"


def test_queued_message_has_cancel_and_confirmation_flow(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": CJ})
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "go")
    queued = last_json(rig, "sendMessage")
    assert queued["text"] == "Queued job 0123abcd"
    assert kb_datas(queued["reply_markup"]["inline_keyboard"]) == [f"cj:s:{CJ}"]
    press(rig, f"cj:s:{CJ}")
    assert kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]) == [
        f"cy:s:{CJ}", f"cn:s:{CJ}"]
    press(rig, f"cn:s:{CJ}")
    assert kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]) == [
        f"cj:s:{CJ}"]
    assert rig.named(f"POST /api/jobs/{CJ}/cancel") == []
    rig.routes[f"POST /api/jobs/{CJ}/cancel"] = httpx.Response(200, json={"job_id": CJ, "status": "cancelled"})
    press(rig, f"cy:s:{CJ}")
    assert len(rig.named(f"POST /api/jobs/{CJ}/cancel")) == 1
    ed = last_json(rig, "editMessageText")
    assert ed["text"] == "Job 0123abcd: cancelled" and ed["reply_markup"]["inline_keyboard"] == []
    assert last_json(rig, "answerCallbackQuery")["text"] == "Cancelled."


def test_cancel_refused_says_why(rig):
    rig.routes[f"POST /api/jobs/{CJ}/cancel"] = httpx.Response(
        409, json={"detail": "This job is already completed: nothing to cancel."})
    press(rig, f"cy:s:{CJ}")
    assert "already completed" in last_json(rig, "answerCallbackQuery")["text"]
    press(rig, "cy:s:../../api/x", "cy:q:" + CJ)
    assert len([c for c in rig.calls if c.url.path.endswith("/cancel")]) == 1


def test_tracking_keeps_cancel_button_then_stops_on_cancel_without_clips(rig):
    seq = iter([status("queued"), status("processing"), status("cancelled"),
                status("completed", [{"video_url": "/videos/x/a.mp4"}])])
    rig.routes[f"GET /api/status/{CJ}"] = lambda r: next(seq)
    run(rig.bot.track(CHAT, CJ, 7))
    edits = [json.loads(c.content) for c in rig.named("editMessageText")]
    assert [e["text"].splitlines()[0] for e in edits] == ["Job 0123abcd: processing", "Job 0123abcd: cancelled"]
    assert kb_datas(edits[0]["reply_markup"]["inline_keyboard"]) == [f"cj:s:{CJ}"]
    assert edits[1]["reply_markup"]["inline_keyboard"] == []
    assert len(rig.named(f"GET /api/status/{CJ}")) == 3   # polling stopped
    assert rig.named("sendVideo") == [] and rig.texts() == []


def test_done_message_drops_the_cancel_button(rig):
    rig.routes[f"GET /api/status/{CJ}"] = status("completed", [])
    run(rig.bot.track(CHAT, CJ, 7))
    assert last_json(rig, "editMessageText")["reply_markup"]["inline_keyboard"] == []


JOBS = {"jobs": [
    {"job_id": CJ, "status": "processing", "stage": "Transcribing audio", "source": "https://youtu.be/a",
     "position": None, "started_at": 1.0},
    {"job_id": "9999ffff-aaaa", "status": "queued", "position": 2, "source": "talk.mp4", "stage": "x"},
    {"job_id": "8888eeee-bbbb", "status": "processing", "stage": "reading /srv/app/output/x.log"}]}


def test_jobs_lists_active_with_cancel_and_refreshes_after(rig):
    rig.routes["GET /api/jobs/active"] = httpx.Response(200, json=JOBS)
    run(rig.bot.handle_update(msg("/jobs")))
    out = last_json(rig, "sendMessage")
    assert out["text"].splitlines() == [
        "Active jobs:",
        "1. 0123abcd processing: Transcribing audio https://youtu.be/a",
        "2. 9999ffff queued, #2 in line talk.mp4",
        "3. 8888eeee processing"]   # a stage with a path is not shown
    assert kb_datas(out["reply_markup"]["inline_keyboard"]) == [
        f"cj:l:{CJ}", "cj:l:9999ffff-aaaa", "cj:l:8888eeee-bbbb"]
    press(rig, "cj:l:9999ffff-aaaa")
    assert kb_datas(last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]) == [
        "cy:l:9999ffff-aaaa", "cn:l:9999ffff-aaaa"]
    rig.routes["POST /api/jobs/9999ffff-aaaa/cancel"] = httpx.Response(200, json={})
    rig.routes["GET /api/jobs/active"] = httpx.Response(200, json={"jobs": JOBS["jobs"][:1]})
    press(rig, "cy:l:9999ffff-aaaa")
    ed = last_json(rig, "editMessageText")
    assert "9999ffff" not in ed["text"] and "0123abcd" in ed["text"]
    assert kb_datas(ed["reply_markup"]["inline_keyboard"]) == [f"cj:l:{CJ}"]
    rig.routes["GET /api/jobs/active"] = httpx.Response(200, json={"jobs": []})
    run(rig.bot.handle_update(msg("/jobs")))
    assert rig.texts()[-1] == "No jobs queued or running."


def test_help_names_both_cancels(rig):
    run(rig.bot.handle_update(msg("/help")))
    assert "/jobs" in rig.texts()[-1] and "/cancel <id> - cancel a scheduled post" in rig.texts()[-1]


def test_cancel_callbacks_and_jobs_from_unlisted_sender_are_silent(rig):
    run(rig.bot.handle_update(msg("/jobs", user=999)))
    for data in (f"cj:s:{CJ}", f"cy:s:{CJ}", f"cn:l:{CJ}", f"cy:l:{CJ}"):
        run(rig.bot.handle_update(cb(data, user=999)))
        run(rig.bot.handle_update(cb(data, chat=999)))
    assert rig.calls == []


# --- scheduled YouTube uploads ------------------------------------------------------
KEY = f"{JOB}:0"
HOOK = "POST /webhook/abc-secret-path"
NOW = datetime(2026, 11, 14, 10, 0, tzinfo=timezone.utc)   # 15:30 in Asia/Kolkata


def q_rig(tmp_path, now=NOW, deliver=True, **kw):
    r = up_rig(tmp_path, tz="Asia/Kolkata", **kw)
    r.clock = [now]
    r.bot.now = lambda: r.clock[0]
    r.routes[HOOK] = httpx.Response(200, json={"ok": True, "youtube_url": "https://youtu.be/S"})
    if deliver:
        deliver_job(r)
    return r


def due(r):
    """One scheduler check, upload tasks awaited."""
    async def go():
        await r.bot.run_due()
        while r.bot._tasks:
            await asyncio.gather(*list(r.bot._tasks))
    run(go())


def schedule_at(r, when):
    """Confirm a schedule for ``when`` (the Yes button of the confirmation)."""
    press(r, f"qy:{int(when.timestamp())}:{KEY}")


def rec_of(r):
    return r.bot.data["clips"][KEY]


def test_quick_choices_are_kolkata_instants(tmp_path):
    utc = timezone.utc
    assert tb.quick_time("h", NOW, "Asia/Kolkata") == datetime(2026, 11, 14, 11, 0, tzinfo=utc)
    assert tb.quick_time("e", NOW, "Asia/Kolkata") == datetime(2026, 11, 14, 14, 30, tzinfo=utc)
    assert tb.quick_time("m", NOW, "Asia/Kolkata") == datetime(2026, 11, 15, 3, 30, tzinfo=utc)
    assert tb.quick_time("a", NOW, "Asia/Kolkata") == datetime(2026, 11, 15, 12, 30, tzinfo=utc)
    # 23:00 UTC is already 04:30 the next day in Kolkata: "tomorrow" is the local tomorrow.
    late = datetime(2026, 11, 14, 23, 0, tzinfo=utc)
    assert tb.quick_time("m", late, "Asia/Kolkata") == datetime(2026, 11, 16, 3, 30, tzinfo=utc)
    assert tb.quick_time("zz", NOW, "Asia/Kolkata") is None

    r = q_rig(tmp_path)
    press(r, f"q:{KEY}")
    menu = last_json(r, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]
    assert [b["text"] for row in menu for b in row] == [
        "in 1 hour", "today 20:00", "tomorrow 09:00", "tomorrow 18:00", "⌨️ Type date/time", "« Back"]
    # Each button asks to confirm exactly its instant.
    for code, want in (("h", "11:00"), ("e", "14:30"), ("m", "03:30"), ("a", "12:30")):
        press(r, f"qa:{code}:{KEY}")
        yes = last_json(r, "sendMessage")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        epoch = int(yes.split(":")[1])
        assert epoch == int(tb.quick_time(code, NOW, "Asia/Kolkata").timestamp())
        assert datetime.fromtimestamp(epoch, timezone.utc).strftime("%H:%M") == want
    # 20:30 in Kolkata: "today 20:00" is gone.
    r.clock[0] = datetime(2026, 11, 14, 15, 0, tzinfo=utc)
    press(r, f"q:{KEY}")
    menu = last_json(r, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]
    assert "today 20:00" not in [b["text"] for row in menu for b in row]
    press(r, f"qb:{KEY}")   # Back: the normal buttons again
    assert kb_datas(last_json(r, "editMessageCaption")["reply_markup"]["inline_keyboard"])[-1] == f"q:{KEY}"


def test_confirmation_text_and_yes_no(tmp_path):
    r = q_rig(tmp_path)
    press(r, f"qa:e:{KEY}")
    ask = last_json(r, "sendMessage")
    assert ask["text"].splitlines()[0] == "Schedule upload for Sat 14 Nov 2026 20:00 Asia/Kolkata (privacy: unlisted)?"
    assert [b["text"] for b in ask["reply_markup"]["inline_keyboard"][0]] == ["✅ Yes", "✖️ No"]
    press(r, f"qn:{KEY}")
    assert last_json(r, "editMessageText")["text"] == "Not scheduled."
    assert rec_of(r)["state"] == ""
    press(r, ask["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    assert rec_of(r)["state"] == "scheduled" and rec_of(r)["at"] == "2026-11-14T14:30:00+00:00"
    cap = last_json(r, "editMessageCaption")
    assert "🗓 Scheduled for Sat 14 Nov 2026 20:00 Asia/Kolkata" in cap["caption"]
    assert kb_datas(cap["reply_markup"]["inline_keyboard"]) == [f"qc:{KEY}", f"u:{KEY}", f"t:{KEY}"]
    assert r.named(HOOK) == []


def test_typed_time_valid_past_far_and_garbage(tmp_path):
    r = q_rig(tmp_path)
    for text, want in (("garbage", "Use YYYY-MM-DD HH:MM"), ("2026-11-14 15:00", "in the past"),
                       ("2027-02-01 10:00", "more than 60 days")):
        press(r, f"qt:{KEY}")
        assert "YYYY-MM-DD HH:MM (Asia/Kolkata)" in r.texts()[-1]
        run(r.bot.handle_update(msg(text)))
        assert want in r.texts()[-1] and "Schedule upload again" in r.texts()[-1]
    assert rec_of(r)["state"] == ""
    press(r, f"qt:{KEY}")
    run(r.bot.handle_update(msg("2026-11-20 18:45")))
    ask = last_json(r, "sendMessage")
    assert ask["text"].startswith("Schedule upload for Fri 20 Nov 2026 18:45 Asia/Kolkata")
    yes = ask["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert yes == f"qy:{int(datetime(2026, 11, 20, 13, 15, tzinfo=timezone.utc).timestamp())}:{KEY}"
    # The past check holds at Yes time too (a confirmation pressed too late).
    r.clock[0] = datetime(2026, 11, 21, tzinfo=timezone.utc)
    press(r, yes)
    assert "past" in last_json(r, "answerCallbackQuery")["text"] and rec_of(r)["state"] == ""
    assert tb.check_when(NOW + timedelta(days=60), NOW) is None
    assert tb.check_when(NOW + timedelta(days=60, minutes=1), NOW)


def test_schedule_persists_and_fires_the_exact_contract_once(tmp_path):
    r = q_rig(tmp_path)
    schedule_at(r, NOW + timedelta(hours=2))
    r2 = q_rig(tmp_path, deliver=False)   # a restart: same state file
    assert r2.bot.data["clips"][KEY]["state"] == "scheduled"
    due(r2)
    assert r2.named(HOOK) == []           # not due yet
    r2.clock[0] = NOW + timedelta(hours=2, seconds=20)
    due(r2)
    due(r2)
    (post,) = r2.named(HOOK)
    assert post.headers["X-SilentShorts-Secret"] == SECRET
    f = multipart_fields(post)
    assert set(f) == {"video", "title", "description", "tags", "privacy", "job_id", "clip_index"}
    assert f["video"] == b"MP4DATA" and f["title"] == b"Big title" and f["privacy"] == b"unlisted"
    assert f["tags"] == b"ai,n8n" and f["job_id"] == JOB.encode() and f["clip_index"] == b"0"
    assert r2.named(f"GET /api/status/{JOB}")   # fresh signed link from the API
    cap = last_json(r2, "editMessageCaption")["caption"]
    assert "✅ On YouTube: https://youtu.be/S" in cap and "late" not in cap


def test_overdue_at_startup_runs_once_with_late_note(tmp_path):
    r = q_rig(tmp_path)
    schedule_at(r, NOW + timedelta(hours=1))
    # Restarted three hours later: run() checks at once, before any tick.
    r2 = q_rig(tmp_path, deliver=False, now=NOW + timedelta(hours=4))
    stop = asyncio.Event()
    ticks = []

    async def tick(s):
        ticks.append(s)
        while r2.bot._tasks - {asyncio.current_task()}:
            await asyncio.sleep(0)
        stop.set()
        await asyncio.sleep(3600)
    r2.bot.tick_sleep = tick
    polls = []
    r2.routes["getUpdates"] = lambda req: (polls.append(1), len(polls) > 500 and stop.set(), ok([]))[2]

    async def yielding(req):   # a sync mock never yields, so the poll loop would starve the scheduler
        await asyncio.sleep(0)
        return r2._handle(req)
    r2.bot.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(yielding))

    async def go():
        t = asyncio.create_task(r2.bot.run(stop))
        await asyncio.wait_for(t, 5)
    run(go())
    assert ticks == [30]
    assert len(r2.named(HOOK)) == 1
    cap = last_json(r2, "editMessageCaption")["caption"]
    assert "⏰ Ran late: it was scheduled for Sat 14 Nov 2026 16:30 Asia/Kolkata." in cap
    assert "✅ On YouTube" in cap
    due(r2)
    assert len(r2.named(HOOK)) == 1


def test_cancel_upload_now_and_edit_title_before_the_run(tmp_path):
    r = q_rig(tmp_path)
    schedule_at(r, NOW + timedelta(hours=1))
    press(r, f"t:{KEY}")
    run(r.bot.handle_update(msg("Newer title")))
    assert "🗓 Scheduled for" in last_json(r, "editMessageCaption")["caption"]
    press(r, f"qc:{KEY}")
    cap = last_json(r, "editMessageCaption")
    assert "Scheduled" not in cap["caption"] and rec_of(r)["state"] == "" and "at" not in rec_of(r)
    assert kb_datas(cap["reply_markup"]["inline_keyboard"]) == [f"u:{KEY}", f"k:{KEY}", f"t:{KEY}", f"q:{KEY}"]
    r.clock[0] = NOW + timedelta(hours=2)
    due(r)
    assert r.named(HOOK) == []            # cancelled: nothing runs
    schedule_at(r, NOW + timedelta(hours=3))
    press(r, f"u:{KEY}", wait=True)       # ⏫ Upload now
    assert multipart_fields(r.named(HOOK)[0])["title"] == b"Newer title"
    r.clock[0] = NOW + timedelta(hours=5)
    due(r)
    assert len(r.named(HOOK)) == 1


def test_scheduled_upload_uses_the_latest_title(tmp_path):
    r = q_rig(tmp_path)
    schedule_at(r, NOW + timedelta(hours=1))
    press(r, f"t:{KEY}")
    run(r.bot.handle_update(msg("Title after scheduling")))
    r.clock[0] = NOW + timedelta(hours=1)
    due(r)
    assert multipart_fields(r.named(HOOK)[0])["title"] == b"Title after scheduling"


def test_no_double_upload_when_due_and_pressed(tmp_path):
    r = q_rig(tmp_path)
    schedule_at(r, NOW + timedelta(hours=1))
    r.clock[0] = NOW + timedelta(hours=1)

    async def go():
        await r.bot.run_due()                       # due: the upload starts
        await r.bot.handle_update(cb(f"u:{KEY}"))   # Upload now pressed meanwhile
        await r.bot.run_due()                       # next tick
        await r.bot.handle_update(cb(f"q:{KEY}"))
        while r.bot._tasks:
            await asyncio.gather(*list(r.bot._tasks))
    run(go())
    assert len(r.named(HOOK)) == 1
    toasts = [json.loads(c.content).get("text") for c in r.named("answerCallbackQuery")]
    assert toasts[-2:] == ["Already uploading, wait for it.", "Already uploading, wait for it."]


def test_failed_scheduled_upload_offers_buttons_again(tmp_path):
    r = q_rig(tmp_path)
    r.routes[HOOK] = httpx.Response(200, json={"ok": False, "error": f"quota with {SECRET}"})
    schedule_at(r, NOW + timedelta(hours=1))
    r.clock[0] = NOW + timedelta(hours=1)
    due(r)
    cap = last_json(r, "editMessageCaption")
    assert "Upload failed: quota" in cap["caption"] and SECRET not in cap["caption"]
    assert kb_datas(cap["reply_markup"]["inline_keyboard"]) == [f"u:{KEY}", f"k:{KEY}", f"t:{KEY}", f"q:{KEY}"]
    assert rec_of(r)["state"] == "failed"


def test_scheduled_lists_both_kinds_and_cancels(tmp_path):
    r = q_rig(tmp_path, upload_key="K", profile="prof")
    r.routes["GET /api/social/scheduled"] = httpx.Response(200, json={"scheduled_posts": [
        {"job_id": "aaaa1111", "platform": "tiktok", "scheduled_date": "2030-01-01T10:00:00"}]})
    schedule_at(r, NOW + timedelta(hours=1))
    run(r.bot.handle_update(msg("/scheduled")))
    out = last_json(r, "sendMessage")
    assert "1. Big title - Sat 14 Nov 2026 16:30 Asia/Kolkata" in out["text"]
    assert "Upload-Post (id, platform, time):\naaaa1111  tiktok" in out["text"]
    assert kb_datas(out["reply_markup"]["inline_keyboard"]) == [f"qx:{KEY}"]
    press(r, f"qx:{KEY}")
    assert rec_of(r)["state"] == ""
    ed = last_json(r, "editMessageText")
    assert "Big title" not in ed["text"] and "aaaa1111" in ed["text"]
    assert last_json(r, "answerCallbackQuery")["text"] == "Schedule cancelled."


def test_scheduled_without_upload_post_still_lists_youtube(tmp_path):
    r = q_rig(tmp_path)
    run(r.bot.handle_update(msg("/scheduled")))
    assert r.texts()[-1] == "Nothing scheduled."
    schedule_at(r, NOW + timedelta(hours=1))
    run(r.bot.handle_update(msg("/scheduled")))
    assert "1. Big title" in r.texts()[-1] and "UPLOAD_POST_API_KEY" not in r.texts()[-1]
    assert r.named("GET /api/social/scheduled") == []


def test_schedule_button_hidden_and_refused_when_uploads_off(tmp_path):
    r = q_rig(tmp_path, n8n_url="")
    assert "reply_markup" not in multipart_fields(r.named("sendVideo")[0])
    press(r, f"q:{KEY}", f"qy:{int((NOW + timedelta(hours=1)).timestamp())}:{KEY}")
    assert rec_of(r)["state"] == "" and r.named("editMessageReplyMarkup") == []
    assert last_json(r, "answerCallbackQuery")["text"] == "Upload is off on this server."


def test_schedule_callbacks_from_unlisted_sender_are_silent(tmp_path):
    r = q_rig(tmp_path)
    epoch = int((NOW + timedelta(hours=1)).timestamp())
    r.calls.clear()
    for data in (f"q:{KEY}", f"qa:h:{KEY}", f"qt:{KEY}", f"qb:{KEY}", f"qy:{epoch}:{KEY}",
                 f"qn:{KEY}", f"qc:{KEY}", f"qx:{KEY}"):
        run(r.bot.handle_update(cb(data, user=999)))
        run(r.bot.handle_update(cb(data, chat=999)))
    run(r.bot.handle_update(msg("/scheduled", user=999)))
    assert r.calls == [] and rec_of(r)["state"] == ""
    assert str(CHAT) not in r.bot.data["awaiting"]


def test_clips_resends_latest_job_with_buttons_and_keeps_state(tmp_path):
    r = up_rig(tmp_path)
    r.bot.jobs[str(CHAT)] = [JOB]
    run(r.bot.handle_update(msg("/clips")))
    rec = r.bot.data["clips"][f"{JOB}:0"]
    first_msg = rec["msg"]
    datas = kb_datas(r.bot.clip_keyboard(JOB, 0, rec))
    assert any(d.startswith("u:") for d in datas) and any(d.startswith("q:") for d in datas)
    # An edited title and a schedule survive a resend; only the message is new.
    rec.update(title="My title", state="scheduled", at="2026-11-20T12:30:00+00:00")
    run(r.bot.handle_update(msg("/clips " + JOB[:8])))
    rec2 = r.bot.data["clips"][f"{JOB}:0"]
    assert rec2["title"] == "My title" and rec2["state"] == "scheduled"
    assert rec2["msg"] is not None
    assert any(d.startswith("qc:") for d in kb_datas(r.bot.clip_keyboard(JOB, 0, rec2)))


def test_clips_unknown_or_unfinished_job(tmp_path):
    r = up_rig(tmp_path)
    run(r.bot.handle_update(msg("/clips nope")))
    assert r.texts()[-1].startswith("No such job")
    r.bot.jobs[str(CHAT)] = [JOB]
    r.routes[f"GET /api/status/{JOB}"] = status("processing", [])
    run(r.bot.handle_update(msg("/clips")))
    assert "has no finished clips" in r.texts()[-1]


KEEP = f"/api/jobs/{JOB}/clips/0/keep"


def keep_calls(r, method):
    return r.named(f"{method} {KEEP}")


def test_confirm_keeps_the_file_until_a_day_after_the_run(tmp_path):
    r = q_rig(tmp_path)
    r.routes[f"POST {KEEP}"] = httpx.Response(200, json={})
    when = NOW + timedelta(hours=2)
    schedule_at(r, when)
    (post,) = keep_calls(r, "POST")
    assert json.loads(post.content) == {"until": (when + timedelta(days=1)).isoformat()}
    assert "Could not protect" not in last_json(r, "editMessageText")["text"]


def test_keep_failure_still_schedules_with_a_warning(tmp_path):
    r = q_rig(tmp_path)
    r.routes[f"POST {KEEP}"] = httpx.Response(500, json={"detail": f"boom {SECRET}"})
    schedule_at(r, NOW + timedelta(hours=2))
    assert rec_of(r)["state"] == "scheduled"
    text = last_json(r, "editMessageText")["text"]
    assert "could not protect the file from cleanup; it may be deleted after 24 h" in text.lower()
    assert SECRET not in text


def test_keep_dropped_on_cancel_upload_now_and_after_the_run(tmp_path):
    r = q_rig(tmp_path)
    schedule_at(r, NOW + timedelta(hours=1))
    press(r, f"qc:{KEY}")                       # ❌ Cancel schedule
    assert len(keep_calls(r, "DELETE")) == 1
    schedule_at(r, NOW + timedelta(hours=1))
    press(r, f"u:{KEY}", wait=True)             # ⏫ Upload now: dropped once it is done
    assert len(keep_calls(r, "DELETE")) == 2
    assert r.calls.index(r.named(HOOK)[0]) < r.calls.index(keep_calls(r, "DELETE")[1])
    for answer in ({"ok": True, "youtube_url": "https://youtu.be/S"}, {"ok": False, "error": "quota"}):
        r.routes[HOOK] = httpx.Response(200, json=answer)
        rec_of(r)["state"] = ""
        schedule_at(r, r.clock[0] + timedelta(hours=1))
        r.clock[0] += timedelta(hours=1)
        due(r)                                  # the scheduled run, uploaded or failed
    assert len(keep_calls(r, "DELETE")) == 4
    press(r, f"u:{KEY}", wait=True)             # a plain upload never scheduled: no DELETE
    assert len(keep_calls(r, "DELETE")) == 4


# --- job stages and durations ------------------------------------------------------
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
J = "06da17f5-aaaa-bbbb-cccc-ddddeeeeffff"
# (time, line) as the API sends them in logs / log_times; the 1500 line is a late
# download line, after scoring started: it must not move the stage back.
RUN = [(1000, f"Job {J} queued."), (1012, "Job started by worker."), (1013, "Download attempt 1"),
       (1100, "Audio ready ahead of the video, transcribing"), (1300, "Transcribing… 90%"),
       (1472, "🤖 Analyzing with Gemini..."), (1500, "[download] 100% of 1.2GiB")]


def body_of(st, run_, clips=None):
    return {"status": st, "logs": [line for _, line in run_], "log_times": [t for t, _ in run_],
            "result": {"clips": clips} if clips is not None else None}


def test_stage_markers_match_the_dashboard():
    import re
    with open(os.path.join(REPO, "dashboard", "src", "lib", "jobStage.js")) as f:
        js = f.read()
    found = dict(re.findall(r"\{ stage: '(\w+)', re: /(.+?)/ \}", js))
    assert set(found) == {"rendering", "scoring", "transcribing"}
    assert [n for n, _ in tb.MARKERS] == ["rendering", "scoring", "transcribing"]   # same order
    for name, rx in tb.MARKERS:
        assert found[name].replace(r"\/", "/") == rx.pattern, name   # JS escapes "/" in a literal


def test_stage_text_while_running_matches_the_layout():
    b = body_of("processing", RUN)
    head = tb.IntakeBot._head(J[:8], "processing", tb.stage_starts("processing", b["logs"])[0], b)
    assert tb.stage_text(head, "processing", b["logs"], b["log_times"], 1657) == (
        "Job 06da17f5: picking moments\n"
        "✅ Queued 0:12\n"
        "✅ Transcribing 7:40\n"
        "⏳ Picking moments (3:05 so far)\n"
        "· Rendering\n"
        "Total 10:57")


def test_stage_starts_take_the_first_line_and_never_go_back():
    logs = [line for _, line in RUN] + ["Transcribing… 100%", "Found 3 clips!", "Clip 1 ready",
                                        "Detected language: en"]
    times = [t for t, _ in RUN] + [1600, 1700, 1800, 1900]
    cur, starts = tb.stage_starts("processing", logs, times)
    assert cur == 3 and starts == {0: None, 1: 1012, 2: 1472, 3: 1700}
    assert tb.stage_starts("queued", logs, times) == (0, {0: None})   # the API says queued
    assert tb.fmt_duration(59.9) == "0:59" and tb.fmt_duration(3725) == "1:02:05"


def test_completion_shows_every_stage_and_the_total():
    run_ = RUN + [(1800, "🔥 Found 3 clips!"), (2400, "Process finished successfully.")]
    b = body_of("completed", run_, [{}, {}, {}])
    text = tb.stage_text(tb.IntakeBot._head("06da17f5", "completed", 4, b), "completed",
                         b["logs"], b["log_times"], 9999)
    assert text.splitlines() == ["Job 06da17f5: done, 3 clips", "✅ Queued 0:12", "✅ Transcribing 7:40",
                                 "✅ Picking moments 5:28", "✅ Rendering 10:00", "Total 23:20"]


def test_failure_mid_scoring_marks_the_stage_and_keeps_durations():
    b = body_of("failed", RUN + [(1600, "Process failed with exit code 1")])
    text = tb.stage_text(tb.IntakeBot._head("06da17f5", "failed", 2, b), "failed",
                         b["logs"], b["log_times"], 9999)
    assert text.splitlines() == ["Job 06da17f5 failed: Process failed with exit code 1",
                                 "✅ Queued 0:12", "✅ Transcribing 7:40", "❌ Picking moments 2:08",
                                 "· Rendering", "Total 10:00"]


def test_without_log_times_poll_times_stand_in_marked_approximate():
    logs = [line for _, line in RUN]
    for times in (None, [1000, 1012]):   # an older server, or a short list
        text = tb.stage_text("h", "processing", logs, times, 1657, queued_at=990,
                             seen={0: 1001, 1: 1030, 2: 1500})
        assert text.splitlines() == ["h", "✅ Queued ~0:40", "✅ Transcribing ~7:50",
                                     "⏳ Picking moments (~2:37 so far)", "· Rendering", "Total ~11:07"]
    # Nothing known: no durations rather than made-up ones.
    assert tb.stage_text("h", "processing", logs, None, 1657).splitlines() == [
        "h", "✅ Queued", "✅ Transcribing", "⏳ Picking moments", "· Rendering"]


class Clock:
    def __init__(self, rig, t=1000.0):
        self.t = t
        rig.bot.now = lambda: datetime.fromtimestamp(self.t, timezone.utc)
        rig.bot.sleep = self.sleep
        self.slept = []

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


def serve(rig, job, bodies):
    seq = iter(bodies)
    rig.routes[f"GET /api/status/{job}"] = lambda r: httpx.Response(200, json=next(seq))


def test_track_edits_on_stage_change_and_once_a_minute_with_cancel_button(rig):
    clock = Clock(rig)
    started = RUN[:2]   # times 1000, 1012
    serve(rig, J, [body_of("queued", RUN[:1])]            # t=1015: no change, under 60 s: no edit
          + [body_of("processing", started)] * 4          # 1037.5 edit; 1052.5, 1075 no; 1108.75 edit
          + [body_of("processing", RUN)]                  # 1159.4: scoring, edited at once
          + [body_of("completed", RUN + [(1170, "Found 1 clips")], [])])
    run(rig.bot.track(CHAT, J, 7))
    edits = [json.loads(c.content) for c in rig.named("editMessageText")]
    assert clock.slept[:5] == [15.0, 22.5, 15.0, 22.5, 33.75]   # the poll backoff is kept
    assert [e["text"].splitlines()[0] for e in edits] == [
        "Job 06da17f5: transcribing", "Job 06da17f5: transcribing", "Job 06da17f5: picking moments",
        "Job 06da17f5: done, 0 clips"]
    assert "⏳ Transcribing (0:25 so far)" in edits[0]["text"]
    assert "⏳ Transcribing (1:36 so far)" in edits[1]["text"]
    assert all(kb_datas(e["reply_markup"]["inline_keyboard"]) == [f"cj:s:{J}"] for e in edits[:3])
    assert edits[3]["reply_markup"]["inline_keyboard"] == []


def test_track_never_sends_an_unchanged_text(rig, monkeypatch):
    Clock(rig)
    monkeypatch.setattr(tb, "stage_text", lambda head, *a, **k: head)
    serve(rig, J, [body_of("processing", RUN[:2])] * 8 + [body_of("cancelled", RUN[:2])])
    run(rig.bot.track(CHAT, J, 7))
    assert [json.loads(c.content)["text"] for c in rig.named("editMessageText")] == [
        "Job 06da17f5: transcribing", "Job 06da17f5: cancelled"]


def test_track_cancelled_keeps_the_durations_so_far(rig):
    Clock(rig)
    serve(rig, J, [body_of("cancelled", RUN + [(1532, "Job cancelled by the user.")])])
    run(rig.bot.track(CHAT, J, 7))
    ed = last_json(rig, "editMessageText")
    assert ed["text"].splitlines() == ["Job 06da17f5: cancelled", "✅ Queued 0:12", "✅ Transcribing 7:40",
                                       "🛑 Picking moments 1:00", "· Rendering", "Total 8:52"]
    assert ed["reply_markup"]["inline_keyboard"] == []


def test_queued_at_comes_from_the_bot_when_the_server_line_is_missing(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": J})
    clock = Clock(rig, 900.0)
    run(rig.bot.handle_update(msg("https://youtu.be/abc")))
    press(rig, "go")
    assert rig.bot.data["job_settings"][J]["queued_at"] == 900.0
    assert tb.clean_settings(rig.bot.data["job_settings"][J])["priv"] == "private"
    clock.t = 1000.0
    serve(rig, J, [body_of("cancelled", RUN[1:3])])   # cloud view: no "queued" line
    run(rig.bot.track(CHAT, J, 7))
    assert last_json(rig, "editMessageText")["text"].splitlines()[1:3] == ["✅ Queued 1:52", "🛑 Transcribing 0:01"]


def test_jobs_shows_the_stage_and_its_time(rig):
    Clock(rig, 1657.0)
    rig.routes["GET /api/jobs/active"] = httpx.Response(200, json={"jobs": JOBS["jobs"][:1]})
    serve(rig, CJ, [body_of("processing", RUN)])
    run(rig.bot.handle_update(msg("/jobs")))
    assert last_json(rig, "sendMessage")["text"].splitlines()[1] == (
        "1. 0123abcd picking moments (3:05 so far): Transcribing audio https://youtu.be/a")


# --- why this moment ------------------------------------------------------------
def test_caption_shows_why_and_confidence_and_fits_telegram(tmp_path):
    r = Rig(tmp_path, send_files=True)
    r.routes["GET /videos/j/a.mp4"] = httpx.Response(200, content=b"v")
    clip = {"video_url": "/videos/j/a.mp4", "video_title_for_youtube_short": "T",
            "why": "The number lands in the first two seconds.", "confidence": 3}
    run(_deliver(r, clip))
    body = r.named("sendVideo")[0].content.decode("utf-8", "ignore")
    assert "Why: The number lands in the first two seconds." in body
    assert "Confidence: ●●●○○" in body
    # A long reason is cut to 200 characters; the whole caption stays under the limit.
    rec = {"i": 0, "title": "x" * tb.TITLE_CHARS, **tb.explain({"why": "w " * 400, "confidence": 5}),
           "note": "n" * 300, "state": "failed", "error": "e" * 200}
    assert len(rec["why"]) == tb.WHY_CHARS
    text = r.bot.clip_text(rec)
    assert len(text) <= tb.CAPTION_CHARS and "Upload failed" in text


def test_caption_without_why_is_unchanged():
    assert tb.explain({"confidence": 9, "why": "  "}) == {}
    assert tb.explain({"confidence": True}) == {}


# --- pick it yourself (/cut) -----------------------------------------------------
CUTJOB = "c0ffee12-0000-4000-8000-000000000001"


def test_parse_cut_ranges_and_quotes():
    assert tb.parse_clock("75") == 75 and tb.parse_clock("1:15") == 75 and tb.parse_clock("1:02:03") == 3723
    assert tb.parse_clock("1:15.5") == 75.5
    for bad in ("1:75", "", "a:10", "1:2:3:4", "-5", "inf"):
        assert tb.parse_clock(bad) is None
    assert tb.parse_cut("1:20-2:05") == {"start": 80, "end": 125}
    assert tb.parse_cut("80 – 125") == {"start": 80, "end": 125}
    assert tb.parse_cut("2:05-1:20") is None
    assert tb.parse_cut('"mera naam" .. "khatam"') == {"from_text": "mera naam", "to_text": "khatam"}
    assert tb.parse_cut("“so here's the thing” … “that's it”") == {
        "from_text": "so here's the thing", "to_text": "that's it"}
    assert tb.parse_cut("hello there") is None


def cut_rig(tmp_path, api_status=200, api_body=None):
    r = Rig(tmp_path)
    r.bot.jobs[str(CHAT)] = [CUTJOB]
    r.bot.data["job_settings"][CUTJOB] = {**tb.DEFAULTS, "msg": 55}
    new = f"/videos/{CUTJOB}/subtitled_t_clip_3.mp4"
    r.routes["POST /api/clip/cut"] = httpx.Response(api_status, json=api_body or {
        "success": True, "clip_index": 2, "new_video_url": new, "start": 79.7, "end": 125.3})
    r.routes[f"GET /api/status/{CUTJOB}"] = status("completed", [
        {"video_url": "/videos/a.mp4"}, {"video_url": "/videos/b.mp4"},
        {"video_url": new, "video_title_for_youtube_short": "so here is the thing"}])
    return r


def send(rig, update):
    async def go():
        await rig.bot.handle_update(update)
        while rig.bot._tasks:
            await asyncio.gather(*list(rig.bot._tasks))
    run(go())


def test_cut_command_renders_the_range_and_delivers_it(tmp_path):
    r = cut_rig(tmp_path)
    send(r, msg(f"/cut {CUTJOB[:8]} 1:20-2:05"))
    body = json.loads(r.named("POST /api/clip/cut")[0].content)
    assert body == {"job_id": CUTJOB, "start": 80, "end": 125, "reapply_captions": True}
    texts = r.texts()
    assert texts[0].startswith("✂️ Cutting 1:20-2:05 from job c0ffee12")
    assert texts[-1].startswith("3. so here is the thing") and "✂️ Your cut 1:19-2:05" in texts[-1]
    assert f"{CUTJOB}:2" in r.bot.data["clips"]   # the usual record, so the usual buttons work


def test_cut_by_quotes_in_reply_to_a_clip_message(tmp_path):
    r = cut_rig(tmp_path)
    r.bot.data["clips"][f"{CUTJOB}:0"] = {"chat": CHAT, "i": 0, "title": "A", "msg": 91, "state": ""}
    send(r, msg('"mera naam" .. "khatam"', reply_to_message={"message_id": 91}))
    body = json.loads(r.named("POST /api/clip/cut")[0].content)
    assert body["from_text"] == "mera naam" and body["to_text"] == "khatam" and body["job_id"] == CUTJOB


def test_reply_to_the_job_message_and_captions_off(tmp_path):
    r = cut_rig(tmp_path)
    r.bot.data["job_settings"][CUTJOB]["cap"] = "off"
    send(r, msg("75-90", reply_to_message={"message_id": 55}))
    body = json.loads(r.named("POST /api/clip/cut")[0].content)
    assert body["start"] == 75 and body["end"] == 90 and body["reapply_captions"] is False


def test_cut_limits_and_refusals(tmp_path):
    r = cut_rig(tmp_path)
    send(r, msg("/cut 10-12"))
    send(r, msg("/cut 0-200"))
    send(r, msg("/cut nonsense"))
    assert r.named("POST /api/clip/cut") == []
    t = r.texts()
    assert "5 s to 3 min" in t[0] and "5 s to 3 min" in t[1] and t[2].startswith("Usage: /cut")
    # A reply to a message the bot does not know is no cut.
    send(r, msg("1:20-2:05", reply_to_message={"message_id": 12345}))
    assert r.named("POST /api/clip/cut") == []


def test_cut_api_refusal_is_reported(tmp_path):
    r = cut_rig(tmp_path, 409, {"detail": "That part of the video is not on the server any more."})
    send(r, msg("/cut 1:20-2:05"))
    assert r.texts()[-1] == "Could not cut it: That part of the video is not on the server any more."
    r2 = cut_rig(tmp_path, 500, {"detail": "/srv/output/x failed"})
    send(r2, msg("/cut 1:20-2:05"))
    assert r2.texts()[-1] == "Could not cut it: the render failed"


# --- fewer, better clips (top N, then Show more) -------------------------------------
TOPJOB = "70b70b70-0000-4000-8000-000000000002"
RANKED = [{"video_title_for_youtube_short": f"C{n}", "video_url": f"/videos/{TOPJOB}/c{n}.mp4",
           "rank_score": rs} for n, rs in enumerate((0.2, 0.9, 0.5, 0.7, 0.1))]


def top_rig(tmp_path, **kw):
    r = Rig(tmp_path, **kw)
    r.bot.jobs[str(CHAT)] = [TOPJOB]
    r.routes[f"GET /api/status/{TOPJOB}"] = status("completed", RANKED)
    return r


def titles(rig):
    return [t.splitlines()[0] for t in rig.texts() if re.match(r"\d+\. C", t)]


def test_completion_sends_the_top_three_by_rank_then_show_more(tmp_path):
    r = top_rig(tmp_path)
    run(r.bot.track(CHAT, TOPJOB, 7))
    assert titles(r) == ["2. C1", "4. C3", "3. C2"]
    more = last_json(r, "sendMessage")
    assert more["text"] == "2 more clips — ⏬ Show more"
    assert more["reply_markup"]["inline_keyboard"] == [[{"text": "⏬ Show more",
                                                         "callback_data": f"sm:{TOPJOB}"}]]
    assert len(f"sm:{TOPJOB}".encode()) <= 64
    r.calls.clear()
    press(r, f"sm:{TOPJOB}", wait=True)
    assert titles(r) == ["1. C0", "5. C4"]
    assert json.loads(r.named("editMessageText")[-1].content)["text"] == "Sent 2 more clips."
    r.calls.clear()
    press(r, f"sm:{TOPJOB}", wait=True)
    assert titles(r) == [] and last_json(r, "answerCallbackQuery")["text"] == "Already sent."
    # /clips still resends every clip.
    r.calls.clear()
    run(r.bot.handle_update(msg(f"/clips {TOPJOB[:8]}")))
    assert len(titles(r)) == 5


def test_top_clips_is_configurable_and_show_more_is_chat_scoped(tmp_path):
    r = top_rig(tmp_path, top_clips=5)
    run(r.bot.track(CHAT, TOPJOB, 7))
    assert len(titles(r)) == 5 and "Show more" not in r.texts()[-1]
    other = top_rig(tmp_path)
    other.bot.jobs[str(CHAT)] = []
    press(other, f"sm:{TOPJOB}", wait=True)
    assert last_json(other, "answerCallbackQuery")["text"] == "I do not know that job any more."
    assert other.named(f"GET /api/status/{TOPJOB}") == []
    assert tb._int("2", 3) == 2 and tb._int("x", 3) == 3 and tb._int("0", 3) == 1


def test_uploaded_clip_text_omits_drive_when_receiver_has_none(tmp_path):
    r = Rig(tmp_path)
    rec = {"i": 0, "title": "T", "state": "uploaded", "youtube_url": "https://youtu.be/X", "drive_link": None}
    text = r.bot.clip_text(rec)
    assert "✅ On YouTube: https://youtu.be/X" in text and "Drive" not in text
AVATAR_ID = "a" * 32
def card_panel(rig):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j1"})
    run(rig.bot.handle_update(msg("https://example.com/clip.mp4")))
    press(rig, "s:lay:tweet_card")
def say(rig, text):
    run(rig.bot.handle_update(msg(text)))
def card_sent(rig):
    body = form(rig.named("POST /api/process")[0])
    return json.loads(body["tweet_card"]) if "tweet_card" in body else None
def keyboard_labels(rig):
    kb = last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]
    return [b["text"] for row in kb for b in row]
def test_panel_offers_card_details_only_for_tweet_card(rig):
    run(rig.bot.handle_update(msg("https://example.com/clip.mp4")))
    first = last_json(rig, "sendMessage")
    assert "Tweet card" not in first["text"] and "m:tc" not in json.dumps(first["reply_markup"])
    press(rig, "s:lay:tweet_card")
    edited = last_json(rig, "editMessageText")
    assert "Tweet card: defaults" in edited["text"]
    assert "Tweet card details" in json.dumps(edited["reply_markup"], ensure_ascii=False)
    press(rig, "s:lay:split")
    assert "Tweet card" not in last_json(rig, "editMessageText")["text"]
def test_details_menu_offers_every_field_and_skip(rig):
    card_panel(rig)
    press(rig, "m:tc")
    labels = " | ".join(keyboard_labels(rig))
    for word in ("Headline", "Footer", "Date", "Stats", "Name", "Handle", "Verified badge", "Avatar",
                 "Skip, use defaults", "Start"):
        assert word in labels
    assert "Reset to defaults" not in labels and "Save as my default" not in labels
def test_start_without_changes_sends_no_tweet_card(rig):
    card_panel(rig)
    press(rig, "go")
    assert card_sent(rig) is None
    assert form(rig.named("POST /api/process")[0])["layouts"] == "tweet_card"
def test_changed_fields_are_sent_as_a_partial_config(rig):
    card_panel(rig)
    press(rig, "m:tc", "tw:hl")
    assert "double stars" in rig.texts()[-1]
    say(rig, "**Wow** that was close")
    assert "Tweet card: headline changed" in last_json(rig, "editMessageText")["text"]
    press(rig, "tw:st")
    say(rig, "2.5m 54.5k 792")
    press(rig, "tw:ft")
    say(rig, "off")
    press(rig, "tw:dt")
    say(rig, "auto")
    press(rig, "tw:nm")
    say(rig, "My Show")
    press(rig, "tw:hd")
    say(rig, "myshow")
    press(rig, "tc:vb", "go")
    assert card_sent(rig) == {
        "headline": {"text": "**Wow** that was close"},
        "stats": {"retweets": "2.5M", "quote_tweets": "54.5K", "likes": "792"},
        "footer": {"enabled": False}, "date": {"enabled": True, "text": "auto"},
        "profile": {"name": "My Show", "handle": "@myshow", "show_badge": True}}
def test_skip_drops_every_change(rig):
    card_panel(rig)
    press(rig, "tw:hl")
    say(rig, "Changed my mind")
    press(rig, "tk")
    assert card_sent(rig) is None
    assert "j1" in rig.bot.data["job_settings"] and rig.bot.data["job_settings"]["j1"]["tc"] == {}
def test_reset_and_auto_words_clear_overrides(rig):
    card_panel(rig)
    press(rig, "tw:hl")
    say(rig, "Something")
    press(rig, "tw:hl")
    say(rig, "auto")
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {}
    press(rig, "tw:nm")
    say(rig, "Someone")
    press(rig, "tc:reset")
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {}
@pytest.mark.parametrize("field,bad,hint", [
    ("st", "lots of likes", "three counts"), ("st", "1M 2M", "three counts"),
    ("st", "1X 2 3", "three counts"), ("hd", "bad handle!", "handle is letters"),
    ("hd", "@" + "x" * 41, "handle is letters"), ("nm", "n" * 61, "over 60"),
    ("hl", "h" * 201, "over 200"), ("ft", "f" * 81, "over 80"), ("dt", "d" * 81, "over 80")])
def test_bad_input_is_rejected_with_a_message_and_never_blocks(rig, field, bad, hint):
    card_panel(rig)
    press(rig, f"tw:{field}")
    say(rig, bad)
    assert hint in rig.texts()[-1] and "Nothing changed" in rig.texts()[-1]
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {}
    press(rig, "go")
    assert card_sent(rig) is None and "Queued job j1" in rig.texts()[-1]
def test_handle_gets_its_at_sign(rig):
    card_panel(rig)
    press(rig, "tw:hd")
    say(rig, "@already")
    press(rig, "tw:hd")
    say(rig, "added")
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {"profile": {"handle": "@added"}}
def photo_rig(rig, status=200, body=None, file_size=100):
    rig.routes["getFile"] = ok({"file_path": "photos/a.jpg"})
    rig.routes["a.jpg"] = httpx.Response(200, content=b"\xff\xd8fakejpeg")
    rig.routes["POST /api/tweet-card/avatar"] = httpx.Response(
        status, json=body if body is not None else {"id": AVATAR_ID, "url": "/thumbnails/x.png"})
    card_panel(rig)
    press(rig, "tw:av")
    return msg(None, photo=[{"file_id": "small", "file_size": 10},
                            {"file_id": "big", "file_size": file_size}])
def test_photo_avatar_is_uploaded_and_referenced_by_id(rig):
    update = photo_rig(rig)
    run(rig.bot.handle_update(update))
    upload = rig.named("POST /api/tweet-card/avatar")[0]
    assert b"fakejpeg" in upload.content
    assert json.loads(rig.named("getFile")[0].content) == {"file_id": "big"}
    assert rig.texts()[-1] == "Avatar set."
    press(rig, "go")
    assert card_sent(rig) == {"profile": {"avatar": AVATAR_ID}}
def test_image_file_avatar_is_accepted(rig):
    photo_rig(rig)
    run(rig.bot.handle_update(msg(None, document={"file_id": "d1", "file_size": 50,
                                                  "mime_type": "image/png", "file_name": "me.png"})))
    assert b'filename="me.png"' in rig.named("POST /api/tweet-card/avatar")[0].content
    assert rig.texts()[-1] == "Avatar set."
def test_avatar_rejects_a_non_image(rig):
    photo_rig(rig)
    run(rig.bot.handle_update(msg(None, document={"file_id": "d1", "file_size": 50,
                                                  "mime_type": "application/pdf"})))
    assert "not an image" in rig.texts()[-1]
    assert rig.named("POST /api/tweet-card/avatar") == []
    press(rig, "go")
    assert card_sent(rig) is None
def test_avatar_rejects_text_and_too_large(rig):
    photo_rig(rig)
    say(rig, "here you go")
    assert "not an image" in rig.texts()[-1]
    press(rig, "tw:av")
    run(rig.bot.handle_update(msg(None, document={"file_id": "d1", "file_size": 6_000_000,
                                                  "mime_type": "image/png"})))
    assert "over 5 MB" in rig.texts()[-1] and rig.named("POST /api/tweet-card/avatar") == []
@pytest.mark.parametrize("status,body,shown", [
    (415, {"detail": "That file is not a usable image."}, "not a usable image"),
    (413, {"detail": "The image is larger than 5 MB."}, "larger than 5 MB"),
    (0, None, "not reachable")])
def test_avatar_api_errors_are_shown_and_leave_the_card_alone(rig, status, body, shown):
    update = photo_rig(rig, status=status or 200, body=body or {})
    if status == 0:
        def boom(req):
            raise httpx.ConnectError("down")
        rig.routes["POST /api/tweet-card/avatar"] = boom
    run(rig.bot.handle_update(update))
    assert shown in rig.texts()[-1] and "Could not use that image" in rig.texts()[-1]
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {}
def test_avatar_default_word_clears_it(rig):
    run(rig.bot.handle_update(photo_rig(rig)))
    press(rig, "tw:av")
    say(rig, "default")
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {}
def test_server_400_keeps_the_panel_open(rig):
    card_panel(rig)
    rig.routes["POST /api/process"] = httpx.Response(
        400, json={"detail": "Invalid tweet_card config: profile.avatar: unknown avatar id"})
    press(rig, "tw:hl")
    say(rig, "Keep me")
    press(rig, "go")
    assert "unknown avatar id" in rig.texts()[-1]
    panel = rig.bot.data["panels"][str(CHAT)]["7"]
    assert panel["s"]["tc"] == {"headline": {"text": "Keep me"}}
    shown = last_json(rig, "editMessageText")
    assert "Skip, use defaults" in json.dumps(shown["reply_markup"], ensure_ascii=False)
    assert "refused the card details" in shown["text"]
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j9"})
    press(rig, "tk")
    assert "tweet_card" not in form(rig.named("POST /api/process")[-1])
    assert "j9" in rig.bot.data["job_settings"]
def test_save_as_my_default_merges_with_the_saved_profile(rig):
    saved = {"profile": {"name": "Old Name", "handle": "@old"}, "footer": {"text": "kept"}}
    rig.routes["GET /api/tweet-card/profile"] = httpx.Response(200, json={"config": saved, "effective": {}})
    rig.routes["PUT /api/tweet-card/profile"] = httpx.Response(200, json={"config": {}})
    card_panel(rig)
    press(rig, "tc:save")
    assert "Nothing changed" in last_json(rig, "answerCallbackQuery")["text"]
    assert rig.named("PUT /api/tweet-card/profile") == []
    press(rig, "tw:hd")
    say(rig, "@fresh")
    assert "Save as my default" in " ".join(keyboard_labels_after(rig))
    press(rig, "tc:save")
    put = json.loads(rig.named("PUT /api/tweet-card/profile")[0].content)
    assert put == {"profile": {"name": "Old Name", "handle": "@fresh"}, "footer": {"text": "kept"}}
    assert "Saved as your default" in last_json(rig, "answerCallbackQuery")["text"]
def keyboard_labels_after(rig):
    kb = last_json(rig, "editMessageText")["reply_markup"]["inline_keyboard"]
    return [b["text"] for row in kb for b in row]
def test_save_as_my_default_shows_the_api_message(rig):
    rig.routes["GET /api/tweet-card/profile"] = httpx.Response(200, json={"config": {}})
    rig.routes["PUT /api/tweet-card/profile"] = httpx.Response(400, json={"detail": "Invalid tweet_card config: x"})
    card_panel(rig)
    press(rig, "tw:nm")
    say(rig, "Someone")
    press(rig, "tc:save")
    assert "Not saved: Invalid tweet_card config: x" in last_json(rig, "answerCallbackQuery")["text"]
def test_old_presets_load_and_unknown_keys_are_dropped():
    old = {k: v for k, v in tb.DEFAULTS.items() if k != "tc"}
    assert tb.clean_settings(old)["tc"] == {}
    messy = {**old, "lay": "tweet_card", "tc": {
        "headline": {"text": "hi", "bogus": 1, "highlight": "none"}, "nope": {"a": 1},
        "stats": {"likes": "lots", "retweets": "1K"}, "profile": {"avatar": "../etc", "name": "N"},
        "footer": "not a dict"}}
    assert tb.clean_settings(messy)["tc"] == {"headline": {"text": "hi"}, "stats": {"retweets": "1K"},
                                              "profile": {"name": "N"}}
    assert tb.clean_settings({**old, "tc": "junk"})["tc"] == {}
def test_card_details_persist_in_presets_and_load_back(rig):
    card_panel(rig)
    press(rig, "tw:hl")
    say(rig, "Saved headline")
    press(rig, "sv")
    say(rig, "cards")
    press(rig, "tw:hl")
    say(rig, "auto")
    assert rig.bot.data["presets"][str(CHAT)]["cards"]["tc"] == {"headline": {"text": "Saved headline"}}
    press(rig, "ld", "l:cards")
    assert "Tweet card: headline changed" in last_json(rig, "editMessageText")["text"]
    press(rig, "go")
    assert card_sent(rig) == {"headline": {"text": "Saved headline"}}
def test_card_details_are_ignored_for_other_layouts(rig):
    card_panel(rig)
    press(rig, "tw:hl")
    say(rig, "Hidden")
    press(rig, "s:lay:split", "go")
    assert card_sent(rig) is None
    press(rig, "tw:hl")
    assert rig.bot.data["awaiting"] == {}
def test_expired_panel_answers_politely(rig):
    card_panel(rig)
    press(rig, "tw:hl")
    rig.bot.data["panels"][str(CHAT)].clear()
    say(rig, "Late")
    assert "panel is gone" in rig.texts()[-1]
def test_help_mentions_tweet_card_details():
    assert "Tweet card details" in tb.HELP
@pytest.mark.parametrize("text,mode,want", [
    ("1:05-1:40", "exact", {"mode": "exact", "ranges": [[65, 100]]}),
    ("65-100", "exact", {"mode": "exact", "ranges": [[65, 100]]}),
    ("1m5s-1m40s", "exact", {"mode": "exact", "ranges": [[65, 100]]}),
    ("1:05 – 1:40", "exact", {"mode": "exact", "ranges": [[65, 100]]}),
    ("1:05 to 1:40", "exact", {"mode": "exact", "ranges": [[65, 100]]}),
    ("1:05—1:40", "exact", {"mode": "exact", "ranges": [[65, 100]]}),
    ("3:12-3:50;1:05-1:40\n5:00-5:30,6:00-6:20", "exact",
     {"mode": "exact", "ranges": [[65, 100], [192, 230], [300, 330], [360, 380]]}),
    ("01:05:00 - 01:12:30", "part", {"mode": "part", "start": 3900, "end": 4350}),
    ("2:10-7:40", "part", {"mode": "part", "start": 130, "end": 460}),
    ("2m10s to 7m40s", "part", {"mode": "part", "start": 130, "end": 460}),
    ("from 2:10", "part", {"mode": "part", "start": 130, "end": None}),
    ("From 2:10 to 7:40", "part", {"mode": "part", "start": 130, "end": 460}),
    ("to 7:40", "part", {"mode": "part", "start": None, "end": 460}),
    ("2:10-", "part", {"mode": "part", "start": 130, "end": None}),
    ("1:05-1:40, 1:40-2:10", "exact", {"mode": "exact", "ranges": [[65, 100], [100, 130]]}),
])
def test_parse_timestamps_formats(text, mode, want):
    assert tb.parse_timestamps(text, mode) == want
@pytest.mark.parametrize("text,mode,message", [
    ("", "exact", "at least one range"),
    (" , ;", "exact", "at least one range"),
    ("hello", "exact", "not a range"),
    ("1:05", "exact", "not a range"),
    ("a-b", "exact", "could not read"),
    ("1:65-2:00", "exact", "could not read"),
    ("1:40-1:05", "exact", "end must come after"),
    ("1:05-1:05", "exact", "end must come after"),
    ("1:05-1:07", "exact", "must be 5 to 90 seconds"),
    ("1:00-3:00", "exact", "must be 5 to 90 seconds"),
    ("0:10-0:40, 0:30-1:00", "exact", "overlaps"),
    ("1:00-2:00-3:00", "exact", "more than one start and end"),
    ("from 2:10", "exact", "not a range"),
    ("to 7:40", "exact", "needs both"),
    ("; ".join(f"{i}:00-{i}:20" for i in range(11)), "exact", "At most 10"),
    ("2:10-2:40", "part", "at least 60 seconds"),
    ("7:40-2:10", "part", "end must come after"),
    ("1:00-2:00, 3:00-4:00", "part", "one range"),
    ("from", "part", "start, an end"),
    ("-", "part", "start, an end"),
    ("999999:00-999999:30", "exact", "could not read"),
])
def test_parse_timestamps_rejects_nonsense_with_a_message(text, mode, message):
    with pytest.raises(ValueError, match=message):
        tb.parse_timestamps(text, mode)
def test_parse_time_units():
    assert tb.parse_time("1h2m3s") == 3723 and tb.parse_time("90") == 90
    assert tb.parse_time("1:02:03.5") == 3723.5 and tb.parse_time("1m") == 60
    assert tb.parse_time("1m5") == 65 and tb.parse_time("") is None
    assert tb.parse_time("1.2.3") is None and tb.parse_time("m") is None
def ts_panel(rig, text="https://example.com/clip.mp4"):
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j1"})
    run(rig.bot.handle_update(msg(text)))
def ts_of(rig):
    return rig.bot.data["panels"][str(CHAT)]["7"]["s"]["ts"]
def sent_form(rig):
    return form(rig.named("POST /api/process")[0])
def test_timestamps_button_opens_a_small_submenu(rig):
    ts_panel(rig)
    assert "Timestamps: off" in last_json(rig, "sendMessage")["text"]
    assert "m:ts" in json.dumps(last_json(rig, "sendMessage")["reply_markup"])
    press(rig, "m:ts")
    assert keyboard_labels(rig) == ["Part of video", "Exact clips", "Clear", "« Back"]
    press(rig, "sw:p")
    assert "start-end" in rig.texts()[-1] and "2:10-7:40" in rig.texts()[-1]
    press(rig, "sw:x")
    assert "1:05-1:40, 3:12-3:50" in rig.texts()[-1] and "no AI" in rig.texts()[-1]
def test_part_of_video_is_sent_as_source_start_and_end(rig):
    ts_panel(rig)
    press(rig, "m:ts", "sw:p")
    say(rig, "2:10-7:40")
    assert ts_of(rig) == {"mode": "part", "start": 130, "end": 460}
    assert "Part: 2:10 to 7:40" in last_json(rig, "editMessageText")["text"]
    assert "✓ Part of video" in json.dumps(last_json(rig, "editMessageText")["reply_markup"], ensure_ascii=False)
    press(rig, "go")
    body = sent_form(rig)
    assert body["source_start"] == "130" and body["source_end"] == "460"
    assert body["clip_min_seconds"] == "30" and "clip_ranges" not in body
@pytest.mark.parametrize("text,sent", [("from 2:10", {"source_start": "130"}), ("to 7:40", {"source_end": "460"})])
def test_open_ended_part_sends_only_the_side_that_was_given(rig, text, sent):
    ts_panel(rig)
    press(rig, "sw:p")
    say(rig, text)
    press(rig, "go")
    body = sent_form(rig)
    assert {k: v for k, v in body.items() if k.startswith("source_")} == sent
def test_exact_clips_are_sent_as_clip_ranges_and_override_count_and_length(rig):
    ts_panel(rig)
    press(rig, "s:n:5", "sw:x")
    say(rig, "3:12-3:50, 1:05-1:40")
    assert ts_of(rig) == {"mode": "exact", "ranges": [[65, 100], [192, 230]]}
    text = last_json(rig, "editMessageText")["text"]
    assert "Exact clips: 2, first 1:05 to 1:40" in text
    assert "Clips: 5 (exact clips)" in text and "Length: 30-60 (exact clips)" in text
    assert "Clips and Length are ignored" in rig.texts()[-1]
    press(rig, "go")
    body = sent_form(rig)
    assert json.loads(body["clip_ranges"]) == [[65, 100], [192, 230]]
    assert not {"target_clips", "clip_min_seconds", "clip_max_seconds", "source_start", "source_end"} & set(body)
def test_nothing_set_sends_no_timestamp_fields(rig):
    ts_panel(rig)
    press(rig, "go")
    body = sent_form(rig)
    assert not {"clip_ranges", "source_start", "source_end"} & set(body)
    assert "clip_min_seconds" in body
def test_part_and_exact_exclude_each_other_and_the_bot_says_so(rig):
    ts_panel(rig)
    press(rig, "sw:x")
    say(rig, "1:05-1:40")
    press(rig, "sw:p")
    say(rig, "from 2:10")
    assert ts_of(rig) == {"mode": "part", "start": 130, "end": None}
    assert "exclude each other" in rig.texts()[-1]
    press(rig, "sw:x")
    say(rig, "1:05-1:40")
    assert ts_of(rig)["mode"] == "exact" and "exclude each other" in rig.texts()[-1]
    press(rig, "go")
    assert "source_start" not in sent_form(rig) and "clip_ranges" in sent_form(rig)
def test_clear_removes_the_timestamps(rig):
    ts_panel(rig)
    press(rig, "sw:x")
    say(rig, "1:05-1:40")
    press(rig, "ts:c")
    assert ts_of(rig) is None
    assert "Timestamps: off" in last_json(rig, "editMessageText")["text"]
    press(rig, "go")
    assert "clip_ranges" not in sent_form(rig)
def test_bad_timestamps_change_nothing_and_say_why(rig):
    ts_panel(rig)
    press(rig, "sw:x")
    say(rig, "1:05-1:40")
    press(rig, "sw:x")
    say(rig, "1:40-1:05")
    assert "end must come after" in rig.texts()[-1] and "Nothing changed" in rig.texts()[-1]
    assert ts_of(rig) == {"mode": "exact", "ranges": [[65, 100]]}
    press(rig, "sw:p")
    say(rig, "2:10-2:20")
    assert "at least 60 seconds" in rig.texts()[-1]
def test_server_400_on_timestamps_shows_its_message_and_keeps_the_panel(rig):
    ts_panel(rig)
    rig.routes["POST /api/process"] = httpx.Response(400, json={"detail": "Pick at least 60 seconds of the video to clip."})
    press(rig, "sw:p")
    say(rig, "from 2:10")
    press(rig, "go")
    assert "Pick at least 60 seconds" in rig.texts()[-1]
    assert ts_of(rig) == {"mode": "part", "start": 130, "end": None}
    shown = last_json(rig, "editMessageText")
    assert "refused it" in shown["text"] and "Start" in json.dumps(shown["reply_markup"], ensure_ascii=False)
    rig.routes["POST /api/process"] = httpx.Response(200, json={"job_id": "j9"})
    press(rig, "ts:c", "go")
    assert "j9" in rig.bot.data["job_settings"]
def test_timestamps_are_never_stored_in_presets(rig):
    ts_panel(rig)
    press(rig, "sw:x")
    say(rig, "1:05-1:40")
    press(rig, "sv")
    say(rig, "mine")
    saved = rig.bot.data["presets"][str(CHAT)]["mine"]
    assert saved["ts"] is None and set(saved) == set(tb.DEFAULTS)
    press(rig, "sv")
    say(rig, "mine")
    press(rig, "ow:y")
    assert rig.bot.data["presets"][str(CHAT)]["mine"]["ts"] is None
    assert tb.clean_settings({**tb.DEFAULTS, "ts": {"mode": "exact", "ranges": [[1, 9]]}})["ts"] is None
def test_loading_a_preset_keeps_the_timestamps_of_the_job(rig):
    ts_panel(rig)
    rig.bot.data["presets"][str(CHAT)] = {"p": {**tb.DEFAULTS, "n": "8"}}
    press(rig, "sw:x")
    say(rig, "1:05-1:40")
    press(rig, "ld", "l:p")
    assert ts_of(rig) == {"mode": "exact", "ranges": [[65, 100]]}
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["n"] == "8"
def panel_of(rig):
    return rig.bot.data["panels"][str(CHAT)]["7"]
@pytest.mark.parametrize("text,want", [
    ("https://youtu.be/xyz 1:05-1:40, 3:12-3:50", {"mode": "exact", "ranges": [[65, 100], [192, 230]]}),
    ("1:05-1:40 https://youtu.be/xyz", {"mode": "exact", "ranges": [[65, 100]]}),
    ("https://youtu.be/xyz\n1:05-1:40\n3:12-3:50", {"mode": "exact", "ranges": [[65, 100], [192, 230]]}),
    ("https://youtu.be/xyz from 2:10 to 7:40", {"mode": "part", "start": 130, "end": 460}),
    ("https://youtu.be/xyz from 2:10", {"mode": "part", "start": 130, "end": None}),
    ("https://youtu.be/xyz to 7:40", {"mode": "part", "start": None, "end": 460}),
    ("https://youtu.be/xyz?t=90 1:05-1:40", {"mode": "exact", "ranges": [[65, 100]]}),
])
def test_link_message_with_timestamps_fills_the_panel(rig, text, want):
    ts_panel(rig, text)
    assert panel_of(rig)["s"]["ts"] == want
    assert "Timestamps: off" not in last_json(rig, "sendMessage")["text"]
@pytest.mark.parametrize("text", [
    "https://youtu.be/xyz", "https://youtu.be/xyz?t=90", "https://www.youtube.com/watch?v=xyz&t=1m5s",
    "https://youtu.be/xyz?t=90 watch this", "https://youtu.be/xyz 90", "https://youtu.be/xyz, please",
    "https://youtu.be/xyz tomorrow 10-11"])
def test_link_without_clear_timestamps_leaves_the_panel_at_defaults(rig, text):
    ts_panel(rig, text)
    assert panel_of(rig)["s"]["ts"] is None and "note" not in panel_of(rig)
    assert "Timestamps: off" in last_json(rig, "sendMessage")["text"]
@pytest.mark.parametrize("text", ["https://youtu.be/xyz 1:05-1:07", "https://youtu.be/xyz 2:10-7:40",
                                  "https://youtu.be/xyz 1:05"])
def test_ambiguous_timestamps_in_a_link_message_are_ignored_with_a_note(rig, text):
    ts_panel(rig, text)
    assert panel_of(rig)["s"]["ts"] is None
    assert "were ignored" in panel_of(rig)["note"] and "were ignored" in last_json(rig, "sendMessage")["text"]
def test_help_mentions_timestamps(rig):
    run(rig.bot.handle_update(msg("/help")))
    assert "Timestamps" in rig.texts()[-1] and "Exact clips" in rig.texts()[-1]
