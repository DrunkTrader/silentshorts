"""The Telegram queue panel: /queue, /visibility, per-item buttons and Schedule all
pending, all through the publish_queue facade, for Drive items (no chat, no message)."""
import json
from datetime import timedelta

import pytest

from silentshorts.integrations import publish_queue as pq
from silentshorts.integrations import queue_panel as qp
from test_publish_queue import CHAT, CLIP, JOB, NOW0, Rig, drive, key, run, seed  # noqa: F401


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path, tz="Europe/Berlin")
    yield r
    pq.unregister(r.bot)


def say(rig, text):
    run(rig.bot.handle_update({"update_id": 1, "message": {"chat": {"id": CHAT}, "from": {"id": CHAT}, "text": text}}))


def press(rig, data, mid=9):
    async def go():
        await rig.bot.handle_update({"update_id": 2, "callback_query": {
            "id": "q", "from": {"id": CHAT}, "data": data, "message": {"message_id": mid, "chat": {"id": CHAT}}}})
        await rig.settle()
    run(go())


def sent(rig, method):
    return [json.loads(c.content) for c in rig.calls if c.url.path.endswith("/" + method)]


def toast(rig):
    return sent(rig, "answerCallbackQuery")[-1].get("text")


def shown(rig):
    """(text, button callback_data) of the last message sent or edited."""
    msgs = [json.loads(c.content) for c in rig.calls
            if c.url.path.endswith(("/sendMessage", "/editMessageText"))]
    body = msgs[-1]
    return body["text"], [b["callback_data"] for row in body["reply_markup"]["inline_keyboard"] for b in row]


def many(rig, n, **kw):
    clips = [{**CLIP, "video_title_for_youtube_short": f"T{i}"} for i in range(n)]
    run(pq.enqueue(JOB, drive(), clips))
    rig.calls.clear()


def test_queue_lists_waiting_then_scheduled_then_failed_then_finished(rig):
    many(rig, 4)
    rig.bot.data["clips"][key(0)].update(state="uploaded", youtube_url="https://youtu.be/V")
    rig.bot.data["clips"][key(1)].update(state="failed", error="boom")
    rig.bot.data["clips"][key(2)].update(state="scheduled", at=(NOW0 + timedelta(hours=3)).isoformat())
    say(rig, "/queue")
    text, buttons = shown(rig)
    lines = [ln for ln in text.splitlines() if ln[:2] in ("1.", "2.", "3.", "4.")]
    assert [t in ln for t, ln in zip(("T3", "T2", "T1", "T0"), lines)] == [True] * 4
    assert "waiting · private (default)" in lines[0]
    assert "Wed 01 May 2030 15:00 Europe/Berlin" in lines[1]
    assert "failed: boom" in lines[2] and "on YouTube" in lines[3]
    assert "1 waiting, 1 scheduled, 1 failed" in text and "Uploads today: 0/6" in text
    assert [b for b in buttons if b.startswith("qd:")] == [f"qd:{key(i)}" for i in (3, 2, 1, 0)]
    assert "qs:" in buttons


def test_queue_is_paginated(rig):
    many(rig, 7)
    say(rig, "/queue")
    text, buttons = shown(rig)
    assert "Page 1 of 2" in text and "ql:1" in buttons and "ql:0" in buttons
    assert len([b for b in buttons if b.startswith("qd:")]) == 5
    press(rig, "ql:1")
    text, buttons = shown(rig)
    assert "Page 2 of 2" in text and len([b for b in buttons if b.startswith("qd:")]) == 2 and "ql:0" in buttons


def test_empty_queue_and_the_panel_without_a_registered_bot(rig):
    say(rig, "/queue")
    assert rig.sent_text()[-1] == "The publish queue is empty."
    pq.unregister(rig.bot)
    say(rig, "/visibility")
    assert "Default visibility: private" in rig.sent_text()[-1]


def test_item_detail_buttons_follow_the_transition_table(rig):
    seed(rig)
    for state in pq.STATES:
        rig.bot.data["clips"][key()]["state"] = state
        item = pq.get_item(key())
        press(rig, f"qd:{key()}")
        _, buttons = shown(rig)
        for head, action in (("qu", "upload_now"), ("qk", "skip"), ("qr", "retry"), ("qe", "unschedule")):
            assert (f"{head}:{key()}" in buttons) == qp.can(item, action), (state, action)
        assert (f"qm:{key()}" in buttons) == (state in pq.TRANSITIONS["schedule"][0])


