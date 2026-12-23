"""The idle restart only fires on a quiet, oversized server that asked for it."""
import asyncio
import signal

import pytest

from silentshorts.api import idle


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setenv("IDLE_RESTART_MB", "400")
    monkeypatch.setattr(idle, "memory_mb", lambda: 900)
    monkeypatch.delenv("IDLE_RESTART_MINUTES", raising=False)
    monkeypatch.setattr(idle.time, "monotonic", lambda: idle._last_use + 120 * 60 + 1)
    monkeypatch.setattr(idle.Activity, "current", None)


def test_restarts_when_idle_and_big(quiet):
    assert idle.should_restart(busy=False)


def test_not_while_busy_or_small_or_off_or_in_use(quiet, monkeypatch):
    assert not idle.should_restart(busy=True)
    monkeypatch.setattr(idle, "memory_mb", lambda: 150)
    assert not idle.should_restart(False)
    monkeypatch.setattr(idle, "memory_mb", lambda: 900)
    monkeypatch.setenv("IDLE_RESTART_MB", "0")
    assert not idle.should_restart(False)


def test_the_quiet_time_is_two_hours_unless_set(quiet, monkeypatch):
    monkeypatch.setattr(idle.time, "monotonic", lambda: idle._last_use + 119 * 60)
    assert not idle.should_restart(False)
    monkeypatch.setenv("IDLE_RESTART_MINUTES", "30")
    assert idle.should_restart(False)


def test_a_request_counts_as_use(quiet, monkeypatch):
    seen = []

    async def app(scope, receive, send):
        seen.append(idle.should_restart(False))

    activity = idle.Activity(app)
    asyncio.run(activity({"type": "http", "path": "/api/x"}, None, None))
    assert seen == [False] and activity.open == 0
    asyncio.run(activity({"type": "http", "path": "/health"}, None, None))
    assert seen == [False, idle.should_restart(False)]   # health checks do not count


def test_an_open_page_that_only_polls_does_not_count(quiet):
    async def app(scope, receive, send):
        return None

    before = idle._last_use
    asyncio.run(idle.Activity(app)({"type": "http", "path": "/api/jobs/active"}, None, None))
    assert idle._last_use == before


def test_watch_stops_the_process_once(quiet, monkeypatch):
    killed = []

    async def nap(_s):
        return None

    monkeypatch.setattr(idle.asyncio, "sleep", nap)
    monkeypatch.setattr(idle.os, "kill", lambda pid, sig: killed.append(sig))
    asyncio.run(idle.watch(lambda: False))
    assert killed == [signal.SIGTERM]
