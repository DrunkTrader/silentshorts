"""Telegram intake bot: send a link or a video, get clips back.

Long polling over httpx, no bot framework. It talks to SilentShorts only through
the loopback HTTP API, so every API guard (SSRF check, acknowledgement, rate
limits) stays in force.
See docs/telegram-bot.md.
"""
import asyncio
import copy
import json
import logging
import os
import importlib
import random
import re
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from urllib.parse import urlsplit

import httpx

from silentshorts import features
from silentshorts.integrations import google_accounts, youtube_upload
from silentshorts.integrations import publish_queue as pq
from silentshorts.integrations import queue_panel as qp
from silentshorts.integrations.drive_watch import DriveWatch
from silentshorts.layouts import tweet_card_config as card_cfg
from silentshorts.layouts import tweet_card_fonts as card_fonts
from silentshorts.pipeline import jsonfile
from silentshorts.pipeline.transcribe_backends import normalize_backend
from silentshorts.render import music as bg_music
from silentshorts.render.hooks import HOOK_STYLES
from silentshorts.render.subtitles import CAPTION_PRESETS
from silentshorts.selection.clip_selection import CLIP_MAX_CEILING, CLIP_MIN_FLOOR, clip_rank
from silentshorts.selection.manual_cut import MAX_SECONDS as CUT_MAX, MIN_SECONDS as CUT_MIN

log = logging.getLogger("telegram_bot")

TG = "https://api.telegram.org"
FILE_LIMIT = 20 * 1024 * 1024    # Bot API: getFile downloads
SEND_LIMIT = 50 * 1024 * 1024    # Bot API: uploads
UPLOAD_LIMIT = 100 * 1024 * 1024  # the YouTube receiver refuses more
# State file sections besides offset/jobs (docs/telegram-bot.md has the shape).
STATE_KEYS = ("panels", "presets", "default_preset", "awaiting", "job_settings", "clips", "queue")
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)

HELP = (
    "Send a YouTube (or other video) link and I will show a settings panel; press Start "
    "to queue it, and I send the clips back here.\n"
    "You can also send a video file up to 20 MB; for bigger videos send a link.\n\n"
    "Tweet Card layout: the panel gets a Tweet card details button (headline, footer, date, stats, "
    "name, handle, badge, avatar) with Style (highlight mode and colour, stats row, badge colour, menu "
    "dots) and Fonts (one per part) sub-menus, the same fields as the dashboard. All of it is optional; "
    "Start or Skip uses your saved card and random stats.\n\n"
    "Timestamps (panel button): Part of video, where the AI picks clips only inside start-end, or "
    "Exact clips, one clip per range and no AI picking. Write 1:05-1:40, 65-100, 1m5s-1m40s, "
    "from 2:10 or to 7:40; several ranges with commas or new lines. Put them after the link to "
    "fill the panel: link 1:05-1:40, 3:12-3:50 (exact) or link from 2:10 to 7:40 (part). "
    "Not saved in presets.\n\n"
    "/library - the split-screen videos, with delete buttons (imports the server folder first)\n"
    "Send a video with the caption /save <name> to add it to the library.\n"
    "/music - background music tracks: add one by link or file, or delete one. Pick a track in a panel's "
    "Music row or with 🎵 Music under a clip. Songs you do not own can get a copyright claim on YouTube.\n"
    "/music <job> <percent|off> - change or remove the music of a finished job; put a clip number before "
    "the percent for one clip\n"
    "/presets - list saved presets\n"
    "/preset_delete <name> - delete a preset\n"
    "/preset_default <name> - the preset new panels start from\n"
    "/jobs - queued and running jobs, each with a 🛑 cancel button\n"
    "/clips [job] - resend all of a finished job's clips with their buttons (latest job if omitted); "
    "a finished job sends its best clips first, the rest behind ⏬ Show more\n"
    "/cut [job] <start>-<end> - cut exactly that range (mm:ss or seconds) as a new clip; "
    "/cut [job] \"from words\" .. \"to words\" finds the words in the transcript. Or reply to "
    "a job or clip message with the range or the quotes. 5 s to 3 min, free\n"
    "🗓 Schedule upload (under each clip) - send it to YouTube later; times are in "
    "TELEGRAM_TIMEZONE\n"
    "/scheduled - list scheduled YouTube uploads (each with ❌ cancel)\n"
    "/queue - the publish queue shared with the dashboard (Drive and Telegram clips): set a time, "
    "visibility, approve, skip, upload now, retry, and Schedule all pending\n"
    "/visibility [private|unlisted|public] - show or set the default visibility of queued videos\n"
    "/slots [09:00 14:00 19:00] - the times of day queued clips go to YouTube, one clip each\n"
    "/channel - the YouTube channel new uploads go to, when more than one is connected\n"
    "/input - the videos waiting in the Google Drive input folder: tap one to make clips from it now, "
    "with its own settings; also turns automatic mode on or off\n"
    "/drive - the settings for videos you put in the Google Drive input folder (layout with Tweet "
    "Card, captions, number of clips...)\n"
    "/help - this text"
)
# The menu Telegram shows when "/" is typed.
MENU = (("input", "Videos in the Google Drive input folder"), ("queue", "Publish queue: times, visibility, upload now"),
        ("jobs", "Running jobs, with cancel"), ("drive", "How Google Drive videos are made"),
        ("slots", "Publish times"), ("visibility", "Default visibility"), ("channel", "YouTube channel"),
        ("clips", "Resend the clips of a job"), ("cut", "Cut an exact part as a clip"),
        ("scheduled", "Scheduled uploads"), ("presets", "Saved settings"), ("library", "Split-screen videos"),
        ("music", "Background music"),
        ("help", "What I can do"))
NO_UPLOAD = ("\n\nUpload to YouTube is off: connect a channel in the dashboard's Settings. "
             "Until then clips come without approval buttons.")

# Panel settings: short key -> (label, choices). Values go to /api/process as-is
# (see form_fields); privacy only travels to the n8n upload.
OPTIONS = {
    "cap": ("Captions", ("off", *CAPTION_PRESETS)),
    "lay": ("Layout", ("auto", "none", "split", "screencast", "speaker_cut", "tweet_card")),  # app.layout_env
    "fmt": ("Format", ("vertical", "square", "horizontal")),
    "hook": ("Hook", ("off", *HOOK_STYLES)),
    "n": ("Clips", ("auto", "3", "5", "8", "10")),
    "len": ("Length", ("30-60", "15-30", "30-90", "60-90")),
    "lng": ("Language", ("auto", "en", "hi", "ja")),                  # /api/process language
    "hs": ("Hindi text", ("hinglish", "devanagari")),              # /api/process hindi_script
    "asr": ("Speech to text", tuple(dict.fromkeys((normalize_backend(), "tinyasr", "whisper")))),  # transcriber
    "priv": ("YouTube privacy", ("private", "unlisted", "public")),
}
# Split screen (spl): the clip and an extra video from the library, stacked by
# /api/clip/split once the job is done. "src" is {"id", "name"} of a library item.
SPLIT_OPTIONS = {
    "pos": ("Extra video at", ("bottom", "top")),
    "rat": ("Ratio", ("50/50", "60/40")),        # 60 is always the main clip
    "aud": ("Audio", ("source", "extra", "mix")),
    "off": ("Start offset", ("0", "10", "30", "60")),  # or typed seconds
}
DEFAULTS = {"cap": "default", "lay": "auto", "fmt": "vertical", "hook": "pill",
            "n": "auto", "len": "30-60", "lng": "auto", "hs": "hinglish",
            "asr": OPTIONS["asr"][1][0], "priv": "private",
            "spl": "off", "pos": "bottom", "rat": "50/50", "aud": "source", "off": "0", "src": None, "tc": {},
            "ts": None, "music": None, "mvol": bg_music.DEFAULT_VOLUME}