def test_drive_item_cycles_visibility_and_can_follow_the_default_again(rig):
    seed(rig)
    press(rig, f"qd:{key()}")
    assert "Visibility: private (follows the default)" in shown(rig)[0]
    press(rig, f"qv:{key()}")
    assert pq.get_item(key())["privacy"] == "unlisted" and "unlisted (set for this video)" in shown(rig)[0]
    press(rig, f"qv:{key()}")
    press(rig, f"qv:{key()}")
    assert pq.get_item(key())["privacy"] == "private"
    assert f"qw:{key()}" in shown(rig)[1]
    press(rig, f"qw:{key()}")
    assert pq.get_item(key())["privacy"] is None


def test_drive_item_approve_at_a_quick_time_then_unschedule(rig):
    seed(rig)
    press(rig, f"qm:{key()}")
    markup = sent(rig, "editMessageReplyMarkup")[-1]["reply_markup"]["inline_keyboard"]
    flat = [b["callback_data"] for row in markup for b in row]
    assert f"qa:h:{key()}" in flat and f"qd:{key()}" in flat
    press(rig, f"qa:h:{key()}")
    confirm = shown(rig)
    assert "Schedule upload for" in confirm[0]
    yes = next(b for b in confirm[1] if b.startswith("qy:"))
    press(rig, yes)
    item = pq.get_item(key())
    assert item["state"] == "scheduled" and item["publish_at"] == (NOW0 + timedelta(hours=1)).isoformat()
    assert not any(c.url.path.endswith("/keep") for c in rig.calls)
    press(rig, f"qd:{key()}")
    assert "Upload at: Wed 01 May 2030 13:00 Europe/Berlin" in shown(rig)[0]
    press(rig, f"qe:{key()}")
    assert pq.get_item(key())["state"] == "pending" and pq.get_item(key())["publish_at"] is None


def test_drive_item_typed_time_works_without_a_chat(rig):
    seed(rig)
    press(rig, f"qt:{key()}")
    say(rig, "2030-05-02 18:30")
    text, buttons = shown(rig)
    assert "Schedule upload for" in text
    press(rig, next(b for b in buttons if b.startswith("qy:")))
    assert pq.get_item(key())["publish_at"] == "2030-05-02T16:30:00+00:00"


def test_a_failed_item_cannot_be_scheduled_without_retry(rig):
    seed(rig)
    rig.bot.data["clips"][key()].update(state="failed", error="boom")
    press(rig, f"qy:{int((NOW0 + timedelta(hours=2)).timestamp())}:{key()}")
    assert pq.get_item(key())["state"] == "failed"
    press(rig, f"qr:{key()}")
    assert pq.get_item(key())["state"] == "pending"


def test_skip_and_retry_buttons(rig):
    seed(rig, n=2)
    press(rig, f"qk:{key(0)}")
    assert pq.get_item(key(0))["state"] == "skipped" and toast(rig) == "Skipped."
    rig.bot.data["clips"][key(1)].update(state="failed")
    press(rig, f"qr:{key(1)}")
    assert pq.get_item(key(1))["state"] == "pending"
    press(rig, f"qk:{key(0)}")
    assert "cannot skip" in toast(rig)


def test_upload_now_from_the_panel_uploads_a_drive_item(rig):
    seed(rig)
    press(rig, f"qu:{key()}")
    assert pq.get_item(key())["state"] == "uploaded" and len(rig.uploads()) == 1


def test_upload_now_over_the_cap_says_why(rig, monkeypatch):
    monkeypatch.setenv("YOUTUBE_DAILY_CAP", "1")
    seed(rig, n=2)
    press(rig, f"qu:{key(0)}")
    press(rig, f"qu:{key(1)}")
    assert "Daily upload limit reached: 1 per UTC day" in toast(rig)
    assert "Daily upload limit reached" in shown(rig)[0]
    assert pq.get_item(key(1))["state"] == "pending"


def test_forced_private_is_visible_in_the_list_and_the_clip_text(rig):
    seed(rig, state="uploaded", forced_private=True, requested_privacy="public",
         youtube_url="https://youtu.be/V")
    say(rig, "/queue")
    assert "kept private by YouTube (asked public)" in shown(rig)[0]
    assert "kept private although public was requested" in rig.bot.clip_text(rig.bot.data["clips"][key()]).replace("it ", "")


