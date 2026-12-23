"""Publish slots: the next free time, auto_schedule on enqueue, and the queue without Telegram."""
import asyncio
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from silentshorts.integrations import publish_queue as pq
from silentshorts.integrations import telegram_bot as tb
from test_publish_queue import CLIP, JOB, NOW0, UUID, Rig, api, drive, key, rig, run  # noqa: F401

UTC = timezone.utc
TIMES = (time(9), time(14), time(19))


def at(day, hour, minute=0):
    return datetime(2030, 5, day, hour, minute, tzinfo=UTC)


def fill(now, n, times=TIMES, zone=UTC, cap=6, taken=(), used_today=0):
    """The slots ``n`` clips get one after the other."""
    taken, got = list(taken), []
    for _ in range(n):
        got.append(pq.next_slot(now, taken, times, zone, cap, used_today))
        taken.append(got[-1])
    return got


def test_slots_follow_one_another_and_roll_to_the_next_day():
    assert fill(at(1, 10), 4) == [at(1, 14), at(1, 19), at(2, 9), at(2, 14)]


def test_a_slot_that_is_now_or_taken_is_skipped():
    assert pq.next_slot(at(1, 14), [], TIMES, UTC, 6) == at(1, 19)
    assert pq.next_slot(at(1, 10), [at(1, 14)], TIMES, UTC, 6) == at(1, 19)
    assert pq.next_slot(at(1, 10), [at(1, 15)], TIMES, UTC, 6) == at(1, 14)


def test_the_cap_counts_every_scheduled_clip_of_the_utc_day():
    assert fill(at(1, 0), 3, cap=2) == [at(1, 9), at(1, 14), at(2, 9)]
    assert pq.next_slot(at(1, 0), [at(1, 11), at(1, 12)], TIMES, UTC, 2) == at(2, 9)


def test_todays_uploads_and_overdue_clips_use_todays_room():
    assert pq.next_slot(at(2, 10), [], TIMES, UTC, 2, used_today=2) == at(3, 9)
    assert pq.next_slot(at(2, 10), [at(1, 19)], TIMES, UTC, 2, used_today=1) == at(3, 9)


def test_times_are_local_and_the_cap_day_is_utc():
    kolkata = ZoneInfo("Asia/Kolkata")   # +05:30: 05:00 and 06:00 local fall on two UTC days
    got = fill(at(1, 0), 3, times=(time(5), time(6)), zone=kolkata, cap=1)
    assert got == [at(1, 0, 30), at(2, 0, 30), at(3, 0, 30)]


def test_a_slot_keeps_its_local_time_across_a_clock_change():
    ny = ZoneInfo("America/New_York")    # clocks go forward on 10 March 2030
    got = fill(datetime(2030, 3, 9, 20, tzinfo=UTC), 2, times=(time(9),), zone=ny)
    assert [t.hour for t in got] == [13, 13]
    assert fill(datetime(2030, 3, 8, 20, tzinfo=UTC), 1, times=(time(9),), zone=ny)[0].hour == 14


def test_no_slot_when_every_day_is_full():
    taken = [at(1, 0) + timedelta(days=d, hours=1) for d in range(pq.SLOT_DAYS + 2)]
    assert pq.next_slot(at(1, 0), taken, TIMES, UTC, 1) is None


def test_slot_times_from_the_environment(monkeypatch, caplog):
    monkeypatch.delenv("PUBLISH_SLOTS", raising=False)
    assert pq.slot_times() == pq.DEFAULT_SLOTS
    monkeypatch.setenv("PUBLISH_SLOTS", " 18:30, 8:00,18:30,noon ")
    assert pq.slot_times() == (time(8), time(18, 30)) and "noon" in caplog.text
    monkeypatch.setenv("PUBLISH_SLOTS", "noon")
    assert pq.slot_times() == pq.DEFAULT_SLOTS


# --- auto_schedule on enqueue --------------------------------------------------
@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("PUBLISH_SLOTS", "YOUTUBE_DAILY_CAP", "YOUTUBE_DEFAULT_PRIVACY"):
        monkeypatch.delenv(name, raising=False)


def test_auto_schedule_over_http_fills_the_slots_once(api, rig):
    client, _ = api
    body = {"job_id": UUID, "source": {"kind": "drive", "name": "a.mp4", "drive_file_id": "f1"},
            "auto_schedule": True}
    first = client.post("/api/publish-queue/enqueue", json=body).json()
    assert first == {"added": 2, "not_scheduled": None, "scheduled": [
        {"id": f"{UUID}:0", "publish_at": NOW0.replace(hour=14).isoformat()},
        {"id": f"{UUID}:1", "publish_at": NOW0.replace(hour=19).isoformat()}]}
    again = client.post("/api/publish-queue/enqueue", json=body).json()
    assert again == {"added": 0, "scheduled": [], "not_scheduled": None}
    items = client.get("/api/publish-queue").json()["items"]
    assert [i["state"] for i in items] == ["scheduled"] * 2
    assert {i["effective_privacy"] for i in items} == {"private"}
    assert len([c for c in rig.calls if c.url.path.endswith("/keep")]) == 2   # files protected from cleanup
    assert "2 new clips from a.mp4 scheduled, the first for Wed 01 May 2030 14:00 UTC." in rig.sent_text()


