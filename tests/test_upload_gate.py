"""Auto-upload gate (score floor, rolling daily cap) and the upload speed cap."""
import asyncio
import io
import json

import pytest

from silentshorts.integrations import upload_gate as gate
from silentshorts.integrations import youtube_upload as yu

DAY = 24 * 3600


@pytest.fixture(autouse=True)
def in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)   # output/ resolves from the cwd, never the repo's own
    for var in ("UPLOAD_MIN_SCORE", "UPLOAD_DAILY_CAP", "UPLOAD_MAX_MBPS"):
        monkeypatch.delenv(var, raising=False)


# --- score floor -----------------------------------------------------------
def test_default_floor_is_60():
    assert gate.should_upload(60, uploaded_today=0)[0] is True
    ok, why = gate.should_upload(59.9, uploaded_today=0)
    assert ok is False and "below" in why


def test_floor_from_argument_and_env(monkeypatch):
    assert gate.should_upload(50, floor=50, uploaded_today=0)[0] is True
    monkeypatch.setenv("UPLOAD_MIN_SCORE", "80")
    assert gate.should_upload(79, uploaded_today=0)[0] is False
    assert gate.should_upload(80, uploaded_today=0)[0] is True


@pytest.mark.parametrize("value", ["abc", "-5"])
def test_a_bad_env_floor_falls_back_to_60(monkeypatch, value):
    monkeypatch.setenv("UPLOAD_MIN_SCORE", value)
    assert gate.should_upload(59, uploaded_today=0)[0] is False
    assert gate.should_upload(60, uploaded_today=0)[0] is True


@pytest.mark.parametrize("score", [None, "", "high", float("nan")])
def test_no_usable_score_is_refused(score):
    assert gate.should_upload(score, uploaded_today=0)[0] is False


# --- daily cap -------------------------------------------------------------
def test_default_cap_is_70():
    assert gate.should_upload(90, uploaded_today=69)[0] is True
    ok, why = gate.should_upload(90, uploaded_today=70)
    assert ok is False and "cap" in why


def test_cap_from_env(monkeypatch):
    monkeypatch.setenv("UPLOAD_DAILY_CAP", "2")
    assert gate.should_upload(90, uploaded_today=1)[0] is True
    assert gate.should_upload(90, uploaded_today=2)[0] is False


def test_recorded_uploads_count_for_24_hours():
    t0 = 1_000_000.0
    assert gate.uploads_in_last_24h(now=t0) == 0
    gate.record_upload(now=t0)
    assert gate.record_upload(now=t0 + 3600) == 2
    assert gate.uploads_in_last_24h(now=t0 + 3600) == 2
    assert gate.uploads_in_last_24h(now=t0 + DAY) == 1        # the first one aged out
    assert gate.uploads_in_last_24h(now=t0 + DAY + 3600) == 0


def test_the_cap_reads_the_recorded_uploads(monkeypatch):
    monkeypatch.setenv("UPLOAD_DAILY_CAP", "2")
    gate.record_upload()
    assert gate.should_upload(90)[0] is True
    gate.record_upload()
    assert gate.should_upload(90)[0] is False


def test_old_entries_are_dropped_from_the_file():
    t0 = 1_000_000.0
    gate.record_upload(now=t0)
    gate.record_upload(now=t0 + DAY + 1)
    with open(gate.STATE_PATH) as f:
        assert json.load(f) == [t0 + DAY + 1]   # the file does not grow forever


def test_a_broken_file_counts_as_no_uploads(tmp_path):
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "upload_gate.json").write_text("{not json")
    assert gate.uploads_in_last_24h() == 0
    assert gate.record_upload() == 1


# --- errors ----------------------------------------------------------------
def test_expired_sign_in_reuses_the_reauth_message():
    assert gate.classify_upload_error("invalid_grant") == yu.REAUTH


def test_quota_codes_and_unknown_codes():
    assert gate.classify_upload_error("quotaExceeded") == yu.QUOTA
    assert gate.classify_upload_error("forbidden") == "YouTube upload failed (forbidden)"
    assert gate.classify_upload_error("") == "YouTube upload failed"


# --- upload speed cap (youtube_upload._chunks) -------------------------------
class FakeClock:
    """Stands in for youtube_upload's `time` and `asyncio`: sleeping moves the clock."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def read_all(data, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(yu, "time", clock)
    monkeypatch.setattr(yu, "asyncio", clock)

    async def go():
        return b"".join([c async for c in yu._chunks(io.BytesIO(data), 0)])
    return asyncio.run(go()), clock


def test_speed_cap_holds_the_rate(monkeypatch):
    monkeypatch.setenv("UPLOAD_MAX_MBPS", "8")   # 8 Mbit/s = 1,000,000 bytes/s
    data = bytes(range(256)) * (3 * yu.CHUNK // 256) + b"tail"
    out, clock = read_all(data, monkeypatch)
    assert out == data
    # The last (4-byte) chunk leaves once the 3 MiB before it fit the cap.
    assert clock.now == pytest.approx(3 * yu.CHUNK / 1_000_000)


@pytest.mark.parametrize("value", [None, "", "0", "fast", "-3"])
def test_no_cap_means_no_waiting(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("UPLOAD_MAX_MBPS", value)
    data = bytes(2 * yu.CHUNK + 7)
    out, clock = read_all(data, monkeypatch)
    assert out == data and clock.sleeps == []
