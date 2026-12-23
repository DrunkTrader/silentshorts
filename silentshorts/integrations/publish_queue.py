"""The shared publish queue: one typed view, one state machine, one set of operations.

The Telegram bot owns the clip store (``bot.data["clips"]``, key
``<job_id>:<clip_index>``) and registers itself here at startup. The API and the
bot both go through this module, so a clip means the same thing in the dashboard
and in Telegram. This module never imports the bot.
"""
from __future__ import annotations

import logging
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Optional

from silentshorts.integrations import google_accounts

log = logging.getLogger(__name__)

PRIVACIES = ("private", "unlisted", "public")
STATES = ("pending", "scheduled", "uploading", "uploaded", "failed", "skipped")
SOURCE_KINDS = ("drive", "telegram", "web")
DRIVE_STATES = ("idle", "processing", "error")
ACTIONS = ("schedule", "skip", "upload_now", "unschedule", "retry")
TITLE_CHARS = 100
DESCRIPTION_CHARS = 5000
TAG_CHARS = 100
MAX_TAGS = 30
DEFAULT_CAP = 6
DEFAULT_SLOTS = (time(9), time(14), time(19))
SLOT_DAYS = 60   # how far ahead a free slot is looked for
MAX_SLOTS = 24
JOB_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,48}$")

# action -> (states it may start from, state it ends in). The only place the
# lifecycle is written down; the first five are operator actions, the rest are
# moves the bot makes itself.
TRANSITIONS: dict = {
    "schedule": (frozenset({"pending", "scheduled"}), "scheduled"),
    "unschedule": (frozenset({"scheduled"}), "pending"),
    "skip": (frozenset({"pending", "scheduled", "failed"}), "skipped"),
    "upload_now": (frozenset({"pending", "scheduled", "failed"}), "uploading"),
    "retry": (frozenset({"failed"}), "pending"),
    "start": (frozenset({"scheduled"}), "uploading"),
    "succeed": (frozenset({"uploading"}), "uploaded"),
    "fail": (frozenset({"uploading"}), "failed"),
    "interrupt": (frozenset({"uploading"}), "failed"),
}


class QueueError(Exception):
    status = 400


class BadValue(QueueError):
    status = 400


class NotFound(QueueError):
    status = 404


class BadTransition(QueueError):
    status = 409


class BotOff(QueueError):
    status = 503


def state_of(rec: dict) -> str:
    """A record's state; the bot's older records use "" for pending."""
    return rec.get("state") or "pending"


def next_state(state: str, action: str) -> str:
    allowed, target = TRANSITIONS[action]
    if state not in allowed:
        raise BadTransition(f"cannot {action.replace('_', ' ')} a clip that is {state}")
    return target


def move(rec: dict, action: str) -> str:
    rec["state"] = target = next_state(state_of(rec), action)
    return target


def walk(state: str, actions) -> str:
    for action in actions:
        state = next_state(state, action)
    return state