def test_a_second_job_continues_after_the_first(rig):
    async def go():
        await pq.enqueue(JOB, drive(), [CLIP, CLIP], auto_schedule=True)
        return await pq.enqueue("job-two", drive(), [CLIP], auto_schedule=True)
    got = run(go())["scheduled"]
    assert got == [{"id": "job-two:0", "publish_at": (NOW0 + timedelta(days=1)).replace(hour=9).isoformat()}]


def test_auto_schedule_leaves_other_jobs_and_skipped_clips_alone(rig):
    async def go():
        await pq.enqueue("job-two", drive(), [CLIP])
        await pq.enqueue(JOB, drive(), [CLIP, CLIP])
        await pq.patch(key(0), {"action": "skip"})
        return await pq.enqueue(JOB, drive(), [CLIP, CLIP], auto_schedule=True)
    assert [s["id"] for s in run(go())["scheduled"]] == [key(1)]
    assert pq.get_item("job-two:0")["state"] == "pending"


def test_clips_stay_pending_with_a_reason_when_uploads_are_off(tmp_path):
    r = Rig(tmp_path, n8n_url="")
    try:
        got = run(pq.enqueue(JOB, drive(), [CLIP], auto_schedule=True))
        assert got == {"added": 1, "scheduled": [], "not_scheduled": "uploads are off on this server"}
        assert pq.get_item(key())["state"] == "pending"
    finally:
        pq.unregister(r.bot)


# --- the queue without Telegram -------------------------------------------------
HOOKED = {"N8N_UPLOAD_WEBHOOK_URL": "http://127.0.0.1:9/hook", "N8N_WEBHOOK_SECRET": "s"}


def test_queue_only_needs_a_webhook_with_its_secret_and_no_bot(monkeypatch):
    for name in ("FEATURE_TELEGRAM", "FEATURE_YOUTUBE_UPLOAD", "DISABLED_FEATURES"):
        monkeypatch.delenv(name, raising=False)
    assert tb.queue_only(HOOKED)
    bot = {"TELEGRAM_INTAKE_TOKEN": "t", "TELEGRAM_ALLOWED_CHAT_IDS": "42"}
    assert not tb.queue_only({**HOOKED, **bot})
    assert tb.queue_only({**HOOKED, "TELEGRAM_INTAKE_TOKEN": "t"})   # no allowlist: the bot is off
    assert not tb.queue_only({**HOOKED, "N8N_WEBHOOK_SECRET": ""})
    assert not tb.queue_only({})
    monkeypatch.setenv("FEATURE_TELEGRAM", "0")
    assert tb.queue_only({**HOOKED, "TELEGRAM_INTAKE_TOKEN": "t"})
    monkeypatch.setenv("FEATURE_YOUTUBE_UPLOAD", "0")
    assert not tb.queue_only(HOOKED)


def test_run_queue_only_uploads_due_clips_and_never_calls_telegram(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    pq.unregister(rig.bot)
    seen, client = {}, httpx.AsyncClient
    monkeypatch.setattr(tb.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(rig._handle)))
    env = {"TELEGRAM_INTAKE_TOKEN": "real-token", "TELEGRAM_ALLOWED_CHAT_IDS": "42",
           "TELEGRAM_STATE_PATH": str(tmp_path / "state.json"), "N8N_UPLOAD_WEBHOOK_URL": "http://hook.invalid/upload",
           "N8N_WEBHOOK_SECRET": "s"}

    async def go():
        task = asyncio.create_task(tb.run_queue_only(env=env))
        await asyncio.sleep(0.05)
        seen["running"] = pq.running()
        await pq.enqueue(JOB, drive(), [CLIP], auto_schedule=True)
        bot = pq._bot
        bot.now = lambda: datetime.now(UTC) + timedelta(days=2)
        await bot.run_due()
        await asyncio.gather(*list(bot._tasks))
        seen["state"] = pq.get_item(key())["state"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    run(go())
    assert seen == {"running": True, "state": "uploaded"} and not pq.running()
    assert len(rig.uploads()) == 1
    assert not [c for c in rig.calls if "telegram" in c.url.host]


@pytest.mark.parametrize("token, starts", [("", True), ("t", False)])
def test_the_api_starts_the_queue_alone_only_without_a_bot(monkeypatch, tmp_path, token, starts):
    app_module = pytest.importorskip("silentshorts.api.app")
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(app_module, "_stopping", False)
    monkeypatch.setattr(app_module, "_flag_stop_signals", lambda: None)
    for name, value in {**HOOKED, "TELEGRAM_INTAKE_TOKEN": token, "TELEGRAM_ALLOWED_CHAT_IDS": "42", "FEATURE_TELEGRAM": "",
                        "FEATURE_YOUTUBE_UPLOAD": ""}.items():
        monkeypatch.setenv(name, value)
    calls = []

    async def rec(is_active):
        calls.append(is_active())

    async def bot(is_active=None):
        pass
    monkeypatch.setattr(tb, "run_queue_only", rec)
    monkeypatch.setattr(tb, "run_from_env", bot)

    async def go():
        async with app_module.lifespan(app_module.app):
            await asyncio.sleep(0)
    asyncio.run(go())
    assert calls == ([True] if starts else [])