def test_visibility_command_and_buttons_set_the_queue_default(rig):
    seed(rig, n=2)
    rig.bot.data["clips"][key(1)]["privacy"] = "public"
    say(rig, "/visibility")
    text, buttons = shown(rig)
    assert "Default visibility: private" in text
    assert "Applies to videos still in the queue that follow the default." in text
    assert buttons == ["vd:private", "vd:unlisted", "vd:public"]
    press(rig, "vd:unlisted")
    assert pq.settings()["default_privacy"] == "unlisted" and "unlisted" in toast(rig)
    assert "✓ unlisted" in json.dumps(sent(rig, "editMessageText")[-1], ensure_ascii=False)
    assert pq.get_item(key(0))["effective_privacy"] == "unlisted"
    assert pq.get_item(key(1))["effective_privacy"] == "public"
    say(rig, "/visibility public")
    assert pq.settings()["default_privacy"] == "public"
    say(rig, "/visibility friends")
    assert "Use /visibility" in rig.sent_text()[-1] and pq.settings()["default_privacy"] == "public"


def test_schedule_all_pending_spaces_items_in_queue_order(rig):
    many(rig, 3)
    rig.bot.data["clips"][key(1)]["state"] = "skipped"
    press(rig, "qs:")
    text, buttons = shown(rig)
    assert "Schedule 2 waiting" in text and "qi:h" in buttons
    press(rig, "qi:h")
    text, buttons = shown(rig)
    assert "First video" in text and buttons[:3] == ["qo:h:6", "qo:h:12", "qo:h:24"]
    press(rig, "qo:h:12")
    start = NOW0 + timedelta(hours=1)
    assert pq.get_item(key(0))["publish_at"] == start.isoformat()
    assert pq.get_item(key(2))["publish_at"] == (start + timedelta(hours=12)).isoformat()
    assert pq.get_item(key(1))["state"] == "skipped"
    assert "Scheduled 2 of 2" in toast(rig) and "Scheduled 2 of 2" in shown(rig)[0]


def test_schedule_all_stops_at_the_first_refused_time(rig):
    many(rig, 4)
    press(rig, "qo:m:24")
    assert "Scheduled 4 of 4" in toast(rig)
    many_more = [{**CLIP, "video_title_for_youtube_short": f"M{i}"} for i in range(70)]
    run(pq.enqueue("job-two", drive(), many_more))
    press(rig, "qo:m:24")
    done = [i for i in pq.view()["items"] if i["job_id"] == "job-two" and i["state"] == "scheduled"]
    assert 0 < len(done) < 70 and "Scheduled" in toast(rig)
    assert "60 days" in shown(rig)[0]


def test_enqueue_notice_has_an_open_queue_button(rig):
    run(pq.enqueue(JOB, drive(), [CLIP, CLIP]))
    body = sent(rig, "sendMessage")[-1]
    assert "2 new clips" in body["text"] and "here or in the dashboard" in body["text"]
    assert body["reply_markup"]["inline_keyboard"] == [[{"text": "📋 Open queue", "callback_data": "ql:0"}]]
    press(rig, "ql:0")
    assert "Publish queue: 2 waiting" in shown(rig)[0]


def test_unknown_item_and_help(rig):
    press(rig, "qd:nope:0")
    assert toast(rig) == "unknown queue item"
    say(rig, "/help")
    assert "/queue" in rig.sent_text()[-1] and "/visibility" in rig.sent_text()[-1]


def test_a_title_typed_in_telegram_is_cleaned_like_the_dashboards(rig):
    seed(rig)
    press(rig, f"t:{key()}")
    say(rig, "  <b>New</b>   title ")
    assert pq.get_item(key())["title"] == "bNew/b title"
    press(rig, f"t:{key()}")
    say(rig, "<>")
    assert pq.get_item(key())["title"] == "bNew/b title" and "Title unchanged" in rig.sent_text()[-1]
    rig.bot.data["clips"][key()]["state"] = "uploaded"
    press(rig, f"t:{key()}")
    say(rig, "late")
    assert pq.get_item(key())["title"] == "bNew/b title"