@dataclass(frozen=True)
class Source:
    kind: str = "telegram"
    name: str = ""
    drive_file_id: Optional[str] = None
    drive_output_path: Optional[str] = None   # rclone watcher: the clip can be fetched back
    drive_folder_id: Optional[str] = None     # the video's own folder, trashed once published
    drive_account: Optional[str] = None       # the connected account that folder belongs to

    @classmethod
    def parse(cls, raw) -> "Source":
        if not isinstance(raw, dict):
            raise BadValue("source must be an object")
        kind = raw.get("kind")
        if kind not in SOURCE_KINDS:
            raise BadValue(f"source.kind must be one of {', '.join(SOURCE_KINDS)}")
        return cls(kind=kind, name=_text(raw.get("name"), "source.name", 200) or "",
                   drive_file_id=_text(raw.get("drive_file_id"), "source.drive_file_id", 200),
                   drive_output_path=_remote_path(raw.get("drive_output_path")),
                   drive_folder_id=_drive_id(raw.get("drive_folder_id")),
                   drive_account=_drive_id(raw.get("drive_account")))

    @classmethod
    def of(cls, rec: dict) -> "Source":
        raw = rec.get("source")
        return cls(**{k: raw.get(k) for k in cls.__dataclass_fields__}) if isinstance(raw, dict) else cls()

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Item:
    id: str
    job_id: str
    clip_index: int
    title: str
    description: str
    tags: tuple
    category_id: str
    language: Optional[str]
    privacy: Optional[str]
    effective_privacy: str
    publish_at: Optional[str]
    state: str
    youtube_url: Optional[str]
    forced_private: bool
    requested_privacy: Optional[str]
    error: Optional[str]
    attempts: int
    source: Source
    video_url: Optional[str]
    channel: Optional[str] = None         # its own YouTube channel; None follows the default
    channel_title: Optional[str] = None   # the channel it goes to now

    @classmethod
    def of(cls, key: str, rec: dict, queue: dict, job_priv: Optional[str] = None) -> "Item":
        job_id = key.rsplit(":", 1)[0]
        url = str(rec.get("youtube_url") or "").split()
        return cls(
            id=key, job_id=job_id, clip_index=int(rec.get("i", 0)), title=rec.get("title") or "",
            description=rec.get("description") or "", tags=tuple(rec.get("tags") or ()),
            category_id=rec.get("category_id") or default_category(),
            language=rec.get("language") or None, privacy=rec.get("privacy") or None,
            effective_privacy=resolve_privacy(rec, queue, job_priv),
            publish_at=rec.get("at") or None, state=state_of(rec),
            youtube_url=url[0] if url else None,
            forced_private=bool(rec.get("forced_private")),
            requested_privacy=rec.get("requested_privacy"), error=rec.get("error") or None,
            attempts=int(rec.get("attempts") or 0), source=Source.of(rec),
            video_url=rec.get("video_url") or rec.get("link") or None,
            channel=rec.get("channel") or None, channel_title=_channel_title(rec.get("channel")))

    def json(self) -> dict:
        out = asdict(self)
        out["tags"] = list(self.tags)
        return out


# --- settings and the daily cap -------------------------------------------------
def default_category() -> str:
    raw = os.environ.get("YOUTUBE_CATEGORY_ID", "").strip()
    return raw if re.fullmatch(r"\d{1,3}", raw) else "22"


def env_privacy() -> str:
    raw = os.environ.get("YOUTUBE_DEFAULT_PRIVACY", "").strip().lower()
    return raw if raw in PRIVACIES else "private"


def default_privacy(queue: dict) -> str:
    saved = queue.get("default_privacy")
    return saved if saved in PRIVACIES else env_privacy()


def resolve_privacy(rec: dict, queue: dict, job_priv: Optional[str] = None) -> str:
    """The visibility an upload gets now: the clip's own choice, else the saved
    default, else the Telegram panel's per-job setting, else the environment's."""
    own = rec.get("privacy")
    if own in PRIVACIES:
        return own
    saved = queue.get("default_privacy")
    if saved in PRIVACIES:
        return saved
    return job_priv if job_priv in PRIVACIES else env_privacy()


def _channel_title(own: Optional[str]) -> Optional[str]:
    if own:
        return google_accounts.channel_title(own) or "a removed channel"
    return google_accounts.channel_title(google_accounts.default_channel())


def stamp_channel(rec: dict) -> None:
    """Fix the channel of a clip that gets a time or an upload, so a later change
    of the default never sends it to another channel."""
    if not rec.get("channel") and (default := google_accounts.default_channel()):
        rec["channel"] = default


def daily_cap() -> int:
    try:
        return max(1, int(os.environ.get("YOUTUBE_DAILY_CAP", "")))
    except ValueError:
        return DEFAULT_CAP


