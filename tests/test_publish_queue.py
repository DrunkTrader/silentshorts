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
    for bad in ("a", [1], [str(i) for i in range(31)]):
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