# Background music: "music" is {"id", "name"} of a track, "mvol" its percentage of the clip's loudness.
VOLUMES = (5, 10, 15, 20, 30, 50)
MUSIC_WAITS = ("mu_link", "mu_file")
# clip_music.EXTENSIONS, without importing the API into the bot (a test keeps them equal).
MUSIC_EXT = (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac", ".mp4", ".mov", ".webm", ".mkv")
MUSIC_PROMPTS = {
    "ml": ("mu_link", "Send the link of the music. The server downloads its sound, which can take a minute."),
    "mf": ("mu_file", "Send the music: an audio file, a voice message or a video (its sound is used). A bot "
                      "can download at most 20 MB; for a bigger one use Send a link or add it in the web app."),
    "mv": ("mu_vol", f"Send the music volume as a percentage from 1 to {bg_music.MAX_VOLUME} of the clip's "
                     "loudness, like 12."),
}
MUSIC_USAGE = ("Usage: /music <job> <percent> or /music <job> off. For one clip: "
               "/music <job> <clip number> <percent|off>.")
COPYRIGHT = "Songs you do not own can get a copyright claim on YouTube."
NAME_BYTES = 32   # preset names ride in callback_data ("l:<name>", 64-byte cap)
TITLE_CHARS = 100
WHY_CHARS = 200
CAPTION_CHARS = 1000   # Bot API caption limit is 1024
MAX_OFFSET = 36000   # slot_split.MAX_OFFSET_SECONDS
PART_MIN = 60        # app.MIN_RANGE_SECONDS
MAX_RANGES = 10      # app.CLIP_RANGES_MAX
MAX_TIME = 172800
_ID_RE = re.compile(r"^[0-9a-f]{32}$")   # a library item id
_JOB_RE = re.compile(r"^[A-Za-z0-9-]{1,48}$")
QUEUE_ACTIONS = {"qk": "skip", "qu": "upload_now", "qr": "retry", "qe": "unschedule"}
QUEUE_HEADS = frozenset({"ch", "qz", "ql", "qd", "qv", "qw", "qm", "qs", "qi", "qo", "vd", *QUEUE_ACTIONS})
MAX_AHEAD = timedelta(days=60)      # scheduled uploads: furthest ahead
DRIVE_HIDDEN = ("priv",)            # panel rows that mean nothing for Drive videos: /visibility sets it


def drive_kind(src) -> Optional[str]:
    """"all": the panel holds the settings of every Drive video; "one": of one video."""
    return "all" if src.get("drive") else "one" if src.get("drive_file") else None


LATE_AFTER = timedelta(minutes=2)   # a due upload started later than this says it ran late
TICK_SECONDS = 30                   # scheduler check interval
# Quick choices of the schedule menu: code -> (label, days from today, hour); "h" is now + 1 h.
QUICK = {"h": ("in 1 hour", None, None), "e": ("today 20:00", 0, 20),
         "m": ("tomorrow 09:00", 1, 9), "a": ("tomorrow 18:00", 1, 18)}


# --- job stages -------------------------------------------------------------
# Port of dashboard/src/lib/jobStage.js (STAGES, MARKERS); a test keeps the
# patterns equal. Highest matching rule wins, so out-of-order lines (transcription
# runs while the video still downloads) never move the stage backwards.
STAGES = ("queued", "transcribing", "scoring", "rendering", "done")
STAGE_LABELS = ("Queued", "Transcribing", "Picking moments", "Rendering", "Done")
MARKERS = (
    ("rendering", re.compile(
        r"Found \d+ (?:viral )?clips|Processing Clip \d+|Clip \d+ (?:framed|ready)|Choosing (?:a|the) "
        r"layout|CLIP_READY|ranges: \d+ pieces?|\d+/\d+ pieces downloaded|piece\(s\) missing|Using "
        r"the clips Gemini picked")),
    ("scoring", re.compile(
        r"Analyzing with (?:Gemini|local LLM)|Finding the best moments|Built \d+ scoring "
        r"window|Silent video|finding moments in the picture")),
    ("transcribing", re.compile(
        r"Download attempt|\[download\]|Downloading video|Video downloaded|Audio ready|Transcrib|"
        r"Detected language|Reusing precomputed transcript|Job started")),
)
_QUEUED_LINE = re.compile(r"^Job \S+ queued\.$")   # app.py's first line of a new job


def stage_starts(status, logs, times=None):
    """(stage index, {stage index: start}) of a job. A stage starts at the server
    time of the first line that moves the job into it; None without ``times``."""
    times = times if isinstance(times, list) and len(times) == len(logs) else None
    cur, starts = 0, {0: None}
    if status != "queued":
        for i, line in enumerate(logs):
            for name, rx in MARKERS:
                rank = STAGES.index(name)
                if rank > cur and rx.search(str(line)):
                    cur, starts[rank] = rank, times[i] if times else None
                    break
    return (4 if status == "completed" else cur), starts


def fmt_duration(seconds) -> str:
    s = max(0, int(seconds))
    h, m = divmod(s // 60, 60)
    return f"{h}:{m:02d}:{s % 60:02d}" if h else f"{m}:{s % 60:02d}"


def stage_text(head, status, logs, times, now, queued_at=None, seen=None, download=None) -> str:
    """``head``, then one line per stage with how long it took, then the total.

    ``now`` is epoch seconds. Queued starts at the server's "Job … queued." line,
    else at ``queued_at`` (the bot's submit time). Without ``log_times`` (older
    servers) ``seen`` ({stage index: poll time}) stands in, marked "~".

    ``download`` (/api/status) gets a line of its own where it happens: before the
    transcription, or before the rendering for the video parts of the picks."""
    seen = seen or {}
    exact = isinstance(times, list) and len(times) == len(logs) > 0
    cur, starts = stage_starts(status, logs, times if exact else None)
    if not exact:
        starts = {k: seen.get(k) for k in starts}
    if exact and _QUEUED_LINE.match(str(logs[0])):
        starts[0] = times[0]
    else:
        starts[0] = queued_at if queued_at is not None else seen.get(0)
    end = times[-1] if exact and status in ("completed", "failed", "cancelled") else now
    tilde = "" if exact else "~"
    lines = [head]
    loads = {3 if d["what"] == "parts" else 1: d for d in downloads(download)}
    begun = dict(starts)
    if 1 in loads and exact and starts.get(1) is not None:   # the download opens the stage: the speech is later
        begun[1] = next((times[i] for i, line in enumerate(logs) if _SPEECH_LINE.search(str(line))), starts[1])
    waiting = downloading(download, logs)
    for k, label in enumerate(STAGE_LABELS[:4]):
        if k in loads:
            lines.append(download_line(loads[k], now, status))
        if k > cur or (k == 1 and waiting):
            lines.append(f"· {label}")
            continue
        later = [r for r in sorted(starts) if r > k]
        stop = starts[later[0]] if later else end
        took = (f"{tilde}{fmt_duration(stop - begun[k])}"
                if begun.get(k) is not None and stop is not None else "")
        if k < cur:   # passed (a stage the logs never show has no duration)
            lines.append(f"✅ {label} {took}".rstrip())
        else:
            mark = {"failed": "❌", "cancelled": "🛑"}.get(status)
            lines.append(f"{mark} {label} {took}".rstrip() if mark
                         else f"⏳ {label} ({took} so far)" if took else f"⏳ {label}")
    if starts[0] is not None:
        lines.append(f"Total {tilde}{fmt_duration(end - starts[0])}")
    return "\n".join(lines)


_SPEECH_LINE = re.compile(r"Transcrib|Detected language|Reusing precomputed")


def downloads(d) -> list:
    """/api/status ``download`` as a list, oldest first."""
    if not isinstance(d, dict) or not d.get("what"):
        return []
    return downloads(d.get("before")) + [d]


def downloading(d, logs) -> bool:
    """Whether a job still waits for its video: nothing to transcribe yet."""
    return bool(downloads(d)) and not d.get("done") and d["what"] != "parts" and not any(
        _SPEECH_LINE.search(str(line)) for line in logs)


STALLED_SECONDS = {"parts": 300}   # a video part arrives whole, after minutes on a slow line


def download_line(d, now, status="processing") -> str:
    """The step of ``stage_text`` that says how the download of a link is going."""
    what, parts = d["what"], f"{d.get('have', 0)} of {d.get('of', 0)} video parts"
    label = f"Downloading {parts if what == 'parts' else what}"
    if d.get("done"):
        return f"✅ {label} {fmt_duration(d.get('secs') or 0)}"
    if mark := {"failed": "❌", "cancelled": "🛑"}.get(status):
        return f"{mark} {label}"
    out = f"⏳ {label}"
    if d.get("asking"):
        out += ": asking the site for it"
    elif what != "parts":
        have, total = d.get("bytes") or 0, d.get("total")
        out += f": {have * 100 // total}% of {total / 1e6:.0f} MB" if total else f": {have / 1e6:.0f} MB"
        if d.get("speed"):
            out += f", {d['speed'] / 1e6:.1f} MB/s"
        if d.get("eta") is not None:
            out += f", {fmt_duration(d['eta'])} left"
    quiet = now - (d.get("at") or now)
    if quiet > STALLED_SECONDS.get(what, 90):
        out += f"\n⚠️ Nothing new for {fmt_duration(quiet)}: the site may be slow or blocking this server"
    return out


def parse_offset(text) -> Optional[str]:
    """Seconds as a short string (0 <= s <= MAX_OFFSET), else None."""
    try:
        v = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return f"{v:g}" if 0 <= v <= MAX_OFFSET else None   # also rejects NaN


_CLOCK_RE = re.compile(r"\d+(?::\d+){1,2}(?:\.\d+)?|\d+(?:\.\d+)?")
_UNITS_RE = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s?)?")
_RANGE_SEP = re.compile(r"\s*(?:[-–—]|\bto\b)\s*", re.I)
_RANGE_LIST = re.compile(r"[,;\n]+")
def parse_time(text) -> Optional[float]:
    """Seconds from "1:05", "1:02:03", "65", "65.5", "1m5s" or "1h2m3s", else None."""
    tok = str(text or "").strip().lower()
    if _CLOCK_RE.fullmatch(tok):
        secs = parse_clock(tok)
    else:
        m = _UNITS_RE.fullmatch(tok)
        if not m or not any(m.groups()):
            return None
        h, mi, se = (float(g) if g else 0.0 for g in m.groups())
        secs = h * 3600 + mi * 60 + se
    return secs if secs is not None and secs <= MAX_TIME else None
def _span(piece, open_ok):
    """``(start, end)`` of one range; a missing side is None (only when ``open_ok``)."""
    shown = piece.strip()
    had_from = bool(re.match(r"from\b", shown, re.I))
    bits = _RANGE_SEP.split(re.sub(r"^from\b", "", shown, flags=re.I).strip())
    if len(bits) > 2:
        raise ValueError(f"\"{shown}\" has more than one start and end. Separate ranges with commas.")
    if len(bits) == 1:
        if not (had_from and open_ok):
            raise ValueError(f"\"{shown}\" is not a range. Write it as start-end, like 1:05-1:40.")
        bits.append("")
    vals = []
    for bit in bits:
        bit = bit.strip()
        v = parse_time(bit) if bit else None
        if bit and v is None:
            raise ValueError(f"I could not read \"{bit}\" as a time. Use 1:05, 1:02:03, 65 or 1m5s.")
        vals.append(v)
    start, end = vals
    if start is None and end is None:
        raise ValueError("Send a start, an end, or both.")
    if (start is None or end is None) and not open_ok:
        raise ValueError(f"\"{shown}\" needs both a start and an end.")
    if start is not None and end is not None and end <= start:
        raise ValueError(f"The end must come after the start ({fmt_duration(start)} to {fmt_duration(end)}).")
    return start, end
def parse_timestamps(text, mode) -> dict:
    """``{"mode": "part", "start", "end"}`` (a missing side is None) or
    ``{"mode": "exact", "ranges": [[start, end], ...]}`` sorted, from typed ranges.
    Raises ValueError with a message that is safe to show."""
    pieces = [p for p in _RANGE_LIST.split(str(text or "")) if p.strip()]
    if not pieces:
        raise ValueError("Send at least one range, like 1:05-1:40.")
    if mode == "part":
        if len(pieces) > 1:
            raise ValueError("Part of video takes one range. For several clips use Exact clips.")
        start, end = _span(pieces[0], True)
        if start is not None and end is not None and end - start < PART_MIN:
            raise ValueError(f"A part of the video must be at least {PART_MIN} seconds. For shorter "
                             "clips use Exact clips.")
        return {"mode": "part", "start": start, "end": end}
    if len(pieces) > MAX_RANGES:
        raise ValueError(f"At most {MAX_RANGES} clips at a time; you sent {len(pieces)}.")
    ranges = sorted(list(_span(p, False)) for p in pieces)
    for a, b in ranges:
        if not CLIP_MIN_FLOOR <= b - a <= CLIP_MAX_CEILING:
            raise ValueError(f"{fmt_duration(a)} to {fmt_duration(b)} is {b - a:g} s; each clip must "
                             f"be {CLIP_MIN_FLOOR:g} to {CLIP_MAX_CEILING:g} seconds.")
    for (a, b), (c, d) in zip(ranges, ranges[1:]):
        if c < b:
            raise ValueError(f"{fmt_duration(a)} to {fmt_duration(b)} overlaps "
                             f"{fmt_duration(c)} to {fmt_duration(d)}.")
    return {"mode": "exact", "ranges": ranges}
def ts_line(s) -> str:
    ts = s.get("ts")
    if not ts:
        return "Timestamps: off"
    if ts["mode"] == "part":
        a, b = ts.get("start"), ts.get("end")
        if a is None:
            return f"Part: to {fmt_duration(b)}"
        return f"Part: from {fmt_duration(a)}" if b is None else f"Part: {fmt_duration(a)} to {fmt_duration(b)}"
    first = ts["ranges"][0]
    return f"Exact clips: {len(ts['ranges'])}, first {fmt_duration(first[0])} to {fmt_duration(first[1])}"
def link_timestamps(text):
    """``(ts, note)`` for the words around a link. "from 2:10 to 7:40" fills Part of
    video, bare ranges fill Exact clips. Anything else is ignored; a note says so only
    when it looked like times."""
    rest = _URL_RE.sub(" ", text or "").strip()
    if not rest:
        return None, None
    try:
        return parse_timestamps(rest, "part" if re.match(r"(?:from|to)\b", rest, re.I) else "exact"), None
    except ValueError as e:
        if re.search(r"\d:\d", rest):
            return None, f"Timestamps in your message were ignored: {e} Use the Timestamps button."
        return None, None
def _num(v) -> str:
    return str(int(v)) if v == int(v) else f"{v:.3f}".rstrip("0")
def clean_volume(raw):
    """A music percentage (the default for nothing), or None when it is not one."""
    try:
        value = bg_music.volume(raw)
    except bg_music.MusicError:
        return None
    return int(value) if value == int(value) else value


def music_label(s) -> str:
    track = s.get("music")
    return f"{track['name']}, {_num(s.get('mvol', bg_music.DEFAULT_VOLUME))}%" if track else "off"


def music_file(msg) -> Optional[tuple]:
    """(Telegram file, track name) of a message that carries sound, else None."""
    audio, voice, video, doc = (msg.get(k) for k in ("audio", "voice", "video", "document"))
    if audio:
        title = " - ".join(p for p in (audio.get("performer"), audio.get("title")) if p) if audio.get(
            "title") else ""
        found, name = audio, title or os.path.splitext(audio.get("file_name") or "")[0]
    elif voice:
        found, name = voice, "Voice message"
    elif video:
        found, name = video, os.path.splitext(video.get("file_name") or "")[0]
    elif doc and (str(doc.get("mime_type", "")).startswith(("audio/", "video/"))
                  or os.path.splitext(doc.get("file_name") or "")[1].lower() in MUSIC_EXT):
        found, name = doc, os.path.splitext(doc.get("file_name") or "")[0]
    else:
        return None
    return found, " ".join(str(name).split())[:120] or "Telegram track"


def clean_settings(s) -> dict:
    """Every key present with a value the current code offers (old presets may name
    a style that is gone). Split on forces vertical: the split renders 9:16 only."""
    s = s if isinstance(s, dict) else {}
    out = {k: s.get(k) if s.get(k) in choices else DEFAULTS[k]
           for k, (_, choices) in {**OPTIONS, **SPLIT_OPTIONS}.items()}
    out["off"] = parse_offset(s.get("off")) or "0"
    src = s.get("src")
    out["src"] = ({"id": src["id"], "name": str(src.get("name") or "video")[:64]}
                  if isinstance(src, dict) and isinstance(src.get("id"), str)
                  and _ID_RE.match(src["id"]) else None)
    track = s.get("music")
    out["music"] = ({"id": track["id"], "name": str(track.get("name") or "track")[:64]}
                    if isinstance(track, dict) and isinstance(track.get("id"), str)
                    and _ID_RE.match(track["id"]) else None)
    out["mvol"] = clean_volume(s.get("mvol")) or bg_music.DEFAULT_VOLUME
    out["tc"] = clean_tc(s.get("tc"))
    out["ts"] = None
    out["spl"] = "on" if s.get("spl") == "on" else "off"
    if out["spl"] == "on" or out["lay"] == "tweet_card":
        out["fmt"] = "vertical"
    return out


AVATAR_MAX = 5_000_000   # tweet_card.AVATAR_UPLOAD_MAX_BYTES; the API still has the last word
TC_KEYS = {"headline": ("text", "highlight", "highlight_ratio", "highlight_color", "font"),
           "footer": ("enabled", "text", "font"), "date": ("enabled", "text", "font"),
           "stats": ("enabled", "retweets", "quote_tweets", "likes", "font"),
           "profile": ("name", "handle", "show_badge", "avatar", "badge_color", "show_menu_dots", "font"),
           "captions": ("font",)}
HIGHLIGHTS = ("auto", "marker", "none")
TC_COLORS = {"yellow": "#FFD400", "red": "#FF3B30", "orange": "#FF9500", "green": "#34C759",
             "blue": "#1D9BF0", "pink": "#FF2D87", "white": "#FFFFFF"}
# Font picker: callback code -> (config section, label); the families come from tweet_card_fonts.
TC_FONTS = {"fpf": ("profile", "Name and handle"), "fhl": ("headline", "Headline"),
            "fst": ("stats", "Stats"), "fdt": ("date", "Date line"),
            "fft": ("footer", "Footer"), "fcp": ("captions", "Captions")}
TC_PROMPTS = {
    "hl": "Send the headline. Wrap words in **double stars** to colour that part yellow. "
          "Send auto for the clip's own headline (up to 200 characters).",
    "ft": "Send the footer line (up to 80 characters), off to hide it, or default.",
    "dt": "Send the date line (up to 80 characters), auto for a random date, off to hide it, or default.",
    "st": "Send three values: retweets, quote tweets, likes, e.g. 2.5M 54.5K 792. "
          "Send random for random stats.",
    "nm": "Send the display name (1 to 60 characters), or default.",
    "hd": "Send the handle, e.g. @yourchannel (the @ is added if missing), or default.",
    "av": "Send a photo or an image file for the avatar (up to 5 MB), or send default.",
    "hc": "Send the highlight colour as #RRGGBB or a name (" + ", ".join(TC_COLORS) + "), or default.",
    "hr": "Send how much of the headline to highlight, as a percentage from 0 to 100 (50 is the "
          "default look), or default. It applies when Highlight is auto.",
    "bc": "Send the badge colour as #RRGGBB or a name (" + ", ".join(TC_COLORS) + "), or default.",
    **{code: f"Send the font family for {label.lower()}: a bundled one ({', '.join(card_fonts.FAMILIES)}) "
             "or a family installed on the server (up to 60 characters). Font files cannot be sent here. "
             "Send default for the standard font."
       for code, (_, label) in TC_FONTS.items()},
}
TC_CYCLES = {   # tc:<code> button -> (section, key, values in the order the button steps through)
    "vb": ("profile", "show_badge", (None, True, False)),
    "hm": ("headline", "highlight", (None, *HIGHLIGHTS[1:], HIGHLIGHTS[0])),
    "so": ("stats", "enabled", (None, False, True)),
    "md": ("profile", "show_menu_dots", (None, False, True)),
}
_HANDLE_RE = re.compile(r"^@\w{1,39}$")
def clean_tc(raw) -> dict:
    """The Tweet Card overrides the bot manages: unknown keys and values the config
    module rejects are dropped one by one, so an old preset never breaks."""
    out: dict = {}
    for sec, keys in TC_KEYS.items():
        part = raw.get(sec) if isinstance(raw, dict) else None
        for k in keys:
            if not isinstance(part, dict) or k not in part:
                continue
            try:
                card_cfg.validate_untrusted({sec: {k: part[k]}})
            except card_cfg.ConfigError:
                continue
            value = part[k]
            if sec == "stats" and k in ("retweets", "quote_tweets", "likes") and (
                    not isinstance(value, str) or parse_stat(value) is None):
                continue
            out.setdefault(sec, {})[k] = value
    return out
def _tc_part(tc, sec) -> dict:
    return {k: v for k, v in (tc.get(sec) or {}).items() if k != "font"}
def tc_names(tc) -> list:
    p, h, st = tc.get("profile") or {}, tc.get("headline") or {}, tc.get("stats") or {}
    names = [n for k, n in (("text", "headline"), ("highlight", "highlight"),
                            ("highlight_ratio", "highlight share"),
                            ("highlight_color", "highlight colour")) if k in h]
    names += [sec for sec in ("footer", "date") if _tc_part(tc, sec)]
    if set(st) & {"retweets", "quote_tweets", "likes"}:
        names.append("stats")
    if "enabled" in st:
        names.append("stats row")
    names += [n for k, n in (("name", "name"), ("handle", "handle"), ("show_badge", "badge"),
                             ("badge_color", "badge colour"), ("show_menu_dots", "menu dots"),
                             ("avatar", "avatar")) if k in p]
    if any("font" in (tc.get(sec) or {}) for sec, _ in TC_FONTS.values()):
        names.append("fonts")
    return names
def tc_line(s) -> str:
    names = tc_names(s["tc"])
    return "Tweet card: " + (", ".join(names) + " changed" if names else "defaults")
def _tc_put(tc, sec, **fields):
    tc[sec] = {**(tc.get(sec) or {}), **fields}
def _tc_drop(tc, sec, *keys):
    part = {k: v for k, v in (tc.get(sec) or {}).items() if keys and k not in keys}
    if part:
        tc[sec] = part
    else:
        tc.pop(sec, None)
def parse_stat(text) -> Optional[str]:
    """A count like 2.5M, 54.5K, 792 or 1,200 (or random), else None."""
    t = "".join(str(text).split())
    if t.lower() == "random":
        return "random"
    return t[:-1] + t[-1].upper() if card_cfg.parse_count(t) is not None and len(t) <= 12 else None
def tc_apply(tc, field, text) -> dict:
    """``tc`` with the typed ``text`` applied to ``field``; ValueError(message) on bad input."""
    new, text = copy.deepcopy(tc), " ".join(str(text).split())
    word = text.lower()
    if field == "hl":
        _tc_drop(new, "headline", "text")
        if word not in ("auto", "default"):
            if len(text) > 200:
                raise ValueError("That headline is over 200 characters.")
            _tc_put(new, "headline", text=text)
    elif field == "ft":
        _tc_drop(new, "footer", "enabled", "text")
        if word == "off":
            _tc_put(new, "footer", enabled=False)
        elif word != "default":
            if len(text) > 80:
                raise ValueError("That footer is over 80 characters.")
            _tc_put(new, "footer", text=text)
    elif field == "dt":
        _tc_drop(new, "date", "enabled", "text")
        if word == "off":
            _tc_put(new, "date", enabled=False)
        elif word != "default":
            if len(text) > 80:
                raise ValueError("That date line is over 80 characters.")
            _tc_put(new, "date", enabled=True, text="auto" if word == "auto" else text)
    elif field == "st":
        _tc_drop(new, "stats", "retweets", "quote_tweets", "likes")
        if word not in ("random", "default"):
            vals = [parse_stat(v) for v in re.split(r"[\s/|;]+", text) if v]
            if len(vals) != 3 or None in vals:
                raise ValueError("Send three counts like 2.5M 54.5K 792 (retweets, quote tweets, "
                                 "likes), or random.")
            _tc_put(new, "stats", retweets=vals[0], quote_tweets=vals[1], likes=vals[2])
    elif field == "nm":
        _tc_drop(new, "profile", "name")
        if word != "default":
            if len(text) > 60:
                raise ValueError("That name is over 60 characters.")
            _tc_put(new, "profile", name=text)
    elif field == "hd":
        _tc_drop(new, "profile", "handle")
        if word != "default":
            handle = text if text.startswith("@") else "@" + text
            if not _HANDLE_RE.match(handle):
                raise ValueError("A handle is letters, digits and _ only, up to 40 characters, "
                                 "e.g. @yourchannel.")
            _tc_put(new, "profile", handle=handle)
    elif field == "av":
        _tc_drop(new, "profile", "avatar")
    elif field == "hr":
        _tc_drop(new, "headline", "highlight_ratio")
        if word != "default":
            try:
                pct = float(word.rstrip("%"))
            except ValueError:
                pct = -1
            if not 0 <= pct <= 100:
                raise ValueError("Send a percentage from 0 to 100, like 50, or default.")
            _tc_put(new, "headline", highlight_ratio=round(pct / 100, 2))
    elif field in ("hc", "bc"):
        sec, key = ("headline", "highlight_color") if field == "hc" else ("profile", "badge_color")
        _tc_drop(new, sec, key)
        if word != "default":
            color = TC_COLORS.get(word) or "#" + text.lstrip("#").upper()
            if not re.fullmatch(r"#[0-9A-F]{6}", color):
                raise ValueError("A colour is #RRGGBB, like #FFD400, or one of: " + ", ".join(TC_COLORS) + ".")
            _tc_put(new, sec, **{key: color})
    elif field in TC_FONTS:
        sec = TC_FONTS[field][0]
        _tc_drop(new, sec, "font")
        if word != "default":
            if len(text) > 60 or "/" in text or "\\" in text or text.lower().endswith(card_cfg.FONT_EXTENSIONS):
                raise ValueError("Send a font family name (up to 60 characters). Font files cannot be set here.")
            _tc_put(new, sec, font={"family": text})
    try:
        card_cfg.validate_untrusted(new)
    except card_cfg.ConfigError as e:
        raise ValueError(f"The card config refused that: {e}")
    return new
def tc_payload(s) -> Optional[str]:
    """The /api/process ``tweet_card`` JSON: only Tweet Card jobs, only changed fields."""
    return json.dumps(s["tc"]) if s["lay"] == "tweet_card" and s["tc"] else None
def split_body(job_id, i, s) -> dict:
    """The /api/clip/split body for clip ``i`` with split settings ``s``."""
    extra = {"kind": "upload", "upload_id": s["src"]["id"], "offset_s": float(s["off"])}
    top, bottom = (extra, {"kind": "source"}) if s["pos"] == "top" else ({"kind": "source"}, extra)
    # The ratio is the top slot's share: 60/40 keeps the 60 on the main clip.
    ratio = "50/50" if s["rat"] == "50/50" else ("40/60" if s["pos"] == "top" else "60/40")
    return {"job_id": job_id, "clip_index": i,
            "slots": {"top": top, "bottom": bottom, "ratio": ratio,
                      "audio": {"extra": "upload"}.get(s["aud"], s["aud"]), "loop": True}}


def form_fields(s) -> dict:
    """The /api/process form fields for panel settings."""
    lo, hi = s["len"].split("-")
    ts = s.get("ts")
    exact = bool(ts) and ts["mode"] == "exact"
    f = {"output_format": s["fmt"], "layouts": s["lay"],
         "captions": "false" if s["cap"] == "off" else s["cap"],
         "auto_hook": "false" if s["hook"] == "off" else "true",
         "language": s["lng"], "hindi_script": s["hs"], "transcriber": s["asr"]}
    if s["hook"] != "off":
        f["auto_hook_style"] = s["hook"]
    if not exact:
        f.update(clip_min_seconds=lo, clip_max_seconds=hi)
        if s["n"] != "auto":
            f["target_clips"] = s["n"]
    if exact:
        f["clip_ranges"] = json.dumps(ts["ranges"])
    elif ts:
        for key, value in (("source_start", ts.get("start")), ("source_end", ts.get("end"))):
            if value is not None:
                f[key] = _num(value)
    if tc_payload(s):
        f["tweet_card"] = tc_payload(s)
    if s.get("music"):
        f.update(music_id=s["music"]["id"], music_volume=_num(s.get("mvol", bg_music.DEFAULT_VOLUME)))
    return f


def preset_name(text: str) -> str:
    """Letters, digits, space, _ and -; at most NAME_BYTES bytes of UTF-8."""
    name = " ".join(re.sub(r"[^\w \-]+", "", text or "").split())
    return name.encode()[:NAME_BYTES].decode("utf-8", "ignore").strip()


def _label(v) -> str:
    return {"none": "plain crop", "en": "English", "hi": "Hindi", "ja": "Japanese", "tinyasr": "TinyASR",
            "whisper": "Whisper"}.get(v, str(v).replace("_", " "))


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def explain(clip) -> dict:
    """``why`` (at most WHY_CHARS) and ``conf`` (1-5) of a clip, when it has them."""
    out = {}
    why = " ".join(str(clip.get("why") or "").split())
    if why:
        out["why"] = why if len(why) <= WHY_CHARS else why[:WHY_CHARS - 1].rstrip() + "…"
    conf = clip.get("confidence")
    if isinstance(conf, int) and not isinstance(conf, bool) and 1 <= conf <= 5:
        out["conf"] = conf
    return out


_Q = "\"“”„«»"
_QUOTES_RE = re.compile(rf"^\s*[{_Q}](.+?)[{_Q}]\s*(?:\.\.+|…|to|-|–|—)\s*[{_Q}](.+?)[{_Q}]\s*$", re.I)
_RANGE_RE = re.compile(r"^\s*([\d:.]+)\s*(?:-|–|—|\.\.+|to)\s*([\d:.]+)\s*$", re.I)
CUT_USAGE = ("Usage: /cut <job> <start>-<end> (mm:ss or seconds, e.g. 1:20-2:05), or "
             "/cut <job> \"from words\" .. \"to words\". Or reply to a job or clip message with "
             "the range. 5 s to 3 min; free.")


def best_first(clips) -> list:
    """Indices of ``clips`` best first by ``clip_rank`` (rank_score, then the
    model's score); ties keep their order."""
    return sorted(range(len(clips)), key=lambda i: tuple(-x for x in clip_rank(clips[i])))


def parse_clock(text) -> Optional[float]:
    """Seconds from "75", "1:15", "1:02:03" or "1:15.5", else None."""
    parts = str(text or "").strip().split(":")
    if not 1 <= len(parts) <= 3:
        return None
    try:
        nums = [float(p) if i == len(parts) - 1 else int(p) for i, p in enumerate(parts)]
    except ValueError:
        return None
    if any(not 0 <= n < float("inf") for n in nums) or any(n >= 60 for n in nums[1:]):
        return None
    secs = 0.0
    for n in nums:
        secs = secs * 60 + n
    return secs


def parse_cut(text) -> Optional[dict]:
    """/api/clip/cut fields for "1:20-2:05" or "\"from\" .. \"to\"", else None."""
    m = _QUOTES_RE.match(text or "")
    if m and m.group(1).strip() and m.group(2).strip():
        return {"from_text": m.group(1).strip(), "to_text": m.group(2).strip()}
    m = _RANGE_RE.match(text or "")
    if m:
        a, b = parse_clock(m.group(1)), parse_clock(m.group(2))
        if a is not None and b is not None and b > a:
            return {"start": a, "end": b}
    return None


def _btn(text, data):
    return {"text": text, "callback_data": data}


def _rows(buttons, per):
    return [buttons[i:i + per] for i in range(0, len(buttons), per)]


def _parse_ids(raw: str) -> set:
    out = set()
    for p in (raw or "").split(","):
        try:
            out.add(int(p.strip()))
        except ValueError:
            pass
    return out


def parse_command(text: str):
    """('/cmd', 'rest') for a slash command (bot suffix stripped), else None."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None
    head, _, rest = text.partition(" ")
    return head.split("@")[0].lower(), rest.strip()


def extract_url(text: str) -> Optional[str]:
    m = _URL_RE.search(text or "")
    return m.group(0).rstrip(".,;)") if m else None


def _zone(tz: str):
    """(tzinfo, name actually used): UTC when the zone database has no such zone
    (Windows without tzdata)."""
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(tz), tz
    except Exception:
        return timezone.utc, "UTC"


def parse_when(text: str, tz: str = "UTC"):
    """(aware datetime, tz name actually used). ValueError on bad text."""
    naive = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
    zone, used = _zone(tz)
    return naive.replace(tzinfo=zone), used


def quick_time(code, now, tz="UTC") -> Optional[datetime]:
    """The UTC instant of a schedule-menu quick choice, days counted in ``tz``."""
    if code not in QUICK:
        return None
    _, days, hour = QUICK[code]
    if days is None:
        return now + timedelta(hours=1)
    zone, _ = _zone(tz)
    d = now.astimezone(zone).date() + timedelta(days=days)
    return datetime(d.year, d.month, d.day, hour, tzinfo=zone).astimezone(timezone.utc)


def check_when(when, now) -> Optional[str]:
    """Why ``when`` cannot be a scheduled upload time, or None."""
    if when <= now:
        return "That time is in the past."
    if when > now + MAX_AHEAD:
        return "That is more than 60 days away."
    return None


class IntakeBot:
    def __init__(self, api_base, token, allowed_chat_ids, client_factory, state_path,
                 tz="UTC", send_files=True, public_url="",
                 n8n_url="", n8n_secret="", top_clips=3):
        self.api = api_base.rstrip("/")
        self.token = token
        self.allowed = set(allowed_chat_ids)
        self.client_factory = client_factory
        self.state_path = state_path
        self.tz = tz
        self.send_files, self.public_url = send_files, public_url.rstrip("/")
        self.n8n_url, self.n8n_secret = n8n_url, n8n_secret
        self.top_clips = max(1, int(top_clips))   # sent on completion; the rest behind Show more
        self.sleep = asyncio.sleep
        self.tick_sleep = asyncio.sleep               # scheduler loop (tests inject both)
        self.now = lambda: datetime.now(timezone.utc)
        self.offset = 0
        self.jobs: dict = {}      # str(chat_id) -> last 20 job ids
        self.drive_waiting: list = []   # videos in the Drive input folder at the last look
        self.data = {k: {} for k in STATE_KEYS}
        self.ignored = 0
        self._tasks: set = set()
        self.drive_wake = asyncio.Event()   # something for the Drive watcher to do now
        self.keep_failed: set = set()   # clips whose last cleanup protection could not be set
        self._load()

    # --- plumbing -------------------------------------------------------
    def _safe(self, e) -> str:
        out = str(e)
        for secret in (self.token, self.n8n_secret, self.n8n_url):
            if secret:
                out = out.replace(secret, "***")
        return out

    def _load(self):
        try:
            with open(self.state_path) as f:
                s = json.load(f)
            self.offset = int(s.get("offset", 0))
            self.jobs = {str(k): list(v) for k, v in s.get("jobs", {}).items()}
            self.data.update({k: dict(s.get(k) or {}) for k in STATE_KEYS})
        except Exception:
            pass

    def _save(self):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.state_path)), exist_ok=True)
            for key, cap in (("job_settings", 200), ("clips", 500)):
                for old in list(self.data[key])[:-cap]:
                    if self.data[key][old].get("state") not in ("scheduled", "pending", "uploading"):   # never drop a pending upload
                        del self.data[key][old]
            jsonfile.write_json_atomic(self.state_path,
                                       {"offset": self.offset, "jobs": self.jobs, **self.data})
        except Exception as e:
            log.warning("telegram state not saved: %s", self._safe(e))

    async def _tg(self, c, method, **kw):
        """Bot API call; returns the `result` or None (logged, token redacted)."""
        if not self.token:   # queue only (run_queue_only): nobody to talk to
            return None
        try:
            r = await c.post(f"{TG}/bot{self.token}/{method}", **kw)
            body = r.json()
            if not body.get("ok"):
                log.warning("telegram %s refused: %s", method, body.get("description", r.status_code))
                return None
            return body.get("result")
        except Exception as e:
            log.warning("telegram %s failed: %s", method, self._safe(e))
            return None

    async def _say(self, c, chat_id, text, markup=None):
        body = {"chat_id": chat_id, "text": text[:4000]}
        if markup is not None:
            body["reply_markup"] = {"inline_keyboard": markup}
        r = await self._tg(c, "sendMessage", json=body)
        return r.get("message_id") if isinstance(r, dict) else None

    async def _edit(self, c, chat_id, msg_id, text, markup=None):
        """editMessageText; `markup` None leaves no buttons, a list sets them."""
        if msg_id is None:
            return await self._say(c, chat_id, text, markup)
        await self._tg(c, "editMessageText",
                       json={"chat_id": chat_id, "message_id": msg_id, "text": text[:4000],
                             "reply_markup": {"inline_keyboard": markup or []}})
        return msg_id

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _remember(self, chat_id, job_id):
        lst = self.jobs.setdefault(str(chat_id), [])
        if job_id in lst:
            lst.remove(job_id)
        lst.append(job_id)
        del lst[:-20]
        self._save()

    def _resolve(self, chat_id, short):
        for j in reversed(self.jobs.get(str(chat_id), [])):
            if j.startswith(short):
                return j
        return None

    async def _api(self, c, method, path, **kw):
        """(status, json-or-{}) from the loopback API; (0, {}) on network error."""
        try:
            r = await c.request(method, f"{self.api}{path}", **kw)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {}
        except Exception as e:
            log.warning("api %s failed: %s", path, self._safe(e))
            return 0, {}

    @staticmethod
    def _detail(body) -> str:
        d = body.get("detail") if isinstance(body, dict) else None
        return d if isinstance(d, str) else "the server refused it"

    # --- updates --------------------------------------------------------
    async def handle_update(self, update):
        if "callback_query" in update:
            return await self.handle_callback(update["callback_query"])
        msg = update.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        user_id = (msg.get("from") or {}).get("id")
        # Both, as for callbacks: in a listed group an unlisted member gets nothing.
        if chat_id not in self.allowed or user_id not in self.allowed:
            self.ignored += 1
            log.info("ignored update from unlisted chat/user (%d so far)", self.ignored)
            return
        async with self.client_factory() as c:
            try:
                await self._dispatch(c, chat_id, msg)
            except Exception as e:
                log.warning("update failed: %s", self._safe(e))
                await self._say(c, chat_id, "Something went wrong with that message.")

    def _help(self):
        return HELP + ("" if self.uploads_enabled else NO_UPLOAD)

    async def _dispatch(self, c, chat_id, msg):
        text = msg.get("text") or ""
        cmd = parse_command(text)
        doc = msg.get("video") or msg.get("document")
        if doc and not (msg.get("video") or str(doc.get("mime_type", "")).startswith("video/")):
            doc = None
        # Any message ends a pending prompt; plain text (not a command or a link)
        # answers it, a video answers "send a video", a link "send a link".
        waiting = self.data["awaiting"].pop(str(chat_id), None)
        if waiting:
            self._save()
            kind = waiting.get("kind")
            caption = parse_command(msg.get("caption") or "")
            # Either state takes a link or a file: a link sent here never starts a job.
            if kind in MUSIC_WAITS and not cmd and not (caption and caption[0] == "/save"):
                url, found = extract_url(text), music_file(msg)
                if url or found:
                    return await self._music_add(c, chat_id, waiting, url=url, found=found)
                return await self._say(c, chat_id, "That is not a music file or a link. Press the button "
                                                   "to try again.")
            if kind == "split_video" and doc:
                return await self._split_video(c, chat_id, waiting, doc)
            if kind == "split_link" and text and not cmd and extract_url(text):
                return await self._split_link(c, chat_id, waiting, extract_url(text))
            if kind == "tc_av":
                return await self._tc_avatar(c, chat_id, waiting, msg)
            if kind not in ("split_video", "split_link") and text and not cmd and not extract_url(text):
                return await self._answer_prompt(c, chat_id, waiting, text)
        if doc:
            if int(doc.get("file_size") or 0) > FILE_LIMIT:
                return await self._say(c, chat_id, "That file is over 20 MB, which is the most a bot can "
                                                   "download. Send a link instead.")
            caption = parse_command(msg.get("caption") or "")
            if caption and caption[0] == "/save":
                return await self._save_video(c, chat_id, doc, caption[1])
            return await self._open_panel(c, chat_id, {"file": {
                k: doc.get(k) for k in ("file_id", "file_name", "file_size")}})
        reply = (msg.get("reply_to_message") or {}).get("message_id")
        if text and reply is not None and (cmd and cmd[0] == "/cut" or not cmd and parse_cut(text)):
            job = self._job_of_message(chat_id, reply)
            if job:
                return await self._cut(c, chat_id, cmd[1] if cmd else text, job)
        if cmd:
            name, rest = cmd
            fn = {"/cut": self._cut, "/scheduled": self._scheduled, "/presets": self._presets,
                  "/preset_delete": self._preset_delete,
                  "/preset_default": self._preset_default,
                  "/library": self._library, "/music": self._music_cmd, "/jobs": self._jobs,
                  "/clips": self._clips, "/queue": self._queue_cmd,
                  "/visibility": self._visibility_cmd, "/slots": self._slots_cmd,
                  "/drive": self._drive_cmd, "/channel": self._channel_cmd,
                  "/input": self._input_cmd}.get(name)
            if fn:
                return await fn(c, chat_id, rest)
            return await self._say(c, chat_id, self._help())
        url = extract_url(text)
        if not url:
            return await self._say(c, chat_id, self._help())
        ts, note = link_timestamps(text)
        await self._open_panel(c, chat_id, {"url": url}, ts, note)

    # --- settings panel -------------------------------------------------
    def _panels(self, chat_id) -> dict:
        return self.data["panels"].setdefault(str(chat_id), {})

    def _presets_of(self, chat_id) -> dict:
        return self.data["presets"].setdefault(str(chat_id), {})

    def _start_settings(self, chat_id) -> dict:
        name = self.data["default_preset"].get(str(chat_id))
        return clean_settings(self._presets_of(chat_id).get(name) or DEFAULTS)

    @staticmethod
    def panel_text(panel) -> str:
        src = panel["src"]
        what = (src.get("url") or (src.get("file") or src.get("drive_file") or {}).get("file_name")
                or "uploaded video")
        s, drive = panel["s"], drive_kind(src)
        lines = [f"{label}: {_label(s[k])}" for k, (label, _) in OPTIONS.items()]
        if s["spl"] == "on":
            lines[list(OPTIONS).index("fmt")] += " (split screen needs it)"
        elif s["lay"] == "tweet_card":
            lines[list(OPTIONS).index("fmt")] += " (Tweet Card needs it)"
        if (s.get("ts") or {}).get("mode") == "exact":
            for key in ("n", "len"):
                lines[list(OPTIONS).index(key)] += " (exact clips)"
        if s["lay"] == "tweet_card":
            lines.append(tc_line(s))
        if drive:
            lines = [ln for k, ln in zip([*OPTIONS, "tc"], lines) if k not in DRIVE_HIDDEN]
        note = f"\n\n⚠️ {panel['note']}" if panel.get("note") else ""
        music = f"Music: {music_label(s)}"
        if drive == "all":
            return ("Google Drive videos: every video in the input folder is made with these settings.\n\n"
                    + "\n".join([*lines, music]) + note + "\n\nPick options, then press Save.")
        lines.append(ts_line(s))
        if not drive:
            lines.append(IntakeBot.split_line(s))
        lines.append(music)
        return f"New job: {what}\n\n" + "\n".join(lines) + note + "\n\nPick options, then press Start."

    @staticmethod
    def split_line(s) -> str:
        if s["spl"] != "on":
            return "Split screen: off"
        name = s["src"]["name"] if s["src"] else "not picked yet"
        return (f"Split screen: on, extra video {name} at the {s['pos']}, {s['rat']} "
                f"(the bigger part is the clip), audio {s['aud']}, from {s['off']} s")

    @staticmethod
    def panel_keyboard(s, drive=None):
        opts = [_btn(f"{label}: {_label(s[k])}", f"m:{k}") for k, (label, _) in OPTIONS.items()
                if not (drive and k in DRIVE_HIDDEN)]
        if not drive:
            opts.append(_btn(f"Split screen: {s['spl']}", "m:spl"))
        if drive != "all":
            opts.append(_btn(f"Timestamps: {(s.get('ts') or {}).get('mode', 'off')}", "m:ts"))
        start = [_btn("✅ Save for Drive videos" if drive == "all" else "▶️ Start", "go")]
        if s["lay"] == "tweet_card":
            start.append(_btn("🐦 Tweet card details", "m:tc"))
        music = [_btn(f"Music: {music_label(s)}"[:60], "m:mus")]
        return _rows(opts, 2) + [music, start, [_btn("💾 Save as preset", "sv"), _btn("📂 Load preset", "ld")],
                                 [_btn("✖️ Cancel", "x")]]
    @staticmethod
    def tc_keyboard(s):
        tc = s["tc"]
        p = tc.get("profile") or {}
        def mode(sec):
            part = _tc_part(tc, sec)
            if not part:
                return "default"
            if part.get("enabled") is False:
                return "off"
            return "auto" if part.get("text") == "auto" else "custom"
        badge = {None: "default", True: "on", False: "off"}[p.get("show_badge")]
        counts = set(tc.get("stats") or {}) & {"retweets", "quote_tweets", "likes"}
        rows = [[_btn(f"Headline: {'custom' if 'text' in (tc.get('headline') or {}) else 'auto'}", "tw:hl"),
                 _btn(f"Footer: {mode('footer')}", "tw:ft")],
                [_btn(f"Date: {mode('date')}", "tw:dt"),
                 _btn(f"Stats: {'custom' if counts else 'random'}", "tw:st")],
                [_btn(f"Name: {p.get('name', 'default')}"[:40], "tw:nm"),
                 _btn(f"Handle: {p.get('handle', 'default')}"[:40], "tw:hd")],
                [_btn(f"Verified badge: {badge}", "tc:vb"),
                 _btn(f"Avatar: {'set' if p.get('avatar') else 'default'}", "tw:av")],
                [_btn("🎨 Style", "m:tcs"), _btn("🔤 Fonts", "m:tcf")]]
        if tc:
            rows.append([_btn("↩️ Reset to defaults", "tc:reset"), _btn("⭐ Save as my default", "tc:save")])
        return rows + [[_btn("▶️ Start", "go"), _btn("⏭ Skip, use defaults", "tk")], [_btn("« Back", "m:")]]
    @staticmethod
    def tc_style_keyboard(s):
        tc = s["tc"]
        p, h, st = tc.get("profile") or {}, tc.get("headline") or {}, tc.get("stats") or {}
        flag = lambda v: {None: "default", True: "on", False: "off"}[v]
        return [[_btn(f"Highlight: {h.get('highlight', 'default')}", "tc:hm"),
                 _btn(f"Highlight colour: {h.get('highlight_color', 'default')}", "tw:hc")],
                [_btn("Highlight share: " + (f"{round(h['highlight_ratio'] * 100)}%" if "highlight_ratio" in h
                                             else "default"), "tw:hr")],
                [_btn(f"Stats row: {flag(st.get('enabled'))}", "tc:so"),
                 _btn(f"Menu dots: {flag(p.get('show_menu_dots'))}", "tc:md")],
                [_btn(f"Badge colour: {p.get('badge_color', 'default')}", "tw:bc")],
                [_btn("« Back", "m:tc")]]
    @staticmethod
    def tc_fonts_keyboard(s):
        rows = [_btn(f"{label}: {((s['tc'].get(sec) or {}).get('font') or {}).get('family', 'default')}"[:40],
                     f"tf:{code}") for code, (sec, label) in TC_FONTS.items()]
        return _rows(rows, 2) + [[_btn("« Back", "m:tc")]]
    @staticmethod
    def tc_font_keyboard(s, code):
        sec = TC_FONTS[code][0]
        now = ((s["tc"].get(sec) or {}).get("font") or {}).get("family")
        rows = [[_btn(("✓ " if now is None else "") + f"Default ({card_fonts.default_family(sec)})", f"tf:{code}:d")]]
        rows += [[_btn(("✓ " if now == fam else "") + fam, f"tf:{code}:{n}")]
                 for n, fam in enumerate(card_fonts.FAMILIES)]
        if now is not None and now not in card_fonts.FAMILIES:
            rows.append([_btn(f"✓ {now}"[:40], f"tf:{code}:x")])
        return rows + [[_btn("⌨️ Type a family name", f"tw:{code}")], [_btn("« Back", "m:tcf")]]
    @staticmethod
    def option_keyboard(s, key):
        opts = {**OPTIONS, **SPLIT_OPTIONS}
        choices = [_btn(("✓ " if v == s[key] else "") + _label(v), f"s:{key}:{v}")
                   for v in opts[key][1]]
        if key == "off":
            choices.append(_btn("⌨️ Type seconds", "sw:o"))
        return _rows(choices, 3) + [[_btn("« Back", "m:spl" if key in SPLIT_OPTIONS else "m:")]]

    @staticmethod
    def split_keyboard(s):
        on = s["spl"] == "on"
        rows = [[_btn(("✓ " if not on else "") + "Off", "s:spl:off"),
                 _btn(("✓ " if on else "") + "On (vertical only)", "s:spl:on")],
                [_btn(f"Extra video: {s['src']['name'] if s['src'] else 'pick one'}", "m:src")]]
        opts = [_btn(f"{label}: {s[k]}", f"m:{k}") for k, (label, _) in SPLIT_OPTIONS.items()]
        return rows + _rows(opts, 2) + [[_btn("« Back", "m:")]]

    @staticmethod
    def ts_keyboard(s):
        mode = (s.get("ts") or {}).get("mode")
        return [[_btn(("✓ " if mode == "part" else "") + "Part of video", "sw:p")],
                [_btn(("✓ " if mode == "exact" else "") + "Exact clips", "sw:x")],
                [_btn("Clear", "ts:c")], [_btn("« Back", "m:")]]
    @staticmethod
    def source_keyboard():
        return [[_btn("📚 Library", "sl")], [_btn("📤 Send a video", "sw:v")],
                [_btn("🔗 Send a link", "sw:u")], [_btn("« Back", "m:spl")]]

    @staticmethod
    def pick_keyboard(items):
        return [[_btn(str(i.get("name") or "video")[:40], f"sp:{i['id']}")] for i in items
                if _ID_RE.match(str(i.get("id")))] + [[_btn("« Back", "m:src")]]

    @staticmethod
    def library_keyboard(items):
        return [[_btn(f"🗑 {str(i.get('name') or 'video')[:40]}", f"lx:{i['id']}")] for i in items
                if _ID_RE.match(str(i.get("id")))]

    @staticmethod
    def music_keyboard(s, items, last):
        """The track and volume choice; ``last`` is the bottom row."""
        cur, vol = (s.get("music") or {}).get("id"), s.get("mvol", bg_music.DEFAULT_VOLUME)
        rows = [[_btn(("✓ " if not cur else "") + "Off", "mu:off")]]
        rows += [[_btn((("✓ " if i["id"] == cur else "") + str(i.get("name") or "track"))[:40], f"mu:{i['id']}")]
                 for i in items if _ID_RE.match(str(i.get("id")))]
        rows.append([_btn("🔗 Send a link", "sw:ml"), _btn("📤 Send a file", "sw:mf")])
        rows += _rows([_btn(("✓ " if vol == v else "") + f"{v}%", f"mv:{v}") for v in VOLUMES], 3)
        return rows + [[_btn("⌨️ Type a number", "sw:mv")], last]

    def presets_keyboard(self, chat_id):
        names = sorted(self._presets_of(chat_id))
        return _rows([_btn(n, f"l:{n}") for n in names], 2) + [[_btn("« Back", "m:")]]

    async def _library_items(self, c):
        """(items, None) from the API, or (None, reason)."""
        status, body = await self._api(c, "GET", "/api/slot-uploads")
        if status != 200:
            return None, "SilentShorts is not reachable" if status == 0 else self._detail(body)
        return [i for i in body.get("items") or [] if isinstance(i, dict)], None

    async def _check_split_src(self, c, panel):
        """A preset may name a library video deleted since: split off for this run."""
        s = panel["s"]
        panel.pop("note", None)
        if s["spl"] != "on" or not s["src"]:
            return
        items, _err = await self._library_items(c)
        if items is not None and s["src"]["id"] not in {i.get("id") for i in items}:
            s["spl"] = "off"
            panel["note"] = (f"The split-screen video {s['src']['name']} is no longer in the "
                             "library, so split screen is off for this run.")

    async def _check_music(self, c, panel) -> bool:
        """True when the chosen track is gone from the library: music is then off for this run."""
        s = panel["s"]
        track = s.get("music")
        if not track:
            return False
        items, _err = await self._music_items(c)
        if items is None or track["id"] in {i.get("id") for i in items}:
            return False
        s["music"] = None
        note = (f"The track {track['name']} is no longer in the library, so this run has no music. "
                "Choose again under Music.")
        panel["note"] = "\n".join(n for n in (panel.get("note"), note) if n)
        return True

    async def _open_panel(self, c, chat_id, src, ts=None, note=None):
        saved = self.data["queue"].get("drive_settings") if drive_kind(src) else None
        panel = {"src": src, "s": clean_settings(saved) if saved else self._start_settings(chat_id)}
        await self._check_split_src(c, panel)
        await self._check_music(c, panel)
        panel["s"]["ts"] = ts
        if note and not panel.get("note"):
            panel["note"] = note
        mid = await self._say(c, chat_id, self.panel_text(panel),
                              self.panel_keyboard(panel["s"], drive_kind(src)))
        if mid is None:
            return
        self._keep_panel(chat_id, mid, panel)

    def _keep_panel(self, chat_id, mid, panel):
        panels = self._panels(chat_id)
        panels[str(mid)] = panel
        for old in list(panels)[:-10]:
            del panels[old]
        self._save()

    async def _redraw(self, c, chat_id, mid, panel, markup=None):
        await self._edit(c, chat_id, mid, self.panel_text(panel), markup or self.panel_keyboard(panel["s"], drive_kind(panel["src"])))

    async def _keys(self, c, chat_id, mid, markup):
        await self._tg(c, "editMessageReplyMarkup", json={
            "chat_id": chat_id, "message_id": mid, "reply_markup": {"inline_keyboard": markup}})

    # --- callbacks ------------------------------------------------------
    async def handle_callback(self, cq):
        m = cq.get("message") or {}
        chat_id = (m.get("chat") or {}).get("id")
        user_id = (cq.get("from") or {}).get("id")
        # Both: in a group, the chat being listed must not let any member press.
        if chat_id not in self.allowed or user_id not in self.allowed:
            self.ignored += 1
            log.info("ignored callback from unlisted chat/user (%d so far)", self.ignored)
            return
        async with self.client_factory() as c:
            try:
                note = await self._on_callback(c, chat_id, m.get("message_id"), cq.get("data") or "")
            except Exception as e:
                log.warning("callback failed: %s", self._safe(e))
                note = "Something went wrong."
            body = {"callback_query_id": cq.get("id")}
            if note:
                body["text"] = note[:190]
            await self._tg(c, "answerCallbackQuery", json=body)

    async def _on_callback(self, c, chat_id, mid, data):
        """Returns the toast text for answerCallbackQuery (or None)."""
        head, _, arg = data.partition(":")
        if head in QUEUE_HEADS:
            return await self._queue_callback(c, chat_id, mid, head, arg)
        if head in ("u", "k", "t", "q", "qa", "qt", "qb", "qy", "qn", "qc", "qx"):
            return await self._clip_action(c, chat_id, mid, head, arg)
        if head == "ow":
            return await self._confirm_overwrite(c, chat_id, mid, arg == "y")
        if head == "lx":
            return await self._library_delete(c, chat_id, mid, arg)
        if head in ("di", "dt"):
            return await self._input_callback(c, chat_id, mid, head, arg)
        if head in ("cj", "cy", "cn"):
            return await self._job_cancel(c, chat_id, mid, head, arg)
        if head == "sm":
            return await self._show_more(c, chat_id, mid, arg)
        if head in ("md", "my", "mn", "ma"):
            return await self._music_library_action(c, chat_id, mid, head, arg)
        if head == "mc":
            return await self._clip_music_open(c, chat_id, arg)
        panel = self._panels(chat_id).get(str(mid))
        if panel is None:
            return "This panel has expired. Send the link again."
        s = panel["s"]
        if "clip" in panel and not (head in ("mu", "mv", "x", "go")
                                    or head == "sw" and arg in MUSIC_PROMPTS):
            return None
        if head == "mu":
            return await self._music_pick(c, chat_id, mid, panel, arg)
        if head == "mv":
            if arg not in map(str, VOLUMES):
                return None
            s["mvol"] = int(arg)
            self._save()
            await self._redraw_music(c, chat_id, mid, panel)
            return f"Music volume {arg}%."
        if head == "go" and "clip" in panel:
            return await self._clip_music_apply(c, chat_id, mid, panel)
        if head == "m" and arg == "mus":
            items, note = await self._import_music(c)
            if items is None:
                return f"Could not read the music: {note}"
            await self._keys(c, chat_id, mid, self.music_keyboard(s, items, [_btn("« Back", "m:")]))
            return note or None
        if head == "m":
            if arg in OPTIONS or arg in SPLIT_OPTIONS:
                kb = self.option_keyboard(s, arg)
            else:
                kb = {"spl": lambda: self.split_keyboard(s), "tc": lambda: self.tc_keyboard(s),
                      "tcs": lambda: self.tc_style_keyboard(s), "tcf": lambda: self.tc_fonts_keyboard(s),
                      "ts": lambda: self.ts_keyboard(s), "src": self.source_keyboard}.get(
                          arg, lambda: self.panel_keyboard(s, drive_kind(panel["src"])))()
            await self._keys(c, chat_id, mid, kb)
        elif head == "s":
            key, _, val = arg.partition(":")
            if key == "spl" and val in ("off", "on"):
                s["spl"] = val
                if val == "on":
                    s["fmt"] = "vertical"
                panel.pop("note", None)
            elif key == "fmt" and s["spl"] == "on" and val != "vertical":
                return "Split screen needs vertical. Turn split screen off first."
            elif key == "fmt" and s["lay"] == "tweet_card" and val != "vertical":
                return "Tweet Card needs vertical. Pick another layout first."
            elif key == "lay" and val == "tweet_card":
                s["lay"] = val
                s["fmt"] = "vertical"
            elif key in OPTIONS and val in OPTIONS[key][1] or key in SPLIT_OPTIONS and val in SPLIT_OPTIONS[key][1]:
                s[key] = val
            else:
                return None
            self._save()
            await self._redraw(c, chat_id, mid, panel,
                               self.split_keyboard(s) if key == "spl" or key in SPLIT_OPTIONS else None)
        elif head == "sl":
            items, err = await self._library_items(c)
            if items is None:
                return f"Could not read the library: {err}"
            if not items:
                return "The library is empty. Use Send a video or Send a link."
            await self._keys(c, chat_id, mid, self.pick_keyboard(items))
        elif head == "sp":
            items, err = await self._library_items(c)
            item = next((i for i in items or [] if i.get("id") == arg), None)
            if item is None:
                return f"Could not read the library: {err}" if err else "That video is gone from the library."
            s["src"] = {"id": arg, "name": str(item.get("name") or "video")[:64]}
            self._save()
            await self._redraw(c, chat_id, mid, panel, self.split_keyboard(s))
            return f"Picked {s['src']['name']}."
        elif head == "sw":
            kind, prompt = {
                "v": ("split_video", "Send the extra video now, as a video or a file. A bot can download "
                                     "at most 20 MB; for a bigger one use Send a link. It is saved in "
                                     "your library (see /library)."),
                "u": ("split_link", "Send the link of the extra video. The server downloads the start "
                                    "of it into your library (see /library)."),
                "o": ("split_offset", "Send the start offset in the extra video, in seconds (0 or more)."),
                "p": ("ts_part", "Send the part of the video to clip as start-end, like 2:10-7:40. "
                                 "Send from 2:10 for everything after it, or to 7:40 for everything "
                                 f"before it. At least {PART_MIN} seconds. The AI picks its clips only "
                                 "inside it. Times: 1:05, 1:02:03, 65 or 1m5s."),
                "x": ("ts_exact", "Send the exact clips as start-end ranges, like 1:05-1:40, 3:12-3:50 "
                                  "(commas or new lines between them). One clip per range, no AI "
                                  f"picking; each {CLIP_MIN_FLOOR:g} to {CLIP_MAX_CEILING:g} seconds, up to "
                                  f"{MAX_RANGES}, not overlapping. Times: 1:05, 1:02:03, 65 or 1m5s."),
                **MUSIC_PROMPTS,
            }.get(arg, (None, None))
            if kind:
                self.data["awaiting"][str(chat_id)] = {"kind": kind, "panel": str(mid)}
                self._save()
                await self._say(c, chat_id, prompt)
        elif head == "tw":
            if arg not in TC_PROMPTS or s["lay"] != "tweet_card":
                return None
            self.data["awaiting"][str(chat_id)] = {"kind": "tc_" + arg, "panel": str(mid)}
            self._save()
            await self._say(c, chat_id, TC_PROMPTS[arg])
        elif head == "tc":
            return await self._tc_action(c, chat_id, mid, panel, arg)
        elif head == "tf":
            return await self._tc_font(c, chat_id, mid, panel, arg)
        elif head == "ts":
            if arg != "c":
                return None
            s["ts"] = None
            panel.pop("note", None)
            self._save()
            await self._redraw(c, chat_id, mid, panel, self.ts_keyboard(s))
            return "Timestamps cleared."
        elif head == "ld":
            if not self._presets_of(chat_id):
                return "No presets yet. Use Save as preset first."
            await self._keys(c, chat_id, mid, self.presets_keyboard(chat_id))
        elif head == "l":
            saved = self._presets_of(chat_id).get(arg)
            if saved is None:
                return "That preset is gone."
            ts = s.get("ts")
            panel["s"] = clean_settings(saved)
            panel["s"]["ts"] = ts
            await self._check_split_src(c, panel)
            await self._check_music(c, panel)
            self._save()
            await self._redraw(c, chat_id, mid, panel)
            return f"Loaded {arg}."
        elif head == "sv":
            self.data["awaiting"][str(chat_id)] = {"kind": "name", "panel": str(mid)}
            self._save()
            await self._say(c, chat_id, f"Send a name for this preset (letters, digits, spaces, "
                                        f"up to {NAME_BYTES} characters).")
        elif head == "x":
            self._panels(chat_id).pop(str(mid), None)
            self._save()
            await self._edit(c, chat_id, mid, "Cancelled.")
        elif head in ("go", "tk") and await self._check_music(c, panel):
            self._save()
            await self._redraw(c, chat_id, mid, panel)
            return "That track is gone. Press Start to go on without music, or choose again."
        elif head in ("go", "tk") and drive_kind(panel["src"]):
            if head == "tk":
                s["tc"] = {}
            if drive_kind(panel["src"]) == "all":
                return await self._drive_save(c, chat_id, mid, panel)
            return await self._drive_ask(c, chat_id, mid, panel)
        elif head in ("go", "tk"):
            if s["spl"] == "on" and not s["src"]:
                return "Pick the extra video for the split screen first, or turn split screen off."
            if head == "tk":
                s["tc"] = {}
            self._panels(chat_id).pop(str(mid), None)
            self._save()
            await self._edit(c, chat_id, mid, self.panel_text(panel).rsplit("\n\n", 1)[0]
                             + "\n\nStarting...")
            status = await self._start(c, chat_id, panel)
            if status == 400 and (tc_payload(s) or s.get("ts")):
                panel["note"] = ("The server refused it (see the message above). Fix the timestamps or "
                                 "the other settings, then press Start again." if s.get("ts") else
                                 "The server refused the card details. Fix them, or use Skip, use defaults.")
                self._panels(chat_id)[str(mid)] = panel
                self._save()
                await self._redraw(c, chat_id, mid, panel, None if s.get("ts") else self.tc_keyboard(s))
        return None

    async def _tc_action(self, c, chat_id, mid, panel, arg):
        s = panel["s"]
        back = self.tc_keyboard(s)
        if arg in TC_CYCLES:
            sec, key, order = TC_CYCLES[arg]
            cur = (s["tc"].get(sec) or {}).get(key)
            nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
            _tc_drop(s["tc"], sec, key)
            if nxt is not None:
                _tc_put(s["tc"], sec, **{key: nxt})
            back = self.tc_style_keyboard(s) if arg != "vb" else back
        elif arg == "reset":
            s["tc"] = {}
        elif arg == "save":
            return await self._tc_save(c, s["tc"])
        else:
            return None
        panel.pop("note", None)
        self._save()
        await self._redraw(c, chat_id, mid, panel, back)
        return None
    async def _tc_font(self, c, chat_id, mid, panel, arg):
        """tf:<code> opens a role's font picker, tf:<code>:<n|d> sets it."""
        code, _, pick = arg.partition(":")
        if code not in TC_FONTS:
            return None
        s, sec = panel["s"], TC_FONTS[code][0]
        if pick:
            if pick == "d":
                family = None
            elif pick.isdigit() and int(pick) < len(card_fonts.FAMILIES):
                family = card_fonts.FAMILIES[int(pick)]
            else:
                return None
            _tc_drop(s["tc"], sec, "font")
            if family:
                _tc_put(s["tc"], sec, font={"family": family})
            panel.pop("note", None)
            self._save()
            await self._redraw(c, chat_id, mid, panel, self.tc_font_keyboard(s, code))
            return "Font set." if family else "Default font."
        await self._keys(c, chat_id, mid, self.tc_font_keyboard(s, code))
        return None
    async def _tc_save(self, c, tc):
        if not tc:
            return "Nothing changed yet."
        status, body = await self._api(c, "GET", "/api/tweet-card/profile")
        saved = body.get("config") if status == 200 and isinstance(body, dict) else None
        if not isinstance(saved, dict):
            return ("SilentShorts is not reachable" if status == 0
                    else f"Could not read your saved card: {self._detail(body)}")
        status, body = await self._api(c, "PUT", "/api/tweet-card/profile",
                                       json=card_cfg.deep_merge(saved, tc))
        if status == 200:
            return "Saved as your default card."
        return "SilentShorts is not reachable" if status == 0 else f"Not saved: {self._detail(body)}"
    async def _start(self, c, chat_id, panel):
        """The /api/process status (200 queued), or None when the file could not be fetched."""
        fields, src = form_fields(panel["s"]), panel["src"]
        if "url" in src:
            status, body = await self._api(c, "POST", "/api/process",
                                           data={"url": src["url"], "acknowledged": "true", **fields})
            await self._queued(c, chat_id, status, body, panel["s"])
            return status
        return await self._from_file(c, chat_id, src["file"], fields, panel["s"])

    # --- presets --------------------------------------------------------
    async def _answer_prompt(self, c, chat_id, waiting, text):
        if waiting.get("kind") == "title":
            return await self._set_title(c, chat_id, waiting.get("key"), text)
        if waiting.get("kind") == "when":
            return await self._typed_when(c, chat_id, waiting.get("key"), text)
        panel = self._panels(chat_id).get(waiting.get("panel") or "")
        if panel is None:
            return await self._say(c, chat_id, "That panel is gone; nothing saved.")
        if waiting.get("kind") == "mu_vol":
            volume = clean_volume(text)
            if volume is None:
                return await self._say(c, chat_id, f"The volume is a number from 1 to {bg_music.MAX_VOLUME}. "
                                                   "Press Type a number again.")
            panel["s"]["mvol"] = volume
            self._save()
            await self._redraw_music(c, chat_id, int(waiting["panel"]), panel)
            return await self._say(c, chat_id, f"Music volume set to {_num(volume)}%.")
        if str(waiting.get("kind")).startswith("tc_"):
            return await self._tc_answer(c, chat_id, waiting, panel, text)
        if str(waiting.get("kind")).startswith("ts_"):
            return await self._ts_answer(c, chat_id, waiting, panel, text)
        if waiting.get("kind") == "split_offset":
            off = parse_offset(text)
            if off is None:
                return await self._say(c, chat_id, "That is not a number of seconds (0 or more). "
                                                   "Press Type seconds again.")
            panel["s"]["off"] = off
            self._save()
            await self._redraw(c, chat_id, int(waiting["panel"]), panel, self.split_keyboard(panel["s"]))
            return await self._say(c, chat_id, f"Start offset set to {off} s.")
        name = preset_name(text)
        if not name:
            return await self._say(c, chat_id, "That name is empty once cleaned. Press Save as preset again.")
        if name in self._presets_of(chat_id):
            self.data["awaiting"][str(chat_id)] = {"kind": "overwrite", "name": name,
                                                   "s": {**copy.deepcopy(panel["s"]), "ts": None}}
            self._save()
            return await self._say(c, chat_id, f"A preset named {name} exists. Overwrite it?",
                                   [[_btn("Yes, overwrite", "ow:y"), _btn("No", "ow:n")]])
        self._presets_of(chat_id)[name] = {**copy.deepcopy(panel["s"]), "ts": None}
        self._save()
        await self._say(c, chat_id, f"Saved preset {name}.")

    async def _ts_answer(self, c, chat_id, waiting, panel, text):
        try:
            ts = parse_timestamps(text, waiting["kind"][3:])
        except ValueError as e:
            return await self._say(c, chat_id, f"{e} Nothing changed. Press Timestamps to try again.")
        old = panel["s"].get("ts")
        panel["s"]["ts"] = ts
        panel.pop("note", None)
        self._save()
        await self._redraw(c, chat_id, int(waiting["panel"]), panel, self.ts_keyboard(panel["s"]))
        extra = (" Part of video and Exact clips exclude each other, so the other one is cleared."
                 if old and old["mode"] != ts["mode"] else "")
        if ts["mode"] == "exact":
            extra += " Clips and Length are ignored."
        await self._say(c, chat_id, f"Done. {ts_line(panel['s'])}.{extra}")
    async def _tc_done(self, c, chat_id, waiting, panel, text):
        panel.pop("note", None)
        self._save()
        await self._redraw(c, chat_id, int(waiting["panel"]), panel, self.tc_keyboard(panel["s"]))
        await self._say(c, chat_id, text)
    async def _tc_answer(self, c, chat_id, waiting, panel, text):
        try:
            panel["s"]["tc"] = tc_apply(panel["s"]["tc"], waiting["kind"][3:], text)
        except ValueError as e:
            return await self._say(c, chat_id, f"{e} Nothing changed. Press the button to try again.")
        await self._tc_done(c, chat_id, waiting, panel, "Done. " + tc_line(panel["s"]) + ".")
    async def _tc_avatar(self, c, chat_id, waiting, msg):
        panel = self._waiting_panel(chat_id, waiting)
        if panel is None:
            return await self._say(c, chat_id, "That panel is gone; nothing saved.")
        text = (msg.get("text") or "").strip()
        if text.lower() == "default":
            panel["s"]["tc"] = tc_apply(panel["s"]["tc"], "av", text)
            return await self._tc_done(c, chat_id, waiting, panel, "Avatar back to the saved one.")
        photo, doc = msg.get("photo"), msg.get("document") or {}
        if isinstance(photo, list) and photo:
            pic, name, mime = photo[-1], "avatar.jpg", "image/jpeg"
        elif str(doc.get("mime_type", "")).startswith("image/"):
            pic, name, mime = doc, doc.get("file_name") or "avatar", doc["mime_type"]
        else:
            return await self._say(c, chat_id, "That is not an image. Press Avatar and send a photo "
                                               "or an image file.")
        if int(pic.get("file_size") or 0) > AVATAR_MAX:
            return await self._say(c, chat_id, "That image is over 5 MB. Send a smaller one.")
        tmp, err = await self._tg_download(c, pic)
        if tmp is None:
            return await self._say(c, chat_id, err.replace("Send a link instead.", "Try another image."))
        try:
            with open(tmp, "rb") as f:
                status, body = await self._api(c, "POST", "/api/tweet-card/avatar", timeout=60,
                                               files={"file": (name, f, mime)})
        finally:
            _unlink(tmp)
        avatar = body.get("id") if isinstance(body, dict) else None
        if status != 200 or not isinstance(avatar, str):
            reason = "SilentShorts is not reachable" if status == 0 else self._detail(body)
            return await self._say(c, chat_id, f"Could not use that image: {reason}")
        _tc_put(panel["s"]["tc"], "profile", avatar=avatar)
        await self._tc_done(c, chat_id, waiting, panel, "Avatar set.")
    async def _confirm_overwrite(self, c, chat_id, mid, yes):
        waiting = self.data["awaiting"].get(str(chat_id)) or {}
        if waiting.get("kind") != "overwrite":
            return "Nothing to confirm."
        del self.data["awaiting"][str(chat_id)]
        if yes:
            self._presets_of(chat_id)[waiting["name"]] = clean_settings(waiting["s"])
        self._save()
        await self._edit(c, chat_id, mid, f"Saved preset {waiting['name']}." if yes
                         else f"Kept the old {waiting['name']}.")
        return None

    async def _presets(self, c, chat_id, rest):
        names = sorted(self._presets_of(chat_id))
        if not names:
            return await self._say(c, chat_id, "No presets yet. Send a link and use Save as preset.")
        default = self.data["default_preset"].get(str(chat_id))
        await self._say(c, chat_id, "Presets:\n" + "\n".join(
            f"{n}{' (default)' if n == default else ''}" for n in names))

    async def _preset_delete(self, c, chat_id, rest):
        name = preset_name(rest)
        if self._presets_of(chat_id).pop(name, None) is None:
            return await self._say(c, chat_id, "No preset with that name (see /presets).")
        if self.data["default_preset"].get(str(chat_id)) == name:
            del self.data["default_preset"][str(chat_id)]
        self._save()
        await self._say(c, chat_id, f"Deleted preset {name}.")

    async def _preset_default(self, c, chat_id, rest):
        name = preset_name(rest)
        if name not in self._presets_of(chat_id):
            return await self._say(c, chat_id, "No preset with that name (see /presets).")
        self.data["default_preset"][str(chat_id)] = name
        self._save()
        await self._say(c, chat_id, f"New panels start from {name}.")

    # --- intake ---------------------------------------------------------
    async def _tg_download(self, c, doc):
        """(temp path, None) of a Telegram file (the caller deletes it), or (None, reason)."""
        info = await self._tg(c, "getFile", json={"file_id": doc.get("file_id")})
        path = (info or {}).get("file_path")
        if not path:
            return None, "Could not fetch that file from Telegram. Send a link instead."
        fd, tmp = tempfile.mkstemp(suffix=os.path.splitext(path)[1] or ".mp4")
        err = "Could not download that file. Send a link instead."
        try:
            size = 0
            with os.fdopen(fd, "wb") as out:
                async with c.stream("GET", f"{TG}/file/bot{self.token}/{path}") as r:
                    r.raise_for_status()
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > FILE_LIMIT:
                            err = "That file is over 20 MB. Send a link instead."
                            raise ValueError("over the Bot API download limit")
                        out.write(chunk)
            return tmp, None
        except Exception as e:
            log.warning("file intake failed: %s", self._safe(e))
            _unlink(tmp)
            return None, err

    async def _from_file(self, c, chat_id, doc, fields, settings):
        tmp, err = await self._tg_download(c, doc)
        if tmp is None:
            return await self._say(c, chat_id, err)
        try:
            with open(tmp, "rb") as f:
                status, body = await self._api(
                    c, "POST", "/api/process", data={"acknowledged": "true", **fields},
                    files={"file": (doc.get("file_name") or "video.mp4", f, "video/mp4")})
        finally:
            _unlink(tmp)
        await self._queued(c, chat_id, status, body, settings)
        return status

    # --- split-screen library -----------------------------------------
    async def _library_add(self, c, doc, name):
        """(library item, None) for a Telegram video added through the API, or (None, reason)."""
        tmp, err = await self._tg_download(c, doc)
        if tmp is None:
            return None, err
        ext = os.path.splitext(doc.get("file_name") or tmp)[1].lower() or ".mp4"
        try:
            with open(tmp, "rb") as f:
                status, body = await self._api(
                    c, "POST", "/api/slot-uploads", data={"name": name}, timeout=600,
                    files={"file": (f"telegram{ext}", f, "video/mp4")})
        finally:
            _unlink(tmp)
        if status == 200 and isinstance(body.get("id"), str):
            return body, None
        return None, "SilentShorts is not reachable" if status == 0 else self._detail(body)

    async def _save_video(self, c, chat_id, doc, rest):
        name = preset_name(rest)
        if not name:
            return await self._say(c, chat_id, "Add a name: send the video with the caption /save <name>.")
        item, err = await self._library_add(c, doc, name)
        await self._say(c, chat_id, f"Saved {item['name']} in the library." if item
                        else f"Could not save it: {err}")

    def _waiting_panel(self, chat_id, waiting):
        return self._panels(chat_id).get(waiting.get("panel") or "")

    async def _split_video(self, c, chat_id, waiting, doc):
        if self._waiting_panel(chat_id, waiting) is None:
            return await self._say(c, chat_id, "That panel is gone. Send the link again.")
        if int(doc.get("file_size") or 0) > FILE_LIMIT:
            return await self._say(c, chat_id, "That file is over 20 MB, the most a bot can download. "
                                               "Use Send a link instead.")
        stem = os.path.splitext(doc.get("file_name") or "")[0]
        item, err = await self._library_add(c, doc, preset_name(stem) or "telegram video")
        if item is None:
            return await self._say(c, chat_id, f"Could not use that video: {err}")
        await self._use_src(c, chat_id, waiting["panel"], item)

    async def _split_link(self, c, chat_id, waiting, url):
        if self._waiting_panel(chat_id, waiting) is None:
            return await self._say(c, chat_id, "That panel is gone. Send the link again.")
        await self._say(c, chat_id, "Downloading the extra video on the server...")
        self._spawn(self._split_link_task(chat_id, waiting["panel"], url))

    async def _split_link_task(self, chat_id, mid, url):
        # The bot never fetches the link: the API downloads it under its own guards.
        async with self.client_factory() as c:
            status, body = await self._api(c, "POST", "/api/slot-uploads", data={"url": url},
                                           timeout=1800)
            if status != 200 or not isinstance(body.get("id"), str):
                reason = "SilentShorts is not reachable" if status == 0 else self._detail(body)
                return await self._say(c, chat_id, f"Could not use that link: {reason}")
            await self._use_src(c, chat_id, mid, body)

    async def _use_src(self, c, chat_id, mid, item):
        name = str(item.get("name") or "video")[:64]
        panel = self._panels(chat_id).get(str(mid))
        if panel is None:
            return await self._say(c, chat_id, f"Saved {name} in the library, but that panel is gone.")
        panel["s"]["src"] = {"id": item["id"], "name": name}
        self._save()
        await self._redraw(c, chat_id, int(mid), panel, self.split_keyboard(panel["s"]))
        await self._say(c, chat_id, f"Extra video ready: {name} (saved in /library).")

    async def _library_view(self, c):
        items, err = await self._library_items(c)
        if items is None:
            return f"Could not read the library: {err}", None
        if not items:
            return ("The library is empty. Send a video with the caption /save <name>, or put "
                    "videos in the server's import folder."), None
        lines = [f"{n + 1}. {i.get('name') or 'video'} ({float(i.get('duration') or 0):.0f} s)"
                 for n, i in enumerate(items)]
        return "Library (tap 🗑 to delete):\n" + "\n".join(lines), self.library_keyboard(items)

    async def _library(self, c, chat_id, rest):
        status, body = await self._api(c, "POST", "/api/slot-uploads/import", timeout=600)
        note = ""
        if status == 200:
            if body.get("imported"):
                note += "Imported from the folder: " + ", ".join(map(str, body["imported"])) + "\n"
            if body.get("skipped"):
                note += "Left in the folder (not a usable video): " + ", ".join(map(str, body["skipped"])) + "\n"
        text, markup = await self._library_view(c)
        await self._say(c, chat_id, (note + "\n" if note else "") + text, markup)

    async def _library_delete(self, c, chat_id, mid, item_id):
        if not _ID_RE.match(item_id):
            return None
        status, body = await self._api(c, "DELETE", f"/api/slot-uploads/{item_id}")
        text, markup = await self._library_view(c)
        await self._edit(c, chat_id, mid, text, markup)
        if status == 200:
            return "Deleted."
        return "Already gone." if status == 404 else f"Could not delete: {self._detail(body)}"

    # --- background music -----------------------------------------------
    # A panel with "clip": "<job>:<i>" holds the choice for one finished clip; its
    # buttons are the same as a job panel's Music menu.
    async def _music_items(self, c):
        """(items, None) from the API, or (None, reason)."""
        status, body = await self._api(c, "GET", "/api/music")
        if status != 200:
            return None, "SilentShorts is not reachable" if status == 0 else self._detail(body)
        return [i for i in body.get("items") or [] if isinstance(i, dict)], None

    async def _import_music(self, c):
        """Import the server's music folder, then (items, note) or (None, reason)."""
        status, body = await self._api(c, "POST", "/api/music/import", timeout=600)
        note = ""
        if status == 200:
            if body.get("imported"):
                note += "Imported from the folder: " + ", ".join(map(str, body["imported"])) + "\n"
            if body.get("skipped"):
                note += "Left in the folder (not usable): " + ", ".join(map(str, body["skipped"])) + "\n"
        items, err = await self._music_items(c)
        return (items, note) if items is not None else (None, err)

    @staticmethod
    def clip_music_text(panel) -> str:
        return (f"{panel['head']}\n\nMusic: {music_label(panel['s'])}\n\n"
                "Pick a track and a volume, then press ✅ Send updated clip.")

    async def _redraw_music(self, c, chat_id, mid, panel):
        """The panel with its Music menu open."""
        items, _err = await self._music_items(c)
        if "clip" in panel:
            text = self.clip_music_text(panel)
            last = [_btn("✅ Send updated clip", "go"), _btn("✖️ Cancel", "x")]
        else:
            text, last = self.panel_text(panel), [_btn("« Back", "m:")]
        await self._edit(c, chat_id, mid, text, self.music_keyboard(panel["s"], items or [], last))

    async def _music_pick(self, c, chat_id, mid, panel, arg):
        s = panel["s"]
        if arg == "off":
            s["music"] = None
            said = "Music off."
        else:
            items, err = await self._music_items(c)
            item = next((i for i in items or [] if i.get("id") == arg and _ID_RE.match(arg)), None)
            if item is None:
                return f"Could not read the music: {err}" if err else "That track is gone from the library."
            s["music"] = {"id": arg, "name": str(item.get("name") or "track")[:64]}
            said = f"Picked {s['music']['name']}."
        panel.pop("note", None)
        self._save()
        await self._redraw_music(c, chat_id, mid, panel)
        return said

    async def _music_add(self, c, chat_id, waiting, url=None, found=None):
        """Take a link or a Telegram file into the library; the slow part runs in the background."""
        mid = waiting.get("panel")
        if mid and self._panels(chat_id).get(mid) is None:
            return await self._say(c, chat_id, "That panel is gone. Open the Music menu again.")
        if not url and int(found[0].get("file_size") or 0) > FILE_LIMIT:
            return await self._say(c, chat_id, "That file is over 20 MB, the most a bot can download. Send "
                                               "a link instead, or add it in the web app.")
        await self._say(c, chat_id, "Adding the music. This can take a minute...")
        self._spawn(self._music_add_task(chat_id, mid, url, found))

    async def _upload_track(self, c, found):
        doc, name = found
        tmp, err = await self._tg_download(c, doc)
        if tmp is None:
            return 400, {"detail": err}
        ext = os.path.splitext(doc.get("file_name") or "")[1].lower()
        ext = ext if ext in MUSIC_EXT else os.path.splitext(tmp)[1].lower()
        try:
            with open(tmp, "rb") as f:
                return await self._api(c, "POST", "/api/music", data={"name": name}, timeout=600,
                                       files={"file": (f"telegram{ext}", f, "application/octet-stream")})
        finally:
            _unlink(tmp)

    async def _music_add_task(self, chat_id, mid, url, found):
        async with self.client_factory() as c:
            # The bot never fetches a link: the API downloads it under its own guards.
            status, body = (await self._api(c, "POST", "/api/music", data={"url": url}, timeout=1800)
                            if url else await self._upload_track(c, found))
            if status != 200 or not _ID_RE.match(str(body.get("id"))):
                reason = "SilentShorts is not reachable" if status == 0 else self._detail(body)
                return await self._say(c, chat_id, f"Could not add that music: {self._safe(reason)[:300]}")
            name = str(body.get("name") or "track")[:64]
            panel = self._panels(chat_id).get(mid) if mid else None
            if panel is None:
                await self._say(c, chat_id, f"Music added: {name}." +
                                (" That panel is gone; it is saved in /music." if mid else ""))
                if not mid:
                    await self._say(c, chat_id, *await self._music_view(c))
                return
            panel["s"]["music"] = {"id": body["id"], "name": name}
            panel.pop("note", None)
            self._save()
            await self._redraw_music(c, chat_id, int(mid), panel)
            await self._say(c, chat_id, f"Music added and chosen: {name} (saved in /music).")

    # /music: the library. callback_data "md:<id>" asks, "my:<id>" deletes, "mn:" keeps,
    # "ma:ml" / "ma:mf" add by link or file.
    async def _music_view(self, c):
        items, err = await self._music_items(c)
        add = [_btn("🔗 Send a link", "ma:ml"), _btn("📤 Send a file", "ma:mf")]
        if items is None:
            return f"Could not read the music: {err}", None
        if not items:
            return f"No music yet. Add a track by link or file.\n\n{COPYRIGHT}", [add]
        lines = [f"{n + 1}. {i.get('name') or 'track'} ({fmt_duration(i.get('duration') or 0)})"
                 for n, i in enumerate(items)]
        rows = [[_btn(f"🗑 {str(i.get('name') or 'track')[:40]}", f"md:{i['id']}")] for i in items
                if _ID_RE.match(str(i.get("id")))]
        return ("Music (tap 🗑 to delete):\n" + "\n".join(lines) + "\n\nPick a track in a panel's Music row "
                f"or with 🎵 Music under a clip.\n{COPYRIGHT}"), rows + [add]

    async def _music_cmd(self, c, chat_id, rest):
        words = rest.split()
        if not words:
            items, note = await self._import_music(c)
            text, markup = await self._music_view(c)
            return await self._say(c, chat_id, (note + "\n" if items is not None and note else "") + text,
                                   markup)
        if len(words) not in (2, 3):
            return await self._say(c, chat_id, MUSIC_USAGE)
        job_id = self._resolve(chat_id, words[0])
        if not job_id:
            return await self._say(c, chat_id, "No such job. Use the short id from its Queued message.")
        clip = None
        if len(words) == 3:
            if not (words[1].isdecimal() and 0 < int(words[1]) < 1000):
                return await self._say(c, chat_id, MUSIC_USAGE)
            clip = int(words[1]) - 1
        volume = None
        if words[-1].lower() != "off":
            volume = clean_volume(words[-1])
            if volume is None:
                return await self._say(c, chat_id, f"The music volume is a percentage from 1 to "
                                                   f"{bg_music.MAX_VOLUME}, or off.")
        await self._say(c, chat_id, f"🎵 Working on job {job_id[:8]}…")
        self._spawn(self._music_job_task(chat_id, job_id, clip, volume))

    async def _music_library_action(self, c, chat_id, mid, head, arg):
        if head == "ma":
            if arg not in ("ml", "mf"):
                return None
            kind, prompt = MUSIC_PROMPTS[arg]
            self.data["awaiting"][str(chat_id)] = {"kind": kind}
            self._save()
            await self._say(c, chat_id, prompt)
            return None
        if head == "mn":
            await self._edit(c, chat_id, mid, *await self._music_view(c))
            return "Kept."
        if not _ID_RE.match(arg):
            return None
        if head == "md":
            await self._keys(c, chat_id, mid, [[_btn("Yes, delete", f"my:{arg}"), _btn("No", "mn:")]])
            return "Delete this track?"
        status, body = await self._api(c, "DELETE", f"/api/music/{arg}")
        await self._edit(c, chat_id, mid, *await self._music_view(c))
        if status == 200:
            return "Deleted. Clips that have it keep it."
        return "Already gone." if status == 404 else f"Could not delete: {self._detail(body)}"

    async def _job_clips(self, c, job_id):
        """(clips, None) of a finished job, or (None, why)."""
        status, body = await self._api(c, "GET", f"/api/status/{job_id}")
        if status != 200:
            return None, "SilentShorts is not reachable" if status == 0 else self._detail(body)
        if body.get("status") != "completed":
            return None, f"Job {job_id[:8]} is not finished."
        return (body.get("result") or {}).get("clips") or [], None

    async def _post_music(self, c, job_id, i, fields):
        """(new video_url, None) from /api/clip/music, or (None, why)."""
        status, body = await self._api(c, "POST", "/api/clip/music", timeout=1800,
                                       json={"job_id": job_id, "clip_index": i, **fields})
        new = body.get("new_video_url") if status == 200 else None
        if isinstance(new, str) and new.startswith("/videos/"):
            return new, None
        reason = (self._detail(body) if 400 <= status < 500 else
                  "SilentShorts is not reachable" if status == 0 else "the render failed")
        return None, self._safe(reason)[:200]

    async def _fresh_clip(self, c, job_id, i, clip, new):
        """The clip as /api/status now lists it (with its signed download_url)."""
        status, body = await self._api(c, "GET", f"/api/status/{job_id}")
        fresh = ((body.get("result") or {}).get("clips") or []) if status == 200 else []
        if i < len(fresh) and isinstance(fresh[i], dict) and fresh[i].get("video_url") == new:
            return fresh[i]
        return {**clip, "video_url": new, "download_url": None}

    async def _resend_clip(self, c, chat_id, job_id, i, clip):
        """A new message for a clip; its record (title, schedule, upload state) stays."""
        rec = self.data["clips"].get(f"{job_id}:{i}")
        if rec is None:
            return await self._deliver(c, chat_id, i, clip, job_id)
        rec.update(explain(clip))
        rec["link"] = None
        markup = self.clip_keyboard(job_id, i, rec)
        mid = await self._send_file(c, chat_id, clip, self.clip_text(rec), markup) if self.send_files else None
        rec["kind"] = "caption"
        if mid is None:
            rec["link"], rec["kind"] = self._link(clip), "text"
            mid = await self._say(c, chat_id, self.clip_text(rec), markup)
        if mid is not None:
            rec["msg"] = mid
        self._save()

    async def _music_job_task(self, chat_id, job_id, only, volume):
        """/music <job> [clip] <percent|off>: ``volume`` None removes the music."""
        async with self.client_factory() as c:
            clips, why = await self._job_clips(c, job_id)
            if clips is None:
                return await self._say(c, chat_id, why)
            if only is not None and only >= len(clips):
                return await self._say(c, chat_id, f"Job {job_id[:8]} has {len(clips)} clips.")
            raw = self.data["job_settings"].get(job_id)
            track = clean_settings(raw)["music"]
            if only is None and raw is not None:   # later /cut clips follow; "off" keeps the track for later
                raw["music_off"] = volume is None
                if volume is not None:
                    raw["mvol"] = volume
                self._save()
            done, problems = 0, []
            for i in range(len(clips)) if only is None else [only]:
                has = clips[i].get("music")
                if volume is None:
                    if not has:
                        continue
                    fields = {}
                elif has:
                    fields = {"volume": volume}
                elif track:
                    fields = {"music_id": track["id"], "volume": volume}
                else:
                    problems.append(f"Clip {i + 1} has no music yet: choose a track with its 🎵 Music button.")
                    continue
                new, why = await self._post_music(c, job_id, i, fields)
                if new is None:
                    problems.append(f"Clip {i + 1}: {why}")
                    continue
                done += 1
                # Clips still behind "Show more" are sent in their new version when asked for.
                sent = f"{job_id}:{i}" in self.data["clips"]
                if not sent and only is None:
                    continue
                fresh = await self._fresh_clip(c, job_id, i, clips[i], new)
                if sent:
                    await self._resend_clip(c, chat_id, job_id, i, fresh)
                else:   # its first delivery: split screen still has to be applied
                    await self._send_clip(c, chat_id, job_id, i, fresh, clean_settings(raw))
            count = f"{done} clip{'' if done == 1 else 's'} of job {job_id[:8]}"
            if done:
                said = (f"Music removed from {count}." if volume is None
                        else f"Music at {_num(volume)}% on {count}.")
            else:
                said = "" if problems else "There is no music to remove."
            await self._say(c, chat_id, "\n".join(line for line in (said, *problems) if line))

    async def _clip_music_open(self, c, chat_id, key):
        """🎵 Music under a clip: a message of its own with the track and volume choice."""
        rec = self.data["clips"].get(key)
        if rec is None or rec.get("chat") != chat_id:
            return "I do not know that clip any more."
        if rec.get("state") in ("uploading", "uploaded"):
            return "That clip is already on its way to YouTube."
        job_id, i = key.rsplit(":", 1)[0], rec["i"]
        clips, why = await self._job_clips(c, job_id)
        if clips is None or i >= len(clips):
            return why or "That clip is not on the server any more."
        items, note = await self._import_music(c)
        if items is None:
            return f"Could not read the music: {note}"
        has = clips[i].get("music")
        s = clean_settings({"music": has, "mvol": (has or {}).get("volume")
                            or clean_settings(self.data["job_settings"].get(job_id))["mvol"]})
        panel = {"clip": key, "s": {"music": s["music"], "mvol": s["mvol"]},
                 "head": f"Music for clip {i + 1}: {rec['title']}\nNow: {music_label(s)}"}
        mid = await self._say(c, chat_id, self.clip_music_text(panel), self.music_keyboard(
            s, items, [_btn("✅ Send updated clip", "go"), _btn("✖️ Cancel", "x")]))
        if mid is not None:
            self._keep_panel(chat_id, mid, panel)
        return None

    async def _clip_music_apply(self, c, chat_id, mid, panel):
        rec = self.data["clips"].get(panel["clip"])
        if rec is None:
            return "I do not know that clip any more."
        if rec.get("state") in ("uploading", "uploaded"):
            return "That clip is already on its way to YouTube."
        self._panels(chat_id).pop(str(mid), None)
        self._save()
        await self._edit(c, chat_id, mid, f"{panel['head'].splitlines()[0]}\n⏳ Working on it...")
        self._spawn(self._clip_music_task(chat_id, mid, panel))
        return None

    async def _clip_music_task(self, chat_id, mid, panel):
        job_id, i = panel["clip"].rsplit(":", 1)
        i, track, volume = int(i), panel["s"]["music"], panel["s"]["mvol"]
        head = panel["head"].splitlines()[0]
        async with self.client_factory() as c:
            clips, why = await self._job_clips(c, job_id)
            new = None
            if clips is not None and i < len(clips):
                has = clips[i].get("music")
                if not track and not has:
                    return await self._edit(c, chat_id, mid, f"{head}\nThis clip has no music.")
                # The same track by volume alone: the job has its own copy, the library may not.
                fields = ({} if not track else {"volume": volume} if has and has.get("id") == track["id"]
                          else {"music_id": track["id"], "volume": volume})
                new, why = await self._post_music(c, job_id, i, fields)
            if new is None:
                return await self._edit(c, chat_id, mid, f"{head}\nCould not change the music: "
                                                         f"{why or 'that clip is gone'}")
            await self._resend_clip(c, chat_id, job_id, i, await self._fresh_clip(c, job_id, i, clips[i], new))
            await self._edit(c, chat_id, mid, f"{head}\n✅ Music: {music_label(panel['s'])}")

    async def checked_music(self, c, options) -> dict:
        """Drive videos start by themselves: a deleted track must not fail them, so the video
        is made without music and the chats are told."""
        if not options.get("music_id"):
            return options
        items, _err = await self._music_items(c)
        if items is None or options["music_id"] in {i.get("id") for i in items}:
            return options
        saved = self.data["queue"].get("drive_settings")
        if isinstance(saved, dict) and (saved.get("music") or {}).get("id") == options["music_id"]:
            saved["music"] = None
            self._save()
        await self.notify("The music chosen for Google Drive videos is no longer in the library, so this "
                          "video is made without it. Choose again with /drive.")
        return {k: v for k, v in options.items() if k not in ("music_id", "music_volume")}

    async def _queued(self, c, chat_id, status, body, settings):
        job_id = body.get("job_id") if isinstance(body, dict) else None
        if status != 200 or not job_id:
            reason = "SilentShorts is not reachable" if status == 0 else self._detail(body)
            return await self._say(c, chat_id, f"Could not queue it: {reason}")
        self.data["job_settings"][job_id] = {**settings, "queued_at": self.now().timestamp()}
        self._remember(chat_id, job_id)
        mid = await self._say(c, chat_id, f"Queued job {job_id[:8]}", self.cancel_keyboard(job_id))
        self.data["job_settings"][job_id]["msg"] = mid   # a reply to it names the job (/cut)
        self._save()
        self._spawn(self.track(chat_id, job_id, mid))

    # --- progress and delivery -----------------------------------------
    async def track(self, chat_id, job_id, msg_id, is_active: Callable[[], bool] = lambda: True):
        """Poll the job; edit ONE message with its stages and their durations (on a
        stage change, and at most once a minute while one runs); deliver on completion."""
        interval, key, short = 15.0, ("queued", 0), job_id[:8]
        queued_at = (self.data["job_settings"].get(job_id) or {}).get("queued_at")
        seen, last_text, last_edit = {}, None, self.now().timestamp()   # seen: stage -> first poll time
        async with self.client_factory() as c:
            for _ in range(2000):
                if not is_active():
                    return
                await self.sleep(interval)
                status, body = await self._api(c, "GET", f"/api/status/{job_id}")
                if status == 404:
                    return await self._edit(c, chat_id, msg_id, f"Job {short} is gone.")
                st = body.get("status") if status == 200 and isinstance(body, dict) else None
                if st is None:
                    interval = min(60.0, interval * 1.5)
                    continue
                now, logs = self.now().timestamp(), body.get("logs") or []
                cur = stage_starts(st, logs)[0]
                seen.setdefault(cur, now)
                text = stage_text(self._head(short, st, cur, body), st, logs,
                                  body.get("log_times"), now, queued_at, seen, body.get("download"))
                loading = st == "processing" and any(not d.get("done") for d in downloads(body.get("download")))
                moved = (st, cur) != key
                key, interval = (st, cur), 15.0 if moved else min(60.0, interval * 1.5)
                if st in ("queued", "processing"):
                    # Telegram refuses an edit that changes nothing.
                    if loading:
                        interval = 10.0   # a download changes faster than the other stages
                    if text != last_text and (moved or now - last_edit >= (10 if loading else 60)):
                        msg_id = await self._edit(c, chat_id, msg_id, text, self.cancel_keyboard(job_id))
                        last_text, last_edit = text, now
                    continue
                if st == "cancelled":
                    return await self._edit(c, chat_id, msg_id, text)
                if st == "completed":
                    clips = (body.get("result") or {}).get("clips") or []
                    await self._edit(c, chat_id, msg_id, text)
                    s = clean_settings(self.data["job_settings"].get(job_id))
                    order = best_first(clips)
                    for i in order[:self.top_clips]:
                        await self._send_clip(c, chat_id, job_id, i, clips[i], s)
                    more = len(order) - self.top_clips
                    if more > 0:
                        mid = await self._say(c, chat_id, f"{more} more clip{'s' if more > 1 else ''} — ⏬ Show more",
                                              [[_btn("⏬ Show more", f"sm:{job_id}")]])
                        self.data["job_settings"].setdefault(job_id, {})["more"] = mid
                        self._save()
                    return
                if st == "failed":
                    return await self._edit(c, chat_id, msg_id, text)

    @classmethod
    def _head(cls, short, st, cur, body) -> str:
        if st == "completed":
            return f"Job {short}: done, {len((body.get('result') or {}).get('clips') or [])} clips"
        if st == "failed":
            return cls._failure(short, body)
        if st == "cancelled":
            return f"Job {short}: cancelled"
        if st == "processing" and downloading(body.get("download"), body.get("logs") or []):
            return f"Job {short}: downloading"
        return f"Job {short}: " + ("processing" if st == "processing" and cur == 0
                                   else STAGE_LABELS[cur].lower())

    @staticmethod
    def _failure(short, body) -> str:
        # Self-host logs are raw: only a last line without a path is shown.
        logs = body.get("logs") or []
        last = str(logs[-1]).strip() if logs else ""
        if last and "/" not in last and "\\" not in last:
            return f"Job {short} failed: {last[:300]}"
        return f"Job {short} failed. Open the dashboard for details."

    def _link(self, clip) -> Optional[str]:
        """The signed download_url as served, else public base + the self-host path."""
        dl = clip.get("download_url")
        if isinstance(dl, str) and dl.startswith("http"):
            return dl
        if self.public_url:
            rel = dl if isinstance(dl, str) and dl.startswith("/") else clip.get("video_url")
            if isinstance(rel, str) and rel.startswith("/"):
                return self.public_url + rel
        return None

    async def _send_clip(self, c, chat_id, job_id, i, clip, s, note=None):
        """Deliver clip ``i``, split-screened first when the job's settings ask."""
        if s["spl"] == "on" and s["src"]:
            clip, failed = await self._apply_split(c, job_id, i, clip, s)
            note = "\n".join(n for n in (note, failed) if n) or None
        await self._deliver(c, chat_id, i, clip, job_id, note)

    async def _apply_split(self, c, job_id, i, clip, s):
        """(clip to deliver, note): the split clip as /api/status now lists it,
        or the plain one with a short note (4xx detail only: a 500 may carry paths)."""
        status, body = await self._api(c, "POST", "/api/clip/split", json=split_body(job_id, i, s),
                                       timeout=1800)
        new = body.get("new_video_url") if status == 200 else None
        if isinstance(new, str) and new.startswith("/videos/"):
            return await self._fresh_clip(c, job_id, i, clip, new), None
        reason = (self._detail(body) if 400 <= status < 500 else
                  "SilentShorts is not reachable" if status == 0 else "the render failed")
        return clip, f"Split screen failed ({self._safe(reason)[:150]}), so this is the plain clip."

    async def _deliver(self, c, chat_id, i, clip, job_id=None, note=None):
        title = clip.get("video_title_for_youtube_short") or f"Clip {i + 1}"
        rec = {"chat": chat_id, "i": i, "title": title[:TITLE_CHARS], "link": None, "state": ""}
        rec.update(explain(clip))
        if note:
            rec["note"] = note
        markup = self.clip_keyboard(job_id, i, rec) if job_id else None
        mid = None
        if self.send_files:
            mid = await self._send_file(c, chat_id, clip, self.clip_text(rec), markup)
            rec["kind"] = "caption"
        if mid is None:
            rec["link"], rec["kind"] = self._link(clip), "text"
            body = self.clip_text(rec) if rec["link"] else (
                f"{i + 1}. {title}\n(could not send the file; it is in the dashboard)"
                + (f"\n{note}" if note else ""))
            mid = await self._say(c, chat_id, body, markup)
        if job_id and mid is not None:
            rec["msg"] = mid
            self.data["clips"][f"{job_id}:{i}"] = rec
            self._save()

    async def _fetch_clip(self, c, clip):
        """(bytes, file name) of a clip from the loopback API, or None."""
        ref = clip.get("download_url") or clip.get("video_url")
        if not isinstance(ref, str):
            return None
        parts = urlsplit(ref)  # keep path+query (the signature covers them); host is loopback
        url = self.api + parts.path + (f"?{parts.query}" if parts.query else "")
        data = bytearray()
        try:
            async with c.stream("GET", url) as r:
                if r.status_code != 200:
                    return None
                async for chunk in r.aiter_bytes():
                    data += chunk
                    if len(data) > SEND_LIMIT:
                        return None
        except Exception as e:
            log.warning("clip download failed: %s", self._safe(e))
            return None
        return bytes(data), os.path.basename(parts.path) or "clip.mp4"

    async def _send_file(self, c, chat_id, clip, caption, markup=None):
        """message_id of the sent video/document, or None."""
        got = await self._fetch_clip(c, clip)
        if got is None:
            return None
        data, name = got
        form = {"chat_id": str(chat_id), "caption": caption[:CAPTION_CHARS]}
        if markup:
            form["reply_markup"] = json.dumps({"inline_keyboard": markup})
        for method, field in (("sendVideo", "video"), ("sendDocument", "document")):
            r = await self._tg(c, method, data=form, files={field: (name, data, "video/mp4")})
            if r is not None:
                return r.get("message_id") if isinstance(r, dict) else None
        return None

    # --- approval and upload (n8n) -------------------------------------
    def _local(self, when) -> str:
        """A UTC datetime (or its ISO text) as local time with the weekday."""
        if isinstance(when, str):
            when = datetime.fromisoformat(when)
        zone, used = _zone(self.tz)
        return when.astimezone(zone).strftime("%a %d %b %Y %H:%M ") + used

    def clip_text(self, rec) -> str:
        head = f"{rec['i'] + 1}. {rec['title']}"
        out = ""
        if rec.get("note"):
            out += f"\n{rec['note']}"
        if rec.get("link"):
            out += f"\n{rec['link']}"
        if rec.get("late"):
            out += f"\n{rec['late']}"
        st = rec.get("state")
        if st == "scheduled":
            out += f"\n🗓 Scheduled for {self._local(rec['at'])}"
        elif st == "uploading":
            out += "\n⏳ Uploading…"
        elif st == "uploaded":
            drive = f" (Drive: {rec['drive_link']})" if rec.get("drive_link") else ""
            out += f"\n✅ On YouTube: {rec.get('youtube_url') or '?'}{drive}"
            if rec.get("forced_private"):
                out += (f"\n🔒 YouTube kept it private although {rec.get('requested_privacy') or 'public'} "
                        "was requested.")
        elif st == "skipped":
            out += "\n⏭ Skipped"
        elif st == "failed":
            out += f"\nUpload failed: {rec.get('error') or 'unknown error'}"
        why = (f"\nWhy: {rec['why']}" if rec.get("why") else "") + (
            f"\nConfidence: {'●' * rec['conf']}{'○' * (5 - rec['conf'])}" if rec.get("conf") else "")
        # A caption holds 1024 characters: the reason gives way before the state does.
        return head + why + out if len(head + why + out) <= CAPTION_CHARS else head + out

    def clip_keyboard(self, job_id, i, rec):
        if rec.get("state") in ("uploading", "uploaded", "skipped"):
            return []
        k = f"{job_id}:{i}"
        music = [_btn("🎵 Music", f"mc:{k}")]
        # Without somewhere to upload to there is nothing to approve: music only.
        if not self.uploads_enabled:
            return [music]
        if rec.get("state") == "scheduled":
            return [[_btn("❌ Cancel schedule", f"qc:{k}"), _btn("⏫ Upload now", f"u:{k}")],
                    [_btn("✏️ Edit title", f"t:{k}")], music]
        return [[_btn("✅ Upload to YouTube", f"u:{k}"), _btn("⏭ Skip", f"k:{k}")],
                [_btn("✏️ Edit title", f"t:{k}"), _btn("🗓 Schedule upload", f"q:{k}")], music]

    def quick_choices(self, now, make):
        """One button per quick time that is still ahead ("today 20:00" drops out
        after 20:00); ``make(code)`` gives its callback_data."""
        return [[_btn(label, make(code))] for code, (label, _, _) in QUICK.items()
                if quick_time(code, now, self.tz) > now]
    def schedule_keyboard(self, key, now, back=None):
        # callback_data "qa:<code>:<key>"
        return self.quick_choices(now, lambda code: f"qa:{code}:{key}") + [
            [_btn("⌨️ Type date/time", f"qt:{key}")], [_btn("« Back", back or f"qb:{key}")]]

    async def _show_clip(self, c, key, rec):
        if rec.get("msg") is None:   # a Drive clip has no Telegram message
            return
        job_id = key.rsplit(":", 1)[0]
        markup = {"inline_keyboard": self.clip_keyboard(job_id, rec["i"], rec)}
        if rec.get("kind") == "caption":
            await self._tg(c, "editMessageCaption", json={
                "chat_id": rec["chat"], "message_id": rec["msg"],
                "caption": self.clip_text(rec)[:CAPTION_CHARS], "reply_markup": markup})
        else:
            await self._tg(c, "editMessageText", json={
                "chat_id": rec["chat"], "message_id": rec["msg"],
                "text": self.clip_text(rec)[:4000], "reply_markup": markup})

    async def _clip_action(self, c, chat_id, mid, head, arg):
        # "qa" and "qy" carry "<choice or epoch>:<job id>:<index>", the others the key alone.
        extra, key = arg.partition(":")[::2] if head in ("qa", "qy") else ("", arg)
        rec = self.data["clips"].get(key)
        if rec is None or rec.get("chat") not in (None, chat_id):
            return "I do not know that clip any more."
        if rec.get("state") == "uploaded":
            return f"Already uploaded: {rec.get('youtube_url') or ''}".strip()
        if rec.get("state") == "uploading":
            return "Already uploading, wait for it."
        if head.startswith("q"):
            return await self._schedule_action(c, chat_id, mid, head, extra, key, rec)
        if head == "k":
            try:
                pq.move(rec, "skip")
            except pq.BadTransition as e:
                return str(e)
            rec.pop("at", None)
        elif head == "t":
            self.data["awaiting"][str(chat_id)] = {"kind": "title", "key": key}
            self._save()
            await self._say(c, chat_id, f"Send the new title for clip {rec['i'] + 1} "
                                        f"(up to {TITLE_CHARS} characters).")
            return None
        else:
            if not self.uploads_enabled:
                return "Upload is off on this server."
            if (why := self.begin_upload(key)):   # also "⏫ Upload now" on a scheduled clip
                return why
        self._save()
        await self._show_clip(c, key, rec)
        return "Uploading…" if head == "u" else "Skipped."

    # --- scheduled YouTube uploads ------------------------------------
    # One state per clip: "" -> scheduled -> uploading -> uploaded | failed. The
    # scheduler sends the same n8n request as the button (_upload), at rec["at"].
    async def _schedule_action(self, c, chat_id, mid, head, extra, key, rec):
        if not self.uploads_enabled:
            return "Upload is off on this server."
        if head == "q":
            if rec.get("state") == "scheduled":
                return "Already scheduled. Cancel the schedule first."
            await self._keys(c, chat_id, mid, self.schedule_keyboard(key, self.now()))
        elif head == "qb":
            await self._show_clip(c, key, rec)
        elif head == "qt":
            self.data["awaiting"][str(chat_id)] = {"kind": "when", "key": key}
            self._save()
            await self._say(c, chat_id, f"Send the upload time for clip {rec['i'] + 1} as "
                                        f"YYYY-MM-DD HH:MM ({_zone(self.tz)[1]}).")
        elif head == "qa":
            when = quick_time(extra, self.now(), self.tz)
            if when is None:
                return None
            await self._show_clip(c, key, rec)   # the menu goes back to the normal buttons
            return await self._ask_schedule(c, chat_id, key, rec, when)
        elif head == "qn":
            await self._edit(c, chat_id, mid, "Not scheduled.")
            return "Not scheduled."
        elif head == "qy":
            try:
                when = datetime.fromtimestamp(int(extra), timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
            if (err := check_when(when, self.now())):
                await self._edit(c, chat_id, mid, f"Not scheduled: {err}")
                return err
            try:
                await pq.patch(key, {"action": "schedule", "publish_at": when.isoformat()}, self)
            except pq.QueueError as e:
                await self._edit(c, chat_id, mid, f"Not scheduled: {e}")
                return str(e)
            warn = ("\n⚠️ Could not protect the file from cleanup; it may be deleted after 24 h."
                    if key in self.keep_failed else "")
            await self._edit(c, chat_id, mid,
                             f"🗓 Scheduled clip {rec['i'] + 1} for {self._local(when)}.{warn}")
            return "Scheduled."
        elif head in ("qc", "qx"):
            if rec.get("state") != "scheduled":
                return "That clip is not scheduled."
            rec["state"] = ""
            rec.pop("at", None)
            rec.pop("channel", None)
            rec.pop("late", None)
            self._save()
            await self._show_clip(c, key, rec)
            await self._let_go(c, key, rec)
            if head == "qx":   # pressed in the /scheduled list: redraw it
                text, markup = await self._scheduled_view(c, chat_id)
                await self._edit(c, chat_id, mid, text, markup)
            return "Schedule cancelled."
        return None

    @staticmethod
    def _keep_path(key, rec):
        return f"/api/jobs/{key.rsplit(':', 1)[0]}/clips/{rec['i']}/keep"

    async def _keep(self, c, key, rec, when):
        """Protect a scheduled clip's file from cleanup for a day past ``when``."""
        status, _ = await self._api(c, "POST", self._keep_path(key, rec),
                                    json={"until": (when + timedelta(days=1)).isoformat()})
        return status

    async def _unkeep(self, c, key, rec):
        """Drop the cleanup protection a schedule set (best effort)."""
        if rec.pop("keep", None):
            self._save()
            await self._api(c, "DELETE", self._keep_path(key, rec))

    async def _ask_schedule(self, c, chat_id, key, rec, when):
        """Send the Yes/No confirmation; returns the reason when ``when`` is refused."""
        if (err := check_when(when, self.now())):
            return err
        priv = clean_settings(self.data["job_settings"].get(key.rsplit(":", 1)[0]))["priv"]
        epoch = int(when.timestamp())
        await self._say(c, chat_id, f"Schedule upload for {self._local(when)} (privacy: {priv})?\n"
                                    f"Clip {rec['i'] + 1}: {rec['title']}",
                        [[_btn("✅ Yes", f"qy:{epoch}:{key}"), _btn("✖️ No", f"qn:{key}")]])
        return None

    async def _typed_when(self, c, chat_id, key, text):
        rec = self.data["clips"].get(key or "")
        if rec is None or rec.get("chat") not in (None, chat_id):
            return await self._say(c, chat_id, "I do not know that clip any more.")
        again = " Press 🗓 Schedule upload again."
        try:
            when = parse_when(text, self.tz)[0].astimezone(timezone.utc)
        except ValueError:
            return await self._say(c, chat_id, "Use YYYY-MM-DD HH:MM, for example 2030-01-31 18:00." + again)
        if rec.get("state") in ("uploading", "uploaded"):
            return await self._say(c, chat_id, "That clip is already uploaded.")
        if (err := await self._ask_schedule(c, chat_id, key, rec, when)):
            await self._say(c, chat_id, err + again)

    async def run_due(self):
        """Start every scheduled upload whose time has come, including the ones
        missed while the server was down (those say they ran late)."""
        if not self.uploads_enabled:
            return
        now = self.now()
        due, capped = [], None
        for key, rec in self.data["clips"].items():
            if rec.get("state") != "scheduled":
                continue
            try:
                at = datetime.fromisoformat(rec.get("at") or "")
                late = now - at > LATE_AFTER
                ready = at <= now
            except (TypeError, ValueError):   # unreadable time: run it rather than keep it forever
                at, late, ready = None, False, True
            if ready:
                if (capped := pq.reserve_upload(self.data["queue"], now)):
                    break   # stays scheduled; the next UTC day picks it up
                # Moved off "scheduled" before any await: no second tick or press can start it.
                pq.move(rec, "start")
                self._mark_started(rec)
                pq.stamp_channel(rec)
                if late:
                    rec["late"] = f"⏰ Ran late: it was scheduled for {self._local(at)}."
                due.append(key)
        if capped:
            await self._cap_notice(now, capped)
        if not due:
            return
        self._save()
        async with self.client_factory() as c:
            for key in due:
                await self._show_clip(c, key, self.data["clips"][key])
                self._spawn(self._upload(key))

    async def _cap_notice(self, now, why):
        """Say once per UTC day that the daily cap holds scheduled uploads back."""
        day = pq.utc_day(now)
        if self.data["queue"].get("cap_notice") == day:
            return
        self.data["queue"]["cap_notice"] = day
        self._save()
        log.warning("scheduled uploads held back: %s", why)
        await self.notify(why + " Scheduled clips wait for the next day.")

    async def _scheduler(self, stop, is_active):
        while not stop.is_set() and is_active():
            try:
                await self.run_due()
            except Exception as e:
                log.warning("scheduler failed: %s", self._safe(e))
            await self.tick_sleep(TICK_SECONDS)

    async def _set_title(self, c, chat_id, key, text):
        rec = self.data["clips"].get(key or "")
        title = " ".join(text.split())[:TITLE_CHARS]
        if rec is None or not title:
            return await self._say(c, chat_id, "No title set.")
        if rec.get("state") in ("uploading", "uploaded"):
            return await self._say(c, chat_id, "That clip is already uploaded; title unchanged.")
        try:
            await pq.patch(key, {"title": title}, self)
        except pq.QueueError as e:
            return await self._say(c, chat_id, f"Title unchanged: {e}")
        await self._say(c, chat_id, f"Title of clip {rec['i'] + 1} set.")

    async def _upload(self, key):
        """POST one clip to the n8n webhook (contract in docs/telegram-bot.md)."""
        rec = self.data["clips"][key]
        job_id, i = key.rsplit(":", 1)[0], rec["i"]
        privacy = pq.resolve_privacy(rec, self.data["queue"], self.job_priv(key))
        result = {"ok": False, "error": "could not read the clip from SilentShorts"}
        async with self.client_factory() as c:
            status, body = await self._api(c, "GET", f"/api/status/{job_id}")
            clips = ((body.get("result") or {}).get("clips") or []) if status == 200 else []
            clip = clips[i] if i < len(clips) else None
            got = await self._fetch_clip(c, clip) if clip else None  # fresh signature
            drive_path = (rec.get("source") or {}).get("drive_output_path")
            if got is None and drive_path:
                got, why = await self._drive_clip(drive_path, self._clip_name(rec))
                if why:
                    result["error"] = why
            if got:
                desc = rec.get("description")
                if desc is None:
                    desc = ((clip or {}).get("video_description_for_instagram")
                            or (clip or {}).get("video_description_for_tiktok") or rec["title"])[:5000]
                tags = ",".join(rec["tags"] if isinstance(rec.get("tags"), list)
                                else dict.fromkeys(re.findall(r"#(\w+)", desc)))
                form = {"title": rec["title"][:TITLE_CHARS], "description": desc, "tags": tags,
                        "privacy": privacy, "job_id": job_id, "clip_index": str(i)}
                if rec.get("category_id"):
                    form["category"] = str(rec["category_id"])
                if rec.get("language"):
                    form["language"] = str(rec["language"])
                if rec.get("channel") or not self.n8n_url:
                    result = await self._to_channel(got[0], form, rec.get("channel"))
                else:
                    result = await self._to_webhook(c, got, form)
            if result.get("ok") is True:
                pq.move(rec, "succeed")
                rec.pop("error", None)
                rec.update(youtube_url=str(result.get("youtube_url") or "")[:300],
                           drive_link=str(result.get("drive_link") or "")[:300],
                           requested_privacy=str(result.get("requested_privacy") or privacy),
                           forced_private=result.get("forced_private") is True)
                if rec["forced_private"]:
                    self.data["queue"]["forced_private_seen"] = True
                    log.warning("YouTube kept clip %s private although %s was requested", key, privacy)
            else:
                pq.move(rec, "fail")
                rec["error"] = self._safe(result.get("error") or "unknown error")[:200]
            self._save()
            await self._show_clip(c, key, rec)
            await self._let_go(c, key, rec)   # no automatic retry
        if rec.get("msg") is None:   # nothing in the chat shows this clip: say it
            await self.notify(f"✅ On YouTube ({'private' if rec['forced_private'] else privacy}): {rec['title']}\n"
                              f"{rec['youtube_url']}" if rec["state"] == "uploaded" else
                              f"⚠️ Upload failed: {rec['title']}\n{rec['error']}\nOpen the queue to retry.",
                              queue_button=rec["state"] == "failed")

    async def _to_channel(self, data, form, channel):
        """Upload with one of the YouTube channels connected in Settings."""
        try:
            path = google_accounts.channel_token(channel)
            return await youtube_upload.send_clip(data, form, path)
        except (google_accounts.GoogleError, youtube_upload.UploadError) as e:
            lost = str(e) == youtube_upload.REAUTH
            return {"ok": False, "error": f"Google ended the sign-in of {google_accounts.channel_title(channel)}: "
                                          "connect it again in Settings" if lost else str(e)}

    async def _to_webhook(self, c, got, form):
        try:
            r = await c.post(self.n8n_url, timeout=600, headers={"X-SilentShorts-Secret": self.n8n_secret},
                             data=form, files={"video": (got[1], got[0], "video/mp4")})
        except Exception as e:
            log.warning("n8n upload failed: %s", self._safe(e))
            return {"ok": False, "error": "n8n did not answer (timeout or network)"}
        try:
            result = r.json()
        except ValueError:
            return {"ok": False, "error": f"n8n answered HTTP {r.status_code}"}
        return result if isinstance(result, dict) else {"ok": False, "error": "n8n answered something unexpected"}

    @staticmethod
    def _clip_name(rec):
        """The clip's file name in its Drive folder, as the queue stored it."""
        name = rec.get("file_name") or os.path.basename(urlsplit(rec.get("video_url") or "").path)
        return name or None

    async def _drive_clip(self, path, name=None):
        """((bytes, file name), None) of a clip fetched from Drive, or (None, why).
        ``path`` is the clip's Drive folder and ``name`` the file in it."""
        try:
            drive = importlib.import_module("silentshorts.integrations.drive_rclone")
        except ImportError:
            return None, "the clip is gone from this server and Drive fetch is not installed"

        def fetch():
            with tempfile.TemporaryDirectory() as folder:
                local = drive.fetch_clip(path, folder, name=name)
                if os.path.getsize(local) > UPLOAD_LIMIT:
                    raise ValueError("the clip is larger than 100 MB")
                with open(local, "rb") as f:
                    return f.read(), os.path.basename(local) or "clip.mp4"
        try:
            return await asyncio.to_thread(fetch), None
        except Exception as e:
            log.warning("drive fetch failed: %s", self._safe(e))
            return None, f"could not fetch the clip from Drive: {self._safe(e)}"[:200]

    # --- publish queue (shared with the dashboard through publish_queue) -------
    @property
    def uploads_enabled(self) -> bool:
        return bool(self.n8n_url or google_accounts.channels())

    def job_priv(self, key):
        """The Telegram panel's privacy for the clip's job, or None when it has no panel."""
        raw = self.data["job_settings"].get(key.rsplit(":", 1)[0])
        return clean_settings(raw)["priv"] if raw and raw.get("priv") else None

    def when_error(self, when) -> Optional[str]:
        return check_when(when, self.now())

    def next_slot(self) -> Optional[datetime]:
        """The next free publish slot (/slots or PUBLISH_SLOTS, in the bot's timezone)."""
        now, queue = self.now(), self.data["queue"]
        taken = [at for r in self.data["clips"].values()
                 if pq.state_of(r) == "scheduled" and (at := pq.existing_time(r))]
        return pq.next_slot(now, taken, pq.slot_times(queue), _zone(self.tz)[0], pq.daily_cap(),
                            pq.uploads_today(queue, now))

    def _mark_started(self, rec):
        rec.pop("at", None)
        rec["attempts"] = int(rec.get("attempts") or 0) + 1

    def begin_upload(self, key) -> Optional[str]:
        """Reserve a slot of today's cap, mark the clip uploading and start it.
        Returns why it cannot, else None. No await: nothing can start it twice."""
        rec = self.data["clips"][key]
        try:
            pq.next_state(pq.state_of(rec), "upload_now")
        except pq.BadTransition as e:
            return str(e)
        if (why := pq.reserve_upload(self.data["queue"], self.now())):
            return why
        pq.move(rec, "upload_now")
        self._mark_started(rec)
        pq.stamp_channel(rec)
        rec.pop("late", None)
        self._spawn(self._upload(key))
        return None

    def reconcile(self) -> int:
        """An upload cut off by a restart has no outcome we can know: mark it failed."""
        stale = [r for r in self.data["clips"].values() if pq.state_of(r) == "uploading"]
        for rec in stale:
            pq.move(rec, "interrupt")
            rec["error"] = "interrupted"
        if stale:
            self._save()
            log.warning("%d upload(s) were interrupted by a restart; marked failed", len(stale))
        return len(stale)

    def enqueue_clip(self, job_id, i, clip, source) -> bool:
        """Add one finished clip as a pending item unless it is already there."""
        key = f"{job_id}:{i}"
        if key in self.data["clips"]:
            return False
        title = clip.get("video_title_for_youtube_short") or f"Clip {i + 1}"
        desc = (clip.get("video_description_for_instagram")
                or clip.get("video_description_for_tiktok") or title)[:5000]
        rec = {"chat": None, "i": i, "title": title[:TITLE_CHARS], "link": None, "state": "pending",
               "description": desc, "tags": list(dict.fromkeys(re.findall(r"#(\w+)", desc))),
               "source": source.as_dict(), "category_id": pq.default_category(), "language": None,
               "privacy": None, "attempts": 0, "forced_private": False, "requested_privacy": None,
               "video_url": clip.get("video_url") if isinstance(clip.get("video_url"), str) else None}
        rec["file_name"] = self._clip_name(rec)
        rec.update(explain(clip))
        self.data["clips"][key] = rec
        return True

    # A clip from Google Drive lives only on this server until it is
    # published, so its file is kept while it waits, whatever its state.
    @staticmethod
    def _held(rec) -> bool:
        src = pq.Source.of(rec)
        return src.kind == "drive" and not src.drive_output_path

    async def hold(self, c, key, rec):
        """Keep a waiting clip's file from cleanup for as long as the API allows."""
        rec["keep"] = True
        self._save()
        if await self._keep(c, key, rec, self.now() + MAX_AHEAD) != 200:
            self.keep_failed.add(key)

    async def _let_go(self, c, key, rec):
        """Drop a clip's cleanup protection, unless it is a Drive clip that can still be published."""
        if self._held(rec) and pq.state_of(rec) in ("pending", "failed"):
            await self.hold(c, key, rec)
        else:
            await self._unkeep(c, key, rec)

    async def hold_waiting(self, job_id):
        async with self.client_factory() as c:
            for key, rec in list(self.data["clips"].items()):
                if key.rsplit(":", 1)[0] == job_id and pq.state_of(rec) == "pending" and self._held(rec):
                    await self.hold(c, key, rec)

    def drive_job_options(self) -> dict:
        """The /api/process fields for videos from the Drive folder; {} until /drive is used."""
        saved = self.data["queue"].get("drive_settings")
        return form_fields(clean_settings(saved)) if saved else {}

    async def notify(self, text, queue_button=False):
        """A short message to every allowed chat, with an Open queue button when
        asked; never raises."""
        markup = [[_btn("📋 Open queue", "ql:0")]] if queue_button else None
        try:
            async with self.client_factory() as c:
                for chat in sorted(self.allowed):
                    await self._say(c, chat, text, markup)
        except Exception as e:
            log.warning("telegram notice failed: %s", self._safe(e))

    async def after_change(self, key, protect_until=None, release=False):
        """Bring the Telegram card and the cleanup protection in line after a dashboard edit."""
        rec = self.data["clips"][key]
        drive = (rec.get("source") or {}).get("drive_output_path")
        try:
            async with self.client_factory() as c:
                await self._show_clip(c, key, rec)
                self.keep_failed.discard(key)
                if protect_until and not drive:
                    rec["keep"] = True
                    self._save()
                    if await self._keep(c, key, rec, protect_until) != 200:
                        self.keep_failed.add(key)
                elif release:
                    await self._let_go(c, key, rec)
        except Exception as e:
            log.warning("queue change not mirrored to telegram: %s", self._safe(e))

    # --- cancelling jobs ------------------------------------------------
    # callback_data "cj|cy|cn:<where>:<job id>": ask, yes, no. <where> is "s" for
    # the job's status message, "l" for the /jobs list (redrawn after).
    @staticmethod
    def cancel_keyboard(job_id, where="s"):
        return [[_btn("🛑 Cancel job", f"cj:{where}:{job_id}")]]

    @staticmethod
    def confirm_keyboard(job_id, where):
        return [[_btn("Yes, cancel", f"cy:{where}:{job_id}"), _btn("No", f"cn:{where}:{job_id}")]]

    async def _jobs_view(self, c):
        status, body = await self._api(c, "GET", "/api/jobs/active")
        if status != 200:
            reason = "SilentShorts is not reachable" if status == 0 else self._detail(body)
            return f"Could not list jobs: {reason}", None
        rows = [j for j in body.get("jobs") or [] if isinstance(j, dict)
                and _JOB_RE.match(str(j.get("job_id")))]
        if not rows:
            return "No jobs queued or running.", None
        lines = []
        for n, j in enumerate(rows):
            jid, st = j["job_id"], j.get("status")
            if st == "queued":
                what = f"queued, #{j['position']} in line" if j.get("position") else "queued"
            else:
                what = await self._stage_now(c, jid)
                stage = str(j.get("stage") or "").strip()
                # Self-host logs are raw: a line with a path is not shown (as in _failure).
                if stage and "/" not in stage and "\\" not in stage:
                    what += f": {stage[:120]}"
            src = f" {str(j.get('source'))[:80]}" if j.get("source") else ""
            lines.append(f"{n + 1}. {jid[:8]} {what}{src}")
        markup = [[_btn(f"🛑 Cancel {j['job_id'][:8]}", f"cj:l:{j['job_id']}")] for j in rows]
        return "Active jobs:\n" + "\n".join(lines), markup

    async def _stage_now(self, c, job_id) -> str:
        """"picking moments (3:05 so far)" from the job's status, else "processing"."""
        status, body = await self._api(c, "GET", f"/api/status/{job_id}")
        body = body if status == 200 and isinstance(body, dict) else {}
        cur, starts = stage_starts("processing", body.get("logs") or [], body.get("log_times"))
        if not cur:
            return "processing"
        if downloading(body.get("download"), body.get("logs") or []):
            return "downloading"
        since = starts[cur]
        took = f" ({fmt_duration(self.now().timestamp() - since)} so far)" if since is not None else ""
        return STAGE_LABELS[cur].lower() + took

    async def _jobs(self, c, chat_id, rest):
        text, markup = await self._jobs_view(c)
        await self._say(c, chat_id, text, markup)

    async def _clips(self, c, chat_id, rest):
        """Resend a finished job's clips with live buttons (latest job by default)."""
        short = (rest or "").strip()
        recent = self.jobs.get(str(chat_id), [])
        job_id = self._resolve(chat_id, short) if short else (recent[-1] if recent else None)
        if not job_id:
            return await self._say(c, chat_id, "No such job. Use the short id from its Queued message.")
        status, body = await self._api(c, "GET", f"/api/status/{job_id}")
        done = status == 200 and body.get("status") == "completed"
        clips = ((body.get("result") or {}).get("clips") or []) if done else []
        if not clips:
            return await self._say(c, chat_id, f"Job {job_id[:8]} has no finished clips.")
        for i, clip in enumerate(clips):
            await self._resend_clip(c, chat_id, job_id, i, clip)

    async def _show_more(self, c, chat_id, mid, job_id):
        """⏬ Show more: the clips of a job this chat has not been sent yet, best first."""
        if not _JOB_RE.match(job_id) or job_id not in self.jobs.get(str(chat_id), []):
            return "I do not know that job any more."
        st = self.data["job_settings"].setdefault(job_id, {})
        if st.get("more_sent"):
            return "Already sent."
        status, body = await self._api(c, "GET", f"/api/status/{job_id}")
        clips = ((body.get("result") or {}).get("clips") or []) if status == 200 else []
        if status != 200:
            return "SilentShorts is not reachable." if status == 0 else self._detail(body)[:150]
        rest = [i for i in best_first(clips) if f"{job_id}:{i}" not in self.data["clips"]]
        st["more_sent"] = True   # before any await that sends: a second press sends nothing
        self._save()
        await self._edit(c, chat_id, mid, f"Sending {len(rest)} more clip{'s' if len(rest) != 1 else ''}…"
                         if rest else "All clips are already here.")
        if rest:
            self._spawn(self._send_rest(chat_id, mid, job_id, clips, rest))
        return None

    async def _send_rest(self, chat_id, mid, job_id, clips, rest):
        s = clean_settings(self.data["job_settings"].get(job_id))
        async with self.client_factory() as c:
            for i in rest:
                await self._send_clip(c, chat_id, job_id, i, clips[i], s)
            await self._edit(c, chat_id, mid, f"Sent {len(rest)} more clip{'s' if len(rest) != 1 else ''}.")

    # --- pick it yourself (/cut) ----------------------------------------
    def _job_of_message(self, chat_id, mid) -> Optional[str]:
        """The job a message of this chat belongs to: a clip, its status or its "more"."""
        for key, rec in self.data["clips"].items():
            if rec.get("chat") == chat_id and rec.get("msg") == mid:
                return key.rsplit(":", 1)[0]
        for job_id in self.jobs.get(str(chat_id), []):
            st = self.data["job_settings"].get(job_id) or {}
            if mid in (st.get("msg"), st.get("more")):
                return job_id
        return None

    async def _cut(self, c, chat_id, rest, job_id=None):
        """``rest``: "[job] <range or quotes>"; the job defaults to the replied-to
        message's, else the latest. The render runs in the background."""
        rest = (rest or "").strip()
        spec = parse_cut(rest)
        if spec is None:
            head, _, tail = rest.partition(" ")
            named = self._resolve(chat_id, head) if head else None
            if named:
                job_id, spec = named, parse_cut(tail)
        if job_id is None:
            recent = self.jobs.get(str(chat_id), [])
            job_id = recent[-1] if recent else None
        if job_id is None or spec is None:
            return await self._say(c, chat_id, CUT_USAGE)
        if "start" in spec:
            if not CUT_MIN <= spec["end"] - spec["start"] <= CUT_MAX:
                return await self._say(c, chat_id, f"A clip must be {CUT_MIN:g} s to {CUT_MAX / 60:g} min long.")
            what = f"{fmt_duration(spec['start'])}-{fmt_duration(spec['end'])}"
        else:
            what = f"“{spec['from_text']}” .. “{spec['to_text']}”"
        await self._say(c, chat_id, f"✂️ Cutting {what} from job {job_id[:8]}…")
        self._spawn(self._cut_task(chat_id, job_id, spec))

    async def _cut_task(self, chat_id, job_id, spec):
        s = clean_settings(self.data["job_settings"].get(job_id))
        async with self.client_factory() as c:
            status, body = await self._api(c, "POST", "/api/clip/cut", timeout=1800, json={
                "job_id": job_id, **spec, "reapply_captions": s["cap"] != "off"})
            new = body.get("new_video_url") if status == 200 else None
            if not (isinstance(new, str) and new.startswith("/videos/")):
                # 4xx detail only: a 500 may carry paths.
                reason = (self._detail(body) if 400 <= status < 500 else
                          "SilentShorts is not reachable" if status == 0 else "the render failed")
                return await self._say(c, chat_id, f"Could not cut it: {self._safe(reason)[:300]}")
            st, sb = await self._api(c, "GET", f"/api/status/{job_id}")
            clips = ((sb.get("result") or {}).get("clips") or []) if st == 200 else []
            i = next((n for n, x in enumerate(clips) if isinstance(x, dict) and x.get("video_url") == new),
                     None)
            clip = clips[i] if i is not None else {"video_url": new}   # the listed one carries the signed URL
            if i is None:
                i = int(body.get("clip_index") or len(clips))
            try:
                note = f"✂️ Your cut {fmt_duration(body['start'])}-{fmt_duration(body['end'])}"
            except (KeyError, TypeError, ValueError):
                note = "✂️ Your cut"
            if s["music"] and not (self.data["job_settings"].get(job_id) or {}).get("music_off"):
                url, why = await self._post_music(c, job_id, i, {"music_id": s["music"]["id"], "volume": s["mvol"]})
                if url:
                    clip = await self._fresh_clip(c, job_id, i, clip, url)
                else:
                    note += f"\nNo background music: {why}"
            await self._send_clip(c, chat_id, job_id, i, clip, s, note)

    async def _job_cancel(self, c, chat_id, mid, head, arg):
        where, _, job_id = arg.partition(":")
        if where not in ("s", "l") or not _JOB_RE.match(job_id):
            return None
        if head == "cj":
            await self._keys(c, chat_id, mid, self.confirm_keyboard(job_id, where))
            return "Cancel this job?"
        if head == "cn":
            if where == "l":
                text, markup = await self._jobs_view(c)
                await self._edit(c, chat_id, mid, text, markup)
            else:
                await self._keys(c, chat_id, mid, self.cancel_keyboard(job_id))
            return "Kept."
        status, body = await self._api(c, "POST", f"/api/jobs/{job_id}/cancel")
        if status == 200:
            if where == "l":
                text, markup = await self._jobs_view(c)
                await self._edit(c, chat_id, mid, text, markup)
            else:
                await self._edit(c, chat_id, mid, f"Job {job_id[:8]}: cancelled")
            return "Cancelled."
        if where == "s":
            await self._keys(c, chat_id, mid, [])
        return "SilentShorts is not reachable." if status == 0 else self._detail(body)[:150]

    # --- scheduling -----------------------------------------------------
    async def _scheduled_view(self, c, chat_id):
        """(text, markup): this chat's scheduled YouTube uploads."""
        mine = sorted(((k, r) for k, r in self.data["clips"].items()
                       if r.get("state") == "scheduled" and r.get("chat") in (None, chat_id)),
                      key=lambda kr: kr[1].get("at") or "")
        parts, markup = [], []
        if mine:
            parts.append("YouTube uploads (tap ❌ to cancel):\n" + "\n".join(
                f"{n + 1}. {r['title']} - {self._local(r['at'])}" for n, (_, r) in enumerate(mine)))
            markup = [[_btn(f"❌ {n + 1}. {r['title'][:30]}", f"qx:{k}")] for n, (k, r) in enumerate(mine)]
        return "\n\n".join(parts) or "Nothing scheduled.", markup or None

    async def _scheduled(self, c, chat_id, rest):
        text, markup = await self._scheduled_view(c, chat_id)
        await self._say(c, chat_id, text, markup)

    # --- publish queue panel ---------------------------------------------
    # Every read and write goes through publish_queue, as the dashboard's does, so
    # a Drive item (no chat, no message) and a Telegram clip behave the same.
    # callback_data: ql:<page>, qd|qm|qv|qw|qk|qu|qr|qe:<key>, qs:, qi:<start>,
    # qo:<start>:<hours>, vd:<privacy>.
    def queue_keyboard(self, items, page):
        page, chunk = qp.page_of(items, page)
        rows = [[_btn(f"{page * qp.PAGE + k + 1}. {i['title'][:28]}", f"qd:{i['id']}")]
                for k, i in enumerate(chunk)]
        nav = ([_btn("« Prev", f"ql:{page - 1}")] if page else []) + (
            [_btn("Next »", f"ql:{page + 1}")] if page < qp.pages(len(items)) - 1 else [])
        tail = [_btn("🔄 Refresh", f"ql:{page}")]
        if any(i["state"] == "pending" for i in items):
            tail.insert(0, _btn("📅 Schedule all pending", "qs:"))
        return rows + ([nav] if nav else []) + [tail]
    def queue_item_keyboard(self, item, page):
        k, state = item["id"], item["state"]
        rows = []
        if qp.can(item, "schedule"):
            rows.append([_btn("✅ Approve: pick a time" if state == "pending" else "🗓 Change time", f"qm:{k}")])
        row = [_btn(label, f"{head}:{k}") for head, action, label in (
            ("qr", "retry", "🔁 Retry"), ("qu", "upload_now", "⏫ Upload now"),
            ("qe", "unschedule", "↩️ Unschedule"), ("qk", "skip", "⏭ Skip")) if qp.can(item, action)]
        rows += _rows(row, 2)
        if state in ("pending", "scheduled", "failed"):
            rows.append([_btn(f"👁 {item['effective_privacy']} → {qp.next_privacy(item['effective_privacy'])}", f"qv:{k}")]
                        + ([_btn("Follow default", f"qw:{k}")] if item["privacy"] else []))
            if len(google_accounts.channels()) > 1 or item["channel_title"] == "a removed channel":
                rows.append([_btn(f"📺 {item['channel_title'][:40]} → next channel", f"qz:{k}")])
            rows.append([_btn("✏️ Edit title", f"t:{k}")])
        return rows + [[_btn("« Queue", f"ql:{page}")]]
    async def _queue_list(self, c, chat_id, mid, page, note=None):
        items, settings = self._queue_items()
        text = qp.list_text(items, settings, page, self._local)
        await self._edit(c, chat_id, mid, (note + "\n\n" if note else "") + text,
                         self.queue_keyboard(items, page) if items else None)
    def _queue_items(self):
        view = pq.view(self)
        return qp.ordered(view["items"]), view["settings"]
    async def _queue_item(self, c, chat_id, mid, key, note=None):
        items, _ = self._queue_items()
        at = next((n for n, i in enumerate(items) if i["id"] == key), None)
        if at is None:
            return await self._queue_list(c, chat_id, mid, 0)
        text = qp.detail_text(items[at], self._local) + (f"\n\n{note}" if note else "")
        await self._edit(c, chat_id, mid, text, self.queue_item_keyboard(items[at], at // qp.PAGE))
    async def _queue_cmd(self, c, chat_id, rest):
        items, settings = self._queue_items()
        await self._say(c, chat_id, qp.list_text(items, settings, 0, self._local),
                        self.queue_keyboard(items, 0) if items else None)
    async def _visibility_cmd(self, c, chat_id, rest):
        word = rest.strip().lower()
        if word:
            try:
                pq.set_settings({"default_privacy": word}, self)
            except pq.QueueError as e:
                return await self._say(c, chat_id, f"{e}. Use /visibility private, unlisted or public.")
        await self._say(c, chat_id, *self._visibility_view())
    async def _slots_cmd(self, c, chat_id, rest):
        word = rest.strip()
        if word:
            try:
                pq.set_settings({"slots": None if word.lower() == "default" else word}, self)
            except pq.QueueError as e:
                return await self._say(c, chat_id, f"{e}. For example: /slots 09:00 14:00 19:00")
        times, cap = pq.settings(self)["slots"], pq.daily_cap()
        text = (f"Publish times: {', '.join(times)} ({_zone(self.tz)[1]}), one clip each.\n"
                "Change them with /slots 09:00 14:00 19:00, or /slots default. Clips that already have a "
                "time keep it; /queue changes one clip.")
        if len(times) > cap:
            text += f"\n⚠️ At most {cap} uploads a day go out (YOUTUBE_DAILY_CAP), so some times stay empty."
        await self._say(c, chat_id, text)

    async def _channel_cmd(self, c, chat_id, rest):
        await self._say(c, chat_id, *self._channel_view())

    def _channel_view(self):
        channels, current = google_accounts.channels(), google_accounts.default_channel()
        if not channels:
            return "No YouTube channel is connected. Add one in the dashboard's Settings.", None
        return ("New uploads go to: " + google_accounts.channel_title(current)
                + "\nClips that already have a time keep their channel; /queue changes one clip.",
                [[_btn(("✓ " if ch["id"] == current else "") + ch["title"][:40], f"ch:{ch['id']}")] for ch in channels])

    async def _drive_cmd(self, c, chat_id, rest):
        await self._open_panel(c, chat_id, {"drive": True})

    # /input: callback_data "di:<drive file id>" opens a panel for that video,
    # "dt:" switches automatic mode.
    async def _input_cmd(self, c, chat_id, rest):
        await self._say(c, chat_id, *await self._input_view(c))

    async def _input_view(self, c):
        account = google_accounts.drive()
        if not account or not account["folders"]["input"]:
            return ("Google Drive is not set up. Connect it once in the dashboard: Settings, Google "
                    "accounts."), None
        try:
            videos = await google_accounts.Drive(c, account["id"]).files(account["folders"]["input"], videos=True)
        except google_accounts.GoogleError as e:
            return f"Could not read the input folder: {e}", None
        except httpx.HTTPError:
            return "Google Drive did not answer. Try again.", None
        running = (self.data["queue"].get("drive_run") or {}).get("name")
        lines = [f"Working on {running} now."] if running else []
        lines.append(f"{len(videos)} video{'' if len(videos) == 1 else 's'} in the input folder"
                     + (". Tap one to make clips from it with its own settings." if videos else "."))
        lines.append("Automatic mode is on: new videos start by themselves with the /drive settings."
                     if account["enabled"] else "Automatic mode is off: videos wait until you tap them.")
        rows = [[_btn(f"🎬 {f['name'][:40]} ({int(f.get('size') or 0) // 1048576} MB)", f"di:{f['id']}")]
                for f in videos[:20]]
        rows.append([_btn(f"🔁 Automatic mode: turn {'off' if account['enabled'] else 'on'}", "dt:")])
        return "\n".join(lines), rows

    async def _input_callback(self, c, chat_id, mid, head, arg):
        account = google_accounts.drive()
        if not account:
            return "Google Drive is not connected."
        try:
            if head == "dt":
                google_accounts.set_drive(enabled=not account["enabled"])
                self.drive_wake.set()
                await self._edit(c, chat_id, mid, *await self._input_view(c))
                return "Changed."
            videos = await google_accounts.Drive(c, account["id"]).files(account["folders"]["input"], videos=True)
        except google_accounts.GoogleError as e:
            return str(e)
        found = next((f for f in videos if f["id"] == arg), None)
        if found is None:
            return "That video is not in the input folder any more."
        await self._open_panel(c, chat_id, {"drive_file": {"id": arg, "file_name": found["name"]}})
        return None

    async def _drive_ask(self, c, chat_id, mid, panel):
        """Hand one video to the Drive watcher, with the settings of this panel."""
        video, s = panel["src"]["drive_file"], {**clean_settings(panel["s"]), "ts": panel["s"].get("ts"), "spl": "off"}
        asked = [a for a in self.data["queue"].get("drive_asked") or [] if a["file_id"] != video["id"]]
        self.data["queue"]["drive_asked"] = asked + [
            {"file_id": video["id"], "name": video["file_name"], "options": form_fields(s)}]
        self._panels(chat_id).pop(str(mid), None)
        self._save()
        self.drive_wake.set()
        await self._edit(c, chat_id, mid, self.panel_text(panel).rsplit("\n\n", 1)[0]
                         + "\n\n✅ Asked for. It starts as soon as no other job runs.")
        return "Asked for."

    async def _drive_save(self, c, chat_id, mid, panel):
        # Split screen is applied by the bot after a chat's own job, and timestamps
        # belong to one video: neither can be a setting for every Drive video.
        panel["s"] = {**clean_settings(panel["s"]), "spl": "off", "src": None}
        self.data["queue"]["drive_settings"] = panel["s"]
        self._panels(chat_id).pop(str(mid), None)
        self._save()
        await self._edit(c, chat_id, mid, self.panel_text(panel).rsplit("\n\n", 1)[0]
                         + "\n\n✅ Saved. It applies from the next video on.")
        return "Saved."

    def _visibility_view(self):
        current = pq.settings(self)["default_privacy"]
        return (f"Default visibility: {current}\n{qp.DEFAULT_NOTE}",
                [[_btn(("✓ " if p == current else "") + p, f"vd:{p}") for p in pq.PRIVACIES]])
    async def _queue_callback(self, c, chat_id, mid, head, arg):
        if head == "ql":
            return await self._queue_list(c, chat_id, mid, int(arg) if arg.isdigit() else 0)
        if head == "vd":
            try:
                pq.set_settings({"default_privacy": arg}, self)
            except pq.QueueError as e:
                return str(e)
            await self._edit(c, chat_id, mid, *self._visibility_view())
            return f"Default visibility: {arg}."
        if head == "ch":
            try:
                pq.set_settings({"default_channel": arg}, self)
            except pq.QueueError as e:
                return str(e)
            await self._edit(c, chat_id, mid, *self._channel_view())
            return "Changed."
        if head in ("qs", "qi", "qo"):
            return await self._queue_schedule_all(c, chat_id, mid, head, arg)
        try:
            item = pq.get_item(arg, self)
        except pq.QueueError as e:
            return str(e)
        if head == "qd":
            return await self._queue_item(c, chat_id, mid, arg)
        if head == "qm":
            return await self._keys(c, chat_id, mid, self.schedule_keyboard(arg, self.now(), f"qd:{arg}"))
        if head == "qv":
            body, toast = {"privacy": qp.next_privacy(item["effective_privacy"])}, None
        elif head == "qw":
            body, toast = {"privacy": None}, "Follows the default."
        elif head == "qz":   # the next connected channel
            ids = [ch["id"] for ch in google_accounts.channels()]
            now = item["channel"] or google_accounts.default_channel()
            if not ids:
                return "No YouTube channel is connected."
            body = {"channel": ids[(ids.index(now) + 1) % len(ids)] if now in ids else ids[0]}
            toast = f"Channel: {google_accounts.channel_title(body['channel'])}"
        else:
            body, toast = {"action": QUEUE_ACTIONS[head]}, {
                "qk": "Skipped.", "qu": "Uploading…", "qr": "Back in the queue.",
                "qe": "Schedule cancelled."}[head]
        try:
            await pq.patch(arg, body, self)
        except pq.QueueError as e:
            toast = str(e)
            await self._queue_item(c, chat_id, mid, arg, note=toast)
            return toast
        await self._queue_item(c, chat_id, mid, arg)
        return toast or f"Visibility: {pq.get_item(arg, self)['effective_privacy']}."
    async def _queue_schedule_all(self, c, chat_id, mid, head, arg):
        items, _ = self._queue_items()
        waiting = [i for i in items if i["state"] == "pending"]
        if not waiting:
            await self._queue_list(c, chat_id, mid, 0)
            return "Nothing is waiting."
        if head == "qs":
            rows = self.quick_choices(self.now(), lambda code: f"qi:{code}")
            await self._edit(c, chat_id, mid, f"Schedule {len(waiting)} waiting video(s) in queue order. "
                                              "When should the first one go up?",
                             rows + [[_btn("« Queue", "ql:0")]])
            return None
        code, _, hours = arg.partition(":")
        start = quick_time(code, self.now(), self.tz)
        if start is None or start <= self.now():
            return "That start time has passed. Pick another."
        if head == "qi":
            rows = [[_btn(f"every {n} hours", f"qo:{code}:{n}") for n in qp.INTERVALS]]
            await self._edit(c, chat_id, mid, f"First video {self._local(start)}. How far apart?",
                             rows + [[_btn("« Back", "qs:")]])
            return None
        if not hours.isdigit() or int(hours) not in qp.INTERVALS:
            return None
        done, why = 0, None
        for item, when in zip(waiting, qp.slots(start, int(hours), len(waiting))):
            try:
                await pq.patch(item["id"], {"action": "schedule", "publish_at": when.isoformat()}, self)
            except pq.QueueError as e:
                why = str(e)
                break
            done += 1
        note = f"Scheduled {done} of {len(waiting)}, from {self._local(start)} every {hours} hours."
        await self._queue_list(c, chat_id, mid, 0, note=note + (f"\nStopped: {why}" if why else ""))
        return note
    # --- polling loop ---------------------------------------------------
    async def run(self, stop: asyncio.Event, is_active: Callable[[], bool] = lambda: True):
        """Never raises. Stops when `stop` is set or the instance drains."""
        delay, conflict_logged = 1.0, False
        self.reconcile()
        pq.register(self)
        drive = asyncio.ensure_future(DriveWatch(self).loop(stop, is_active))
        try:
            if not self.token:
                return await self._scheduler(stop, is_active)
            self._spawn(self._scheduler(stop, is_active))   # first check now: runs uploads missed while down
            async with self.client_factory() as c:
                await self._tg(c, "setMyCommands", json={
                    "commands": [{"command": name, "description": text} for name, text in MENU]})
                while not stop.is_set() and is_active():
                    try:
                        r = await c.post(f"{TG}/bot{self.token}/getUpdates", timeout=65,
                                         json={"offset": self.offset, "timeout": 50,
                                               "allowed_updates": ["message", "callback_query"]})
                        if r.status_code == 409:
                            if not conflict_logged:
                                log.warning("another poller uses this bot token; backing off")
                                conflict_logged = True
                            await self.sleep(30)
                            continue
                        if r.status_code != 200:
                            raise RuntimeError(f"getUpdates HTTP {r.status_code}")
                        conflict_logged = False
                        updates = r.json().get("result") or []
                        delay = 1.0
                        for u in updates:
                            self.offset = max(self.offset, int(u["update_id"]) + 1)
                            self._save()
                            await self.handle_update(u)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log.warning("polling error: %s", self._safe(e))
                        await self.sleep(delay + random.random())
                        delay = min(60.0, delay * 2)
        finally:
            pq.unregister(self)
            drive.cancel()
            for t in list(self._tasks):
                t.cancel()


def _int(raw, default):
    try:
        return max(1, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


async def run_from_env(is_active: Callable[[], bool] = lambda: True, env=None):
    """Entry point used by app.lifespan (and `python -m silentshorts.integrations.telegram_bot`)."""
    env = os.environ if env is None else env
    # httpx logs every request URL at INFO, and Bot API URLs carry the token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    token, allowed = env.get("TELEGRAM_INTAKE_TOKEN", ""), _parse_ids(env.get("TELEGRAM_ALLOWED_CHAT_IDS", ""))
    if token and not allowed:
        log.warning("intake bot disabled: no allowed chat ids")
        return
    base = env.get("TELEGRAM_API_BASE") or f"http://127.0.0.1:{env.get('PORT', '8000')}"
    bot = IntakeBot(
        base, token, allowed,
        lambda: httpx.AsyncClient(timeout=httpx.Timeout(120.0)),
        env.get("TELEGRAM_STATE_PATH") or os.path.join("output", ".telegram_state.json"),
        tz=env.get("TELEGRAM_TIMEZONE") or "UTC",
        send_files=env.get("TELEGRAM_SEND_FILES", "1") != "0",
        public_url=env.get("PUBLIC_API_URL", ""),
        n8n_url=env.get("N8N_UPLOAD_WEBHOOK_URL", ""),
        n8n_secret=env.get("N8N_WEBHOOK_SECRET", ""),
        top_clips=_int(env.get("TELEGRAM_TOP_CLIPS"), 3))
    if bot.n8n_url and not bot.n8n_secret:
        # Fail closed: never post clips to the webhook without its secret.
        log.warning("YouTube upload disabled: N8N_UPLOAD_WEBHOOK_URL is set without N8N_WEBHOOK_SECRET")
        bot.n8n_url = ""
    if token:
        log.info("intake bot started for %d chat(s)", len(allowed))
    else:
        log.info("publish queue started without Telegram")
    await bot.run(asyncio.Event(), is_active)


def queue_only(env) -> bool:
    """True when the publish queue should run without Telegram: no bot to own it,
    and a Google account or an upload webhook for it to work with."""
    bot = (env.get("TELEGRAM_INTAKE_TOKEN") and features.enabled("telegram")
           and _parse_ids(env.get("TELEGRAM_ALLOWED_CHAT_IDS", "")))   # without one the bot stays off
    return (not bot and features.enabled("youtube_upload")
            and (google_accounts.connected()
                 or bool(env.get("N8N_UPLOAD_WEBHOOK_URL")) and bool(env.get("N8N_WEBHOOK_SECRET"))))


async def run_queue_only(is_active: Callable[[], bool] = lambda: True, env=None):
    """The clip store and upload scheduler alone; no Telegram call is ever made."""
    await run_from_env(is_active, {**(os.environ if env is None else env), "TELEGRAM_INTAKE_TOKEN": ""})


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_from_env())
