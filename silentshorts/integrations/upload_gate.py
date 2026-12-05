"""Which clips may go to YouTube on their own, and when to stop for the day.

Two rules from a stream-clipper guide, on this repo's 0-100 clip score:

* a clip is auto-uploaded only when its score is at least ``UPLOAD_MIN_SCORE``
  (default 60: the guide's "6/10 or better" on a 0-100 scale);
* at most ``UPLOAD_DAILY_CAP`` uploads per rolling 24 h (default 70; YouTube
  allows about 100 a day, so a gap is left for hand uploads).

The upload times live in a small JSON file under ``output/``, written
atomically; no database. Privacy is not decided here.
"""
import json
import os
import threading
import time

from silentshorts.pipeline.jsonfile import write_json_atomic

STATE_PATH = os.path.join("output", "upload_gate.json")
DAY = 24 * 3600
_lock = threading.Lock()


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name) or default)
    except ValueError:
        return default
    return value if value >= 0 else default


def _load() -> list:
    # Fails open: a missing or broken file forgets the count; YouTube's own daily limit still holds.
    try:
        with open(STATE_PATH) as f:
            return [float(t) for t in json.load(f)]
    except (OSError, ValueError, TypeError):
        return []


def uploads_in_last_24h(now=None) -> int:
    now = time.time() if now is None else now
    return sum(1 for t in _load() if t > now - DAY)


def record_upload(now=None) -> int:
    """Note one upload; returns the uploads in the last 24 h, this one included."""
    now = time.time() if now is None else now
    # shortcut: the lock is per process, so two processes uploading at once can lose one entry;
    # add a file lock if uploads ever run outside the API process.
    with _lock:
        recent = [t for t in _load() if t > now - DAY] + [now]
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        write_json_atomic(STATE_PATH, recent)
    return len(recent)


def should_upload(score, *, floor=None, uploaded_today=None) -> tuple:
    """(True, reason) when a clip of this score may be uploaded now, else (False, reason)."""
    floor = _env_number("UPLOAD_MIN_SCORE", 60) if floor is None else floor
    try:
        score = float(score)
    except (TypeError, ValueError):
        return False, "the clip has no score"
    if not score >= floor:   # written this way so NaN is refused too
        return False, f"score {score:g} is below the auto-upload floor {floor:g}"
    cap = _env_number("UPLOAD_DAILY_CAP", 70)
    done = uploads_in_last_24h() if uploaded_today is None else uploaded_today
    if done >= cap:
        return False, f"daily cap reached: {done} uploads in the last 24 h (cap {cap:g})"
    return True, f"score {score:g} >= {floor:g}, {done} of {cap:g} uploads in the last 24 h"


def classify_upload_error(code) -> str:
    """A plain message for Google's short error code (``invalid_grant``, ``quotaExceeded``...)."""
    # Imported here: youtube_upload may import this module to apply the gate.
    from silentshorts.integrations.youtube_upload import _QUOTA_REASONS, QUOTA, REAUTH
    if code == "invalid_grant":
        return REAUTH
    if code in _QUOTA_REASONS:
        return QUOTA
    return f"YouTube upload failed ({code})" if code else "YouTube upload failed"
