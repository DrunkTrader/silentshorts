"""Give memory back when the server has nothing to do.

Jobs run in their own process, but an edit (the clip editor, Telegram's /cut)
loads the video and AI libraries into this one, and Python never unloads them:
an idle server then holds several times the memory it started with. With
IDLE_RESTART_MB set, a server that has been quiet for IDLE_RESTART_MINUTES (two
hours) and still holds more than that stops itself, and the service manager starts
it again within seconds. It is not a limit: work may use all the memory it needs.
Only for a server something restarts (systemd ``Restart=always``, Docker).
"""
import asyncio
import os
import signal
import time

CHECK_SECONDS = 60
# Asked again and again without anyone using the app: health checks, and the
# running panel of a page left open.
NOT_USE = ("/health", "/api/jobs/active")

_last_use = time.monotonic()


class Activity:
    """ASGI middleware: remembers when a request last started or ended."""

    def __init__(self, app):
        self.app = app
        self.open = 0
        Activity.current = self

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in NOT_USE:
            return await self.app(scope, receive, send)
        global _last_use
        self.open += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.open -= 1
            _last_use = time.monotonic()


Activity.current = None


def _setting(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "")))
    except ValueError:
        return default


def limit_mb() -> int:
    return _setting("IDLE_RESTART_MB", 0)


def quiet_seconds() -> int:
    return 60 * max(1, _setting("IDLE_RESTART_MINUTES", 120))


def memory_mb() -> float:
    """Resident memory of this process (Linux; 0 elsewhere)."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1024 ** 2
    except (OSError, ValueError, AttributeError):
        return 0.0


def should_restart(busy: bool) -> bool:
    limit = limit_mb()
    requests = Activity.current.open if Activity.current else 0
    return bool(limit and not busy and not requests
                and time.monotonic() - _last_use > quiet_seconds() and memory_mb() > limit)


async def watch(is_busy):
    """``is_busy``: whether a job, an upload or an edit is under way."""
    while limit_mb():
        await asyncio.sleep(CHECK_SECONDS)
        if should_restart(is_busy()):
            print(f"💤 Idle with {memory_mb():.0f} MB in use: restarting to free it.")
            os.kill(os.getpid(), signal.SIGTERM)
            return