def utc_day(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%d")


def uploads_today(queue: dict, now: datetime) -> int:
    return int((queue.get("uploads") or {}).get(utc_day(now), 0))


def cap_message(cap: int) -> str:
    return (f"Daily upload limit reached: {cap} per UTC day, because each YouTube upload "
            f"costs 1600 of the 10000 daily API quota units. It resets at 00:00 UTC.")


def reserve_upload(queue: dict, now: datetime) -> Optional[str]:
    """Count one upload against today's cap, or return why it is refused."""
    cap, used = daily_cap(), uploads_today(queue, now)
    if used >= cap:
        return cap_message(cap)
    queue["uploads"] = {utc_day(now): used + 1}
    return None


# --- publish slots --------------------------------------------------------------
def parse_slots(raw) -> list:
    """The publish times an operator typed ("9:00, 18:30") as sorted HH:MM texts."""
    words = re.split(r"[\s,]+", raw.strip()) if isinstance(raw, str) else raw
    if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
        raise BadValue("slots must be times like 09:00,14:00,19:00")
    times = set()
    for word in filter(None, words):
        try:
            times.add(datetime.strptime(word, "%H:%M").strftime("%H:%M"))
        except ValueError:
            raise BadValue(f"{word[:20]} is not a time like 09:00") from None
    if not 1 <= len(times) <= MAX_SLOTS:
        raise BadValue(f"send 1 to {MAX_SLOTS} times, like 09:00,14:00,19:00")
    return sorted(times)


def slot_times(queue: Optional[dict] = None) -> tuple:
    """The publish times of day, in order: the saved ones, else PUBLISH_SLOTS
    ("09:00,14:00,19:00"), else the default."""
    saved = (queue or {}).get("slots")
    if saved:
        return tuple(datetime.strptime(t, "%H:%M").time() for t in saved)
    times = set()
    for raw in filter(None, (p.strip() for p in os.environ.get("PUBLISH_SLOTS", "").split(","))):
        try:
            times.add(datetime.strptime(raw, "%H:%M").time())
        except ValueError:
            log.warning("PUBLISH_SLOTS: %r is not a HH:MM time, ignored", raw)
    return tuple(sorted(times)) or DEFAULT_SLOTS


def next_slot(now: datetime, taken, times, zone, cap: int, used_today: int = 0) -> Optional[datetime]:
    """The first free slot after ``now`` (UTC), or None within SLOT_DAYS.

    ``times`` are times of day in ``zone``; ``taken`` are the times of the clips
    already scheduled. The cap counts per UTC day, like reserve_upload, so a
    day's room is ``cap`` minus the uploads started and the clips scheduled in
    it. An overdue clip has yet to upload, so it takes room today."""
    taken = [max(t, now) for t in taken]
    load = Counter(map(utc_day, taken))
    load[utc_day(now)] += used_today
    today = now.astimezone(zone).date()
    for days in range(SLOT_DAYS + 1):
        for at in times:
            slot = datetime.combine(today + timedelta(days=days), at, zone).astimezone(timezone.utc)
            if slot > now and slot not in taken and load[utc_day(slot)] < cap:
                return slot
    return None


# --- validation -----------------------------------------------------------------
def _text(raw, name: str, limit: int) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BadValue(f"{name} must be text")
    return raw.strip()[:limit] or None


def _remote_path(raw) -> Optional[str]:
    path = _text(raw, "source.drive_output_path", 500)
    if path is None:
        return None
    parts = path.replace("\\", "/").split("/")
    if path.startswith("/") or ".." in parts or "\0" in path:
        raise BadValue("source.drive_output_path must be a relative path")
    return path


def _drive_id(raw) -> Optional[str]:
    value = _text(raw, "drive_folder_id", 200)
    if value is not None and not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise BadValue("the Google Drive id is not valid")
    return value


def parse_when(raw) -> datetime:
    if not isinstance(raw, str):
        raise BadValue("publish_at must be an ISO-8601 time")
    try:
        when = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise BadValue("publish_at must be an ISO-8601 time") from None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def parse_tags(raw) -> list:
    if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
        raise BadValue("tags must be a list of text")
    tags = list(dict.fromkeys(t.strip().lstrip("#").strip()[:TAG_CHARS] for t in raw))
    tags = [t for t in tags if t]
    if len(tags) > MAX_TAGS:
        raise BadValue(f"at most {MAX_TAGS} tags")
    return tags


def parse_privacy(raw) -> Optional[str]:
    if raw is not None and raw not in PRIVACIES:
        raise BadValue("privacy must be private, unlisted, public or null")
    return raw


def parse_default_privacy(raw) -> str:
    if raw not in PRIVACIES:
        raise BadValue("default_privacy must be private, unlisted or public")
    return raw


def clean_title(raw) -> str:
    title = " ".join(str(raw).replace("<", "").replace(">", "").split()) if isinstance(raw, str) else ""
    if not title or len(title) > TITLE_CHARS:
        raise BadValue(f"title must be 1 to {TITLE_CHARS} characters")
    return title


def clean_description(raw) -> str:
    if not isinstance(raw, str):
        raise BadValue("description must be text")
    return raw.replace("<", "").replace(">", "")[:DESCRIPTION_CHARS]


# --- the bot, registered at startup ---------------------------------------------
_bot = None
_drive: dict = {}


def register(bot) -> None:
    global _bot
    _bot = bot
    _drive.clear()


def unregister(bot) -> None:
    global _bot
    if _bot is bot:
        _bot = None
        _drive.clear()


def running() -> bool:
    return _bot is not None


def working() -> bool:
    """An upload or a Drive video is under way."""
    return running() and (bool(_bot.data["queue"].get("drive_run"))
                          or any(state_of(r) == "uploading" for r in _bot.data["clips"].values()))


def job_origin(job_id: str) -> str:
    """Where a job was started: "drive", "telegram" or "web"."""
    if running():
        if (_bot.data["queue"].get("drive_run") or {}).get("job_id") == job_id:
            return "drive"
        if any(job_id in ids for ids in _bot.jobs.values()):
            return "telegram"
    return "web"


def background(active: set) -> dict:
    """The bot's work that is not one of the ``active`` jobs: the Drive video being
    copied, the ones that wait, and the uploads to YouTube."""
    out = {"drive": None, "waiting": [], "uploads": []}
    if not running():
        return out
    run = _bot.data["queue"].get("drive_run") or {}
    if run and run.get("job_id") not in active:
        out["drive"] = {"name": run["name"], "step": "saving" if run.get("job_id") else "fetching",
                        "error": _drive.get("error")}
    asked = _bot.data["queue"].get("drive_asked") or []
    known = {a["file_id"] for a in asked} | {run.get("file_id")}
    # In automatic mode every video in the folder gets its turn, asked for or not:
    # only moving it out of the folder takes it out of the line.
    automatic = {f["file_id"] for f in _bot.drive_waiting}
    out["waiting"] = [{"file_id": a["file_id"], "name": a["name"], "can_cancel": a["file_id"] not in automatic}
                      for a in asked] + [
        {**f, "can_cancel": False} for f in _bot.drive_waiting if f["file_id"] not in known]
    out["uploads"] = [r.get("title") for r in _bot.data["clips"].values() if state_of(r) == "uploading"]
    return out


def forget_asked(file_id: str) -> bool:
    """Drop a Drive video someone asked for; False when it is not waiting."""
    asked = _bot.data["queue"].get("drive_asked") or [] if running() else []
    left = [a for a in asked if a["file_id"] != file_id]
    if len(left) == len(asked):
        return False
    _bot.data["queue"]["drive_asked"] = left
    _bot._save()
    return True


def _need_bot(bot=None):
    """``bot`` when the caller is the bot itself, else the registered one."""
    bot = bot or _bot
    if bot is None:
        raise BotOff("bot not running")
    return bot


def settings(bot=None) -> dict:
    bot = _need_bot(bot)
    queue = bot.data["queue"]
    return {"default_privacy": default_privacy(queue), "daily_cap": daily_cap(),
            "uploads_today": uploads_today(queue, bot.now()),
            "slots": [t.strftime("%H:%M") for t in slot_times(queue)],
            "channels": google_accounts.channels(),
            "default_channel": google_accounts.default_channel(),
            "forced_private_seen": bool(queue.get("forced_private_seen"))}


def view(bot=None) -> dict:
    bot = _need_bot(bot)
    queue = bot.data["queue"]
    items = [Item.of(k, r, queue, bot.job_priv(k)).json() for k, r in bot.data["clips"].items()]
    drive = {"enabled": bool(_drive) or os.environ.get("DRIVE_ENABLED", "").lower() in ("1", "true", "yes"),
             "state": _drive.get("state", "idle"), "current": _drive.get("current"),
             "last_sync": _drive.get("last_sync"), "error": _drive.get("error")}
    return {"items": items, "settings": settings(bot), "drive": drive}


def get_item(key: str, bot=None) -> dict:
    bot = _need_bot(bot)
    rec = bot.data["clips"].get(key)
    if rec is None:
        raise NotFound("unknown queue item")
    return Item.of(key, rec, bot.data["queue"], bot.job_priv(key)).json()


def set_settings(body, bot=None) -> dict:
    bot = _need_bot(bot)
    if not isinstance(body, dict) or not {"default_privacy", "slots", "default_channel"} & set(body):
        raise BadValue("default_privacy, slots or default_channel is required")
    new = {}
    if "default_privacy" in body:
        new["default_privacy"] = parse_default_privacy(body["default_privacy"])
    if "slots" in body:   # null goes back to PUBLISH_SLOTS
        new["slots"] = None if body["slots"] is None else parse_slots(body["slots"])
    if "default_channel" in body:
        try:
            google_accounts.set_default_channel(str(body["default_channel"]))
        except google_accounts.GoogleError as e:
            raise BadValue(str(e)) from None
    bot.data["queue"].update(new)
    bot._save()
    return settings(bot)


def drive_status(body) -> dict:
    _need_bot()
    if not isinstance(body, dict) or body.get("state") not in DRIVE_STATES:
        raise BadValue(f"state must be one of {', '.join(DRIVE_STATES)}")
    _drive.update(state=body["state"], current=_text(body.get("current"), "current", 300),
                  error=_text(body.get("error"), "error", 300))
    if body["state"] == "idle":
        _drive["last_sync"] = _bot.now().astimezone(timezone.utc).isoformat()
    return {"ok": True}


def set_drive_state(state: Optional[str], current: Optional[str] = None, error: Optional[str] = None) -> None:
    """What the built-in Drive watcher is doing, for the dashboard; None = off."""
    if state is None:
        _drive.clear()
    elif running():
        drive_status({"state": state, "current": current, "error": error})


# --- Drive folders of published videos --------------------------------------------
def drive_cleanup() -> list:
    """The Drive folders whose video is finished: every clip uploaded or skipped,
    and at least one uploaded. ``[{"folder_id", "name", "account"}]``."""
    folders: dict = {}
    for rec in _need_bot().data["clips"].values():
        src = Source.of(rec)
        if src.drive_folder_id and src.drive_account and not rec.get("drive_cleaned"):
            folders.setdefault(src.drive_folder_id, (src, []))[1].append(state_of(rec))
    return [{"folder_id": folder, "name": src.name, "account": src.drive_account}
            for folder, (src, states) in folders.items()
            if set(states) <= {"uploaded", "skipped"} and "uploaded" in states]


async def drive_cleaned(folder: str) -> None:
    """A folder from ``drive_cleanup`` is in the trash."""
    bot = _need_bot()
    recs = [r for r in bot.data["clips"].values() if Source.of(r).drive_folder_id == folder]
    for rec in recs:
        rec["drive_cleaned"] = True
    bot._save()
    await bot.notify(f"🧹 {Source.of(recs[0]).name or 'The video'} is published. Its Google Drive folder is in "
                     "the trash, where Google keeps it for 30 days.")


async def enqueue(job_id: str, source_raw, clips, auto_schedule: bool = False,
                  drive_copies: Optional[int] = None) -> dict:
    """Add a finished job's clips as pending items. A repeat adds nothing.
    ``auto_schedule`` also gives each waiting clip of the job the next free slot.
    ``drive_copies``: how many clips were saved in the video's Drive folder."""
    bot = _need_bot()
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise BadValue("job_id is not valid")
    source = Source.parse(source_raw)
    added = sum(1 for i, clip in enumerate(clips)
                if isinstance(clip, dict) and bot.enqueue_clip(job_id, i, clip, source))
    if added:
        bot._save()
    out, news = {"added": added}, "waiting in the publish queue. Schedule them here or in the dashboard."
    if auto_schedule:
        scheduled, why = await _fill_slots(bot, job_id)
        out.update(scheduled=scheduled, not_scheduled=why)
        if scheduled:
            news = f"scheduled, the first for {bot._local(scheduled[0]['publish_at'])}."
        news += f" Not scheduled: {why}." if why else ""
    if added:
        await bot.hold_waiting(job_id)
        if drive_copies is not None and drive_copies < len(clips):
            news += f"\n⚠️ Only {drive_copies} of {len(clips)} could be saved to Google Drive."
        if source.drive_folder_id and drive_copies:
            news += f"\nWatch them: https://drive.google.com/drive/folders/{source.drive_folder_id}"
        label = " ".join((source.name or source.kind).split())[:80]
        await bot.notify(f"{added} new clip{'s' if added != 1 else ''} from {label} {news}", queue_button=True)
    return out


async def _fill_slots(bot, job_id: str) -> tuple:
    """([{id, publish_at}], why it stopped or None). Clips it could not place
    stay pending, so nothing is lost and a repeat picks them up."""
    done = []
    waiting = [k for k, r in bot.data["clips"].items()
               if k.rsplit(":", 1)[0] == job_id and state_of(r) == "pending"]
    for key in waiting:
        when = bot.next_slot()
        if when is None:
            return done, f"no free publish slot in the next {SLOT_DAYS} days"
        try:
            await patch(key, {"publish_at": when.isoformat()}, bot)
        except QueueError as e:
            return done, str(e).rstrip(".")
        done.append({"id": key, "publish_at": when.isoformat()})
    return done, None


def _plan(rec: dict, body: dict):
    """(actions, edits, when) for a PATCH body, validated against the current state."""
    unknown = set(body) - {"publish_at", "privacy", "title", "description", "tags", "action", "channel"}
    if unknown:
        raise BadValue(f"unknown field: {sorted(unknown)[0]}")
    action = body.get("action")
    if action is not None and action not in ACTIONS:
        raise BadValue(f"action must be one of {', '.join(ACTIONS)}")
    state = state_of(rec)
    edits = {}
    if "title" in body:
        edits["title"] = clean_title(body["title"])
    if "description" in body:
        edits["description"] = clean_description(body["description"])
    if "tags" in body:
        edits["tags"] = parse_tags(body["tags"])
    if "privacy" in body:
        edits["privacy"] = parse_privacy(body["privacy"])
    if "channel" in body:
        if body["channel"] is not None and google_accounts.channel_title(str(body["channel"])) is None:
            raise BadValue("that YouTube channel is not connected")
        edits["channel"] = body["channel"]
    when = parse_when(body["publish_at"]) if body.get("publish_at") is not None else None
    if edits and state in ("uploading", "uploaded"):
        raise BadTransition(f"a clip that is {state} cannot be edited")
    if action is None and "publish_at" in body:
        action = "schedule" if when else ("unschedule" if state == "scheduled" else None)
    actions = [action] if action else []
    if action == "retry" and when:
        actions.append("schedule")
    if "schedule" in actions:
        when = when or existing_time(rec)
        if when is None:
            raise BadValue("publish_at is required to schedule")
    elif when is not None and action not in (None, "retry"):
        raise BadValue(f"publish_at does not go with {action}")
    walk(state, actions)
    return actions, edits, when


def existing_time(rec: dict) -> Optional[datetime]:
    try:
        return parse_when(rec.get("at"))
    except BadValue:
        return None


async def patch(key: str, body, bot=None) -> dict:
    bot = _need_bot(bot)
    rec = bot.data["clips"].get(key)
    if rec is None:
        raise NotFound("unknown queue item")
    if not isinstance(body, dict):
        raise BadValue("body must be an object")
    actions, edits, when = _plan(rec, body)
    if {"schedule", "upload_now"} & set(actions) and not bot.uploads_enabled:
        raise BadTransition("uploads are off on this server")
    if "schedule" in actions:
        why = bot.when_error(when)
        if why:
            raise BadValue(why)
    if "channel" in edits:   # before an upload_now below reads it
        rec["channel"] = edits["channel"]
    protect = release = False
    for action in actions:
        if action == "upload_now":
            why = bot.begin_upload(key)
            if why:
                raise BadTransition(why)
            protect = False
            continue
        move(rec, action)
        if action == "schedule":
            rec["at"] = when.isoformat()
            rec.pop("late", None)
            stamp_channel(rec)
            protect, release = True, False
        elif action in ("skip", "unschedule"):
            rec.pop("at", None)
            rec.pop("channel", None)
            rec.pop("late", None)
            protect, release = False, True
        elif action == "retry":
            rec.pop("error", None)
    rec.update(edits)
    bot._save()
    await bot.after_change(key, protect_until=when if protect else None, release=release)
    return get_item(key, bot)
