import os
from silentshorts.selection import llm_backend
import re
import sys
import uuid
import contextlib
import subprocess
import tempfile
import threading
import json
import shutil
import glob
import hashlib
import hmac
import time
import zipfile
import math
import itertools
import functools
import asyncio
import signal
import socket
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from typing import Any, Dict, Optional, List
from contextlib import asynccontextmanager, suppress
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Header, BackgroundTasks, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from silentshorts.pipeline.s3_uploader import upload_job_artifacts, list_all_clips, upload_actor_to_s3, list_actor_gallery, upload_video_to_gallery, list_video_gallery
from silentshorts.render import recut
from silentshorts.selection import clip_selection, language_notes, manual_cut
from silentshorts.layouts import slot_library
from silentshorts.layouts import tweet_card, tweet_card_config as tweet_card_cfg
from silentshorts.layouts import slot_split
from silentshorts.layouts import layout_ranges
from silentshorts.render import watermarked
from silentshorts.api import media_auth
from silentshorts import features
from silentshorts.pipeline.jsonfile import write_json_atomic
from silentshorts.paths import PROJECT_ROOT

load_dotenv()

# Constants
UPLOAD_DIR = "uploads"
OUTPUT_DIR = "output"
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# Configuration
# Default to 1 if not set, but user can set higher for powerful servers
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "5"))
MAX_FILE_SIZE_MB = 2048  # 2GB limit

# How TikTok receives our uploads. MEDIA_UPLOAD lands the video in the user's
# TikTok drafts so they finish the post inside TikTok's own editor; DIRECT_POST
# publishes straight to their feed, which is Upload-Post's default.
#
# Drafts are the safer default for an automated pipeline: nothing reaches an
# audience without the account owner seeing it first, and TikTok's own editor is
# where covers, sounds and hashtags actually get chosen. The UI must say so —
# a user who expects a published post and finds a draft will read it as a bug.
TIKTOK_POST_MODE = os.environ.get("TIKTOK_POST_MODE", "MEDIA_UPLOAD").strip()
# Ceiling for the working directory once it lives on a persistent volume: the
# age-based sweep alone can't stop a burst of long videos from filling the disk.
# 0 disables the cap.
OUTPUT_MAX_GB = int(os.environ.get("OUTPUT_MAX_GB", "25"))
# Same idea for source uploads, which are the biggest single files on disk.
UPLOADS_MAX_GB = int(os.environ.get("UPLOADS_MAX_GB", "15"))
# Pre-flight quality gate: warn before processing a YouTube source below this
# height (0 disables). Only applies to URLs; uploads are whatever the user gave.
QUALITY_GATE_MIN_HEIGHT = int(os.environ.get("QUALITY_GATE_MIN_HEIGHT", "720"))
# Reject sources shorter than this before starting (0 disables). A 24s YouTube
# Short cannot yield 30-60s clips: Gemini returns nothing, the job burns
# managed minutes and dies with "no usable clips" (prod 20-ago: 3 of 5 recent
# failures were exactly this, one user retrying the same 24s video).
MIN_SOURCE_SECONDS = int(os.environ.get("MIN_SOURCE_SECONDS", "45"))
# Pipeline children run as modules of the package, from the repository root.
JOB_MODULE = "silentshorts.pipeline.main"
QUALITY_PROBE_MODULE = "silentshorts.pipeline.quality_probe"

# Server credentials the pipeline subprocesses (main.py, quality_probe.py) never
# read: main.py and everything it imports use GEMINI_API_KEY / LLM_* / the
# proxies / YOUTUBE_COOKIES and nothing from cloud/. A child that runs yt-dlp
# and ffmpeg on user-supplied URLs and files has no business holding the
# Stripe key, the JWT signing secret or the database password; one exploit
# in that stack would otherwise hand over all of them.
CHILD_ENV_DENYLIST = frozenset({
    "DATABASE_URL", "POSTGRES_PASSWORD", "JWT_SECRET",
    "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
    "SMTP_USER", "SMTP_PASSWORD",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    "GOOGLE_CLIENT_SECRET",
    "AGENTLEDGER_API_KEY",
    "MANAGED_UPLOAD_POST_API_KEY", "MANAGED_GEMINI_API_KEY", "UPLOAD_POST_API_KEY",
    "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
    "OPENPANEL_CLIENT_SECRET", "ELEVENLABS_API_KEY",
})


def child_env(base=None):
    """A copy of the environment for a pipeline subprocess, minus the server
    secrets in CHILD_ENV_DENYLIST. Callers add GEMINI_API_KEY themselves."""
    env = dict(os.environ if base is None else base)
    for name in CHILD_ENV_DENYLIST:
        env.pop(name, None)
    return env


DISABLE_YOUTUBE_URL = os.environ.get("DISABLE_YOUTUBE_URL", "false").lower() in ("1", "true", "yes")

# Every log line in this module is emoji-prefixed, and a Windows console is
# cp1252 by default. _recover_jobs_from_disk() prints one during startup, so
# without this the server dies before it ever listens:
#
#   UnicodeEncodeError: 'charmap' codec can't encode characters in position 0-1
#   ERROR:    Application startup failed. Exiting.
#
# subtitles._configure_stdio solved this for the transcription path; the server
# needs it too, and needs it before the first print.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ---- Cloud billing (paid / managed-keys) integration --------------------------
# All paid-mode code lives in the optional `cloud/` package and is imported ONLY
# when BILLING_ENABLED is set. With the flag off, the app behaves exactly as the
# self-hosted BYOK app does today (no extra dependencies required).
BILLING_ENABLED = os.environ.get("BILLING_ENABLED", "").lower() in ("1", "true", "yes")

# Job/file retention (issue #46). Self-host defaults to 24h: the 1h sweep kept
# deleting finished projects under users who never touched their env, and the
# OUTPUT_MAX_GB / UPLOADS_MAX_GB caps below already bound the disk. Cloud keeps
# the tight default because clips are archived to R2 as soon as a job finishes.
JOB_RETENTION_SECONDS = int(
    os.environ.get("JOB_RETENTION_SECONDS", "3600" if BILLING_ENABLED else "86400")
)
# The retained download of a URL job (--keep-original) is the one artifact that
# is a full copy of someone else's video rather than something we made, so it
# can be aged out ahead of the clips it produced. Defaults to the job clock,
# i.e. no change: dropping it earlier costs the clip editor, whose rerender,
# reframe, scenes and EDL endpoints all read that file and answer 409 once it
# is gone. Lower it only if you would rather lose in-session re-edits than
# keep the original around. Uploads are deliberately untouched: that file is
# the user's own content, which they attested to owning.
SOURCE_RETENTION_SECONDS = int(
    os.environ.get("SOURCE_RETENTION_SECONDS", str(JOB_RETENTION_SECONDS))
)
# Force full pipeline logs to the client even under billing (local debugging).
DEBUG_LOGS = os.environ.get("DEBUG_LOGS", "").lower() in ("1", "true", "yes")

if BILLING_ENABLED:
    from silentshorts import cloud
    from silentshorts.cloud import managed_keys, metering as _metering, config as _cloud_config, alerts as _alerts
    from silentshorts.cloud.auth import get_current_user_optional
else:
    cloud = None
    managed_keys = None
    _metering = None
    _cloud_config = None
    _alerts = None

    async def get_current_user_optional(request: Request):
        # No-op dependency in self-host mode: every request is anonymous / BYOK.
        return None


async def _user_from_request(request: Request):
    """Load the authenticated cloud user (or None). Cheap indexed lookup."""
    return await get_current_user_optional(request)


_USER_SECRET_RE = re.compile(r"[\x21-\x7e]{8,256}")


def _user_secret(request: Request, header: str) -> Optional[str]:
    """A caller-supplied key from ``header`` if it is shaped like one, else None.
    Never echoed: the value only ever reaches a job's env or a provider call."""
    value = (request.headers.get(header) or "").strip()
    return value if _USER_SECRET_RE.fullmatch(value) else None


def _byok_headers_allowed() -> bool:
    """Self-host always takes per-request keys; Cloud only with ``byok_web``."""
    return not BILLING_ENABLED or features.enabled("byok_web")


async def resolve_gemini(request: Request) -> Optional[str]:
    """Resolve the Gemini API key for a request.

    Cloud (hosted) is PAID-ONLY: an entitled user (active plan or trial) gets
    the managed server key, everyone else gets ``None`` (→ 402, start trial).
    With the ``byok_web`` feature on, an entitled user's own ``X-Gemini-Key``
    replaces the managed key; the entitlement gate and metering stay as they
    are, so the header never buys access by itself.
    Self-host keeps BYOK: header wins, else the env fallback.
    """
    if BILLING_ENABLED:
        user = await _user_from_request(request)
        if not managed_keys.has_active_entitlement(user):
            return None
        own = _user_secret(request, "X-Gemini-Key") if features.enabled("byok_web") else None
        return own or managed_keys.gemini_key()
    header = request.headers.get("X-Gemini-Key")
    if header:
        return header
    return os.environ.get("GEMINI_API_KEY")


async def resolve_upload_post(request: Request, body_key: Optional[str] = None):
    """Resolve the Upload-Post key and the profile to post as.

    Returns ``(api_key, forced_profile_username_or_None)``. Cloud: an entitled
    user gets the managed key + their own forced profile (body key / user_id
    ignored); a non-entitled user gets ``(None, None)``. Self-host keeps BYOK:
    header, then body key, then env.

    The profile is the one already stored for the user, or None: it is created
    only when the user opens the connect page (/api/social/connect), since a
    profile with nothing connected cannot post anything. Creating it here, on
    every dashboard load, made one vendor profile per sign-up.
    """
    if BILLING_ENABLED:
        user = await _user_from_request(request)
        if managed_keys.has_active_entitlement(user):
            return managed_keys.upload_post_key(), user.upload_post_profile
        return None, None
    header = request.headers.get("X-Upload-Post-Key")
    key = header or body_key or os.environ.get("UPLOAD_POST_API_KEY")
    return key, None


def resolve_post_profile(forced_profile: Optional[str], client_profile: Optional[str]) -> str:
    """The Upload-Post profile to act as, for posting/scheduling/analytics.

    Fails closed on purpose. Every call site used to read
    ``forced_profile or client_profile``, which quietly honours whatever
    profile the *client* asked for if the server ever failed to resolve its
    own — one refactor of ``resolve_upload_post`` away from letting a cloud
    user schedule into someone else's connected accounts. In cloud mode the
    client value is never consulted: either the server knows the caller's
    profile or the request is refused.
    """
    if BILLING_ENABLED:
        if not forced_profile:
            raise HTTPException(
                status_code=409,
                detail="Connect a social account first: use \"connect socials\" and try again.")
        return forced_profile
    # Self-host: no user model, the caller owns the Upload-Post account whose
    # key resolved above, so it picks its own profile.
    profile = forced_profile or client_profile
    if not profile:
        raise HTTPException(status_code=400, detail="Missing Upload-Post user profile")
    return profile


def upgrade_url(src: str = "api", plan: str = "starter") -> str:
    """Pricing link that opens the plan's checkout (after sign-in if needed).

    `src` tags the checkout events with where the link was handed out."""
    return f"{_cloud_config.settings.frontend_url}/#/pricing?plan={plan}&src={src}"


def request_uses_api_key(request: Request) -> bool:
    """True when the caller authenticated with an osk_ key (REST, MCP, OAuth
    clients) rather than a dashboard session."""
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return token.startswith("osk_") or request.headers.get("X-API-Key", "").startswith("osk_")


def payment_required(error: str, message: str, **extra) -> HTTPException:
    """402 an AI agent can act on: ``upgrade_url`` plus the same link inside
    ``message``, since MCP clients and SDKs often surface only the message."""
    url = upgrade_url()
    return HTTPException(status_code=402, detail={
        "error": error,
        "message": f"{message} Ask the user to choose a plan here: {url}",
        "upgrade_url": url,
        **extra,
    })


def gemini_missing_error():
    """The right 4xx when no Gemini key could be resolved.

    402 for a signed-in-but-not-entitled cloud user (needs a plan); 400 otherwise
    (BYOK header simply missing).
    """
    if BILLING_ENABLED:
        return payment_required(
            "no_plan", "This action needs an active SilentShorts plan (or the user's own API key).")
    return HTTPException(status_code=400, detail="Missing X-Gemini-Key header")


# Probe rate limiter. In-memory, resets on restart by design — the hard monthly
# quota lives in the metering ledger; this only stops someone hammering the
# proxy with metadata probes.
_probe_times: dict = {}  # user_id -> [monotonic timestamps]
PROBES_PER_HOUR = 15

# Out-of-minutes upsell email: at most one per user per day (a client may
# retry the same 402 many times).
_last_quota_email: dict = {}
_QUOTA_EMAIL_COOLDOWN = 24 * 3600


def _maybe_send_quota_email(user):
    if user is None or user.plan != "free" or not user.email:
        return
    now = time.monotonic()
    last = _last_quota_email.get(str(user.id))
    if last is not None and now - last < _QUOTA_EMAIL_COOLDOWN:
        return
    _last_quota_email[str(user.id)] = now
    from silentshorts.cloud.emails import send_out_of_minutes_email
    upgrade_url = f"{_cloud_config.settings.frontend_url}/#/pricing?src=email_quota"
    asyncio.create_task(send_out_of_minutes_email(user.email, upgrade_url, user.id))


# Free editor actions (reserve_managed_action with 0 minutes): same in-memory
# window as the probes, sized well above real use (cloud.config).
_editor_action_times: dict = {}  # owner id -> [monotonic timestamps]


def _check_editor_rate(owner_id, bucket=""):
    """``bucket`` gives an action its own hourly budget (same size), so a
    preview that precedes an edit does not halve what the edits get."""
    if not BILLING_ENABLED or not owner_id:
        return
    now = time.monotonic()
    times = _editor_action_times.setdefault(f"{bucket}:{owner_id}" if bucket else str(owner_id), [])
    times[:] = [t for t in times if now - t < 3600]
    if len(times) >= _cloud_config.EDITOR_ACTIONS_PER_HOUR:
        raise HTTPException(status_code=429,
                            detail="Too many edits this hour. Please wait a few minutes.")
    times.append(now)


# Gemini-backed editor actions (AI edit, AI effects) used today, per owner.
# Each free one is a committed 0-minute ledger row (AI_EDIT_FREE_JOB_TYPE), so
# the allowance survives restarts and deploys; this in-memory map,
# (owner id, UTC date) -> count, is only the fallback when the DB is down.
AI_EDIT_FREE_JOB_TYPE = "ai_edit_free"
_ai_edit_counts: dict = {}


async def _ai_edit_minutes(request, job_id=""):
    """Minutes an AI edit/effects call costs: 0 for the first
    ``AI_EDITS_FREE_PER_DAY`` of the day, ``MANAGED_ANALYSIS_MINUTES`` after."""
    owner = await _owner_id(request)
    if not owner:
        return _cloud_config.MANAGED_ANALYSIS_MINUTES
    today = datetime.now(timezone.utc).date().isoformat()
    for k in [k for k in _ai_edit_counts if k[1] != today]:
        _ai_edit_counts.pop(k, None)
    key = (str(owner), today)
    try:
        used = await _metering.free_actions_today(owner, AI_EDIT_FREE_JOB_TYPE)
    except Exception as e:
        print(f"⚠️ AI edit count unavailable ({e}); using the in-memory count")
        used = None
    if used is None:
        used = _ai_edit_counts.get(key, 0)
    if used >= _cloud_config.AI_EDITS_FREE_PER_DAY:
        return _cloud_config.MANAGED_ANALYSIS_MINUTES
    _ai_edit_counts[key] = used + 1
    try:
        await _metering.record_free_action(owner, job_id or "ai_edit", AI_EDIT_FREE_JOB_TYPE)
    except Exception as e:
        print(f"⚠️ Could not record a free AI edit: {e}")
    return _cloud_config.EDITOR_ACTION_MINUTES


def _check_probe_rate(user_id):
    now = time.monotonic()
    times = _probe_times.setdefault(str(user_id), [])
    times[:] = [t for t in times if now - t < 3600]
    if len(times) >= PROBES_PER_HOUR:
        raise HTTPException(status_code=429,
                            detail="Too many requests this hour. Please slow down.")
    times.append(now)


def partial_offer(minutes_required: float, minutes_remaining: float) -> int:
    """Minutes of the source we can offer to clip instead of a 402, or 0.

    The offer is the caller's whole remaining balance, floored to full minutes
    (the reservation is in whole minutes), and only when it is both worth
    clipping (``PARTIAL_MIN_MINUTES``) and actually shorter than the source.
    """
    from silentshorts.cloud import config as _cfg  # plain constants; importable with billing off
    offer = int(math.floor(max(0.0, float(minutes_remaining or 0))))
    if offer < _cfg.PARTIAL_MIN_MINUTES or offer >= minutes_required:
        return 0
    return offer


def plan_partial_minutes(minutes_required: int, minutes_remaining: float, max_minutes):
    """How many minutes to reserve for a source of ``minutes_required``.

    Returns ``(reserve, partial)``: ``partial`` is None for a normal whole-video
    job, or ``{"processed_minutes", "total_minutes"}`` when the caller asked
    (``max_minutes``) to clip only the first part. The slice is capped by the
    balance as well as by the request, so a client cannot name a bigger cut
    than it can pay for; when the slice would be too small the request falls
    through to the ordinary quota check (and its 402).
    """
    if max_minutes is None:
        return minutes_required, None
    try:
        asked = float(max_minutes)
    except (TypeError, ValueError):
        return minutes_required, None
    from silentshorts.cloud import config as _cfg
    cap = int(math.floor(min(asked, max(0.0, float(minutes_remaining or 0)))))
    if minutes_required <= cap or cap < _cfg.PARTIAL_MIN_MINUTES:
        return minutes_required, None
    return cap, {"processed_minutes": cap, "total_minutes": minutes_required}


def free_overflow(plan, minutes_required, minutes_remaining, max_minutes, processed_before):
    """What a free account gets for a source longer than its balance.

    Returns ``(grant, max_minutes)``:

    * ``grant`` is the whole (floored) balance when this is the account's first
      video and it fits ``FIRST_VIDEO_MAX_MINUTES``: the video is clipped whole
      and only the balance is charged, so it lands at zero.
    * otherwise ``max_minutes`` becomes the balance, so the job clips the first
      N minutes (``plan_partial_minutes``) instead of answering with the wall.

    Anything else (a paid plan, a source that fits, a client that already named
    its own cut) passes through untouched.
    """
    from silentshorts.cloud import config as _cfg
    remaining = max(0.0, float(minutes_remaining or 0))
    if plan != "free" or max_minutes is not None or minutes_required <= remaining:
        return None, max_minutes
    if (not processed_before and remaining >= 1
            and minutes_required <= _cfg.FIRST_VIDEO_MAX_MINUTES):
        return int(math.floor(remaining)), None
    return None, remaining


def plan_source_range(probed_minutes, source_range):
    """Validate the dashboard's "clip only this part" range against the source.

    ``source_range`` is ``(start_s, end_s)`` (either may be None for "from the
    start" / "to the end"). Returns ``{"start_seconds", "end_seconds"}``, or
    None when no range was asked or it covers the whole video (then the job is
    an ordinary whole-video one). Raises 400 for a range shorter than
    ``MIN_RANGE_SECONDS`` or one that starts past the end.
    """
    if not source_range:
        return None
    start_raw, end_raw = source_range
    duration = max(0.0, float(probed_minutes) * 60.0)
    open_end = end_raw in (None, "")
    try:
        start = max(0.0, float(start_raw) if start_raw not in (None, "") else 0.0)
        end = float(end_raw) if not open_end else (duration or start + UNKNOWN_SPAN_SECONDS)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="source_start / source_end must be seconds.")
    end = min(duration, end) if duration else end
    if start <= 1.0 and (end >= duration - 1.0 if duration else open_end):
        return None
    if end - start < MIN_RANGE_SECONDS:
        raise HTTPException(status_code=400, detail=(
            f"Pick at least {MIN_RANGE_SECONDS} seconds of the video to clip."))
    return {"start_seconds": round(start, 3), "end_seconds": round(end, 3)}


def unmetered_partial(source_range, duration_s=0.0):
    """The cut for a range on a job that reserves no minutes (self-host, or a
    caller on their own key): the same dict ``reserve_process_minutes`` returns
    for a chosen range, or None. ``duration_s`` 0 means the source was not
    probed (a URL), so an open end runs to the end of whatever is downloaded."""
    chosen = plan_source_range(duration_s / 60.0, source_range)
    if chosen is None:
        return None
    minutes = max(1, int((chosen["end_seconds"] - chosen["start_seconds"]) // 60))
    return {"processed_minutes": minutes,
            "total_minutes": max(minutes, int(duration_s // 60)), **chosen, "chosen": True}
def _apply_source_cut(env, partial):
    """Put a partial job's cut in the main.py env (MAX_SOURCE_MINUTES, and
    SOURCE_START_SECONDS for a chosen range), or clear it.

    A chosen range is cut to its exact length, not the rounded-down minutes it
    was billed: the user paid for "from 2:10 to 7:40", not for 5 minutes.
    """
    env.pop("SOURCE_START_SECONDS", None)
    if not partial or not partial.get("processed_minutes"):
        env.pop("MAX_SOURCE_MINUTES", None)
        return
    if partial.get("start_seconds") is not None and partial.get("end_seconds") is not None:
        start, end = float(partial["start_seconds"]), float(partial["end_seconds"])
        env["MAX_SOURCE_MINUTES"] = f"{(end - start) / 60.0:.4f}"
        if start > 0:
            env["SOURCE_START_SECONDS"] = f"{start:.3f}"
    else:
        env["MAX_SOURCE_MINUTES"] = str(partial["processed_minutes"])


def _discard_rejected_source(input_path, job_output_dir, upload_slot=None, upload_id=None):
    """Undo what /api/process wrote to disk for a job that was refused."""
    if input_path and os.path.exists(input_path):
        try:
            if upload_slot is not None and upload_id:
                os.replace(input_path, upload_slot["path"])
                pending_uploads[upload_id] = upload_slot
            else:
                os.remove(input_path)
        except OSError:
            pass
    if job_output_dir:
        shutil.rmtree(job_output_dir, ignore_errors=True)


def _parse_source_range(start, end):
    """``(start, end)`` from the request fields, or None when neither was sent."""
    if start in (None, "") and end in (None, ""):
        return None
    return (start, end)


# A stretch shorter than this cannot hold a 30-60 s clip or two.
MIN_RANGE_SECONDS = 60
# An open-ended range on a source nobody probed: far past any video.
UNKNOWN_SPAN_SECONDS = 24 * 3600
CLIP_RANGES_MAX = 10
def _parse_clip_ranges(raw):
    """The ``clip_ranges`` field (JSON text or a list of ``[start, end]`` seconds)
    as sorted ``[[start, end], ...]``, or None when none were sent. Raises 400
    for more than CLIP_RANGES_MAX ranges, a clip outside the clip length limits,
    or overlapping ranges."""
    if raw in (None, ""):
        return None
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        data = None
    bad = HTTPException(status_code=400,
                        detail="clip_ranges must be a JSON list of [start, end] seconds.")
    if not isinstance(data, list) or not data:
        raise bad
    if len(data) > CLIP_RANGES_MAX:
        raise HTTPException(status_code=400,
                            detail=f"clip_ranges takes at most {CLIP_RANGES_MAX} ranges.")
    lo, hi = clip_selection.CLIP_MIN_FLOOR, clip_selection.CLIP_MAX_CEILING
    pairs = []
    for item in data:
        if not (isinstance(item, (list, tuple)) and len(item) == 2 and all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                for v in item)):
            raise bad
        start, end = float(item[0]), float(item[1])
        if start < 0 or end <= start:
            raise HTTPException(status_code=400, detail=(
                f"clip_ranges: {start:g}-{end:g} must start at 0 or later and end after it starts."))
        if not lo <= end - start <= hi:
            raise HTTPException(status_code=400, detail=(
                f"Each exact clip must be {lo:g} to {hi:g} seconds long; "
                f"{start:g}-{end:g} is {end - start:g}."))
        pairs.append([round(start, 3), round(end, 3)])
    pairs.sort()
    for a, b in zip(pairs, pairs[1:]):
        if b[0] < a[1]:
            raise HTTPException(status_code=400, detail=(
                f"clip_ranges overlap: {a[0]:g}-{a[1]:g} and {b[0]:g}-{b[1]:g}."))
    return pairs
def check_clip_ranges_fit(ranges, duration_s):
    """400 when a range ends past the source (``duration_s`` 0: not probed)."""
    if duration_s and ranges[-1][1] > duration_s + 0.5:
        raise HTTPException(status_code=400, detail=(
            f"clip_ranges reach {ranges[-1][1]:g} s but the video is only {duration_s:.0f} s long."))
def clip_ranges_cover(ranges, duration_s=0.0):
    """``(start, end)`` of the stretch holding every exact clip: what is billed
    and cut. Widened to MIN_RANGE_SECONDS, inside the source when it is known."""
    start, end = ranges[0][0], ranges[-1][1]
    if end - start < MIN_RANGE_SECONDS:
        end = start + MIN_RANGE_SECONDS
        if duration_s and end > duration_s:
            end = duration_s
            start = max(0.0, end - MIN_RANGE_SECONDS)
    return start, end

# URL probes made for the dashboard's cost line, reused by /api/process when
# the user submits the same link: (owner, url) -> (monotonic, minutes).
_probe_cache: dict = {}
_PROBE_CACHE_TTL = 15 * 60


def _cached_probe(owner_id, url):
    hit = _probe_cache.get((str(owner_id), url))
    if hit and time.monotonic() - hit[0] < _PROBE_CACHE_TTL:
        return hit[1]
    return None


def _store_probe(owner_id, url, minutes):
    now = time.monotonic()
    for k in [k for k, v in _probe_cache.items() if now - v[0] >= _PROBE_CACHE_TTL]:
        _probe_cache.pop(k, None)
    _probe_cache[(str(owner_id), url)] = (now, float(minutes))


def estimate_outcome(plan, source_minutes, remaining, processed_before):
    """What submitting a source of ``source_minutes`` would do, for the cost line.

    Mirrors reserve_process_minutes without reserving anything: ``outcome`` is
    ``whole`` (the balance covers it), ``first_video_free`` (a free account's
    first video, clipped whole past the balance), ``first_part`` (clipped to
    the first ``processed_minutes``) or ``needs_more`` (the quota wall).
    """
    cost = _cloud_config.billable_minutes(source_minutes) if _cloud_config else max(
        1, int(math.floor(float(source_minutes))))
    remaining = max(0.0, float(remaining or 0))
    out = {"source_minutes": round(float(source_minutes), 2), "cost_minutes": cost,
           "remaining": round(remaining, 1), "plan": plan}
    if cost <= remaining:
        return {**out, "outcome": "whole"}
    grant, max_minutes = free_overflow(plan, cost, remaining, None, processed_before)
    if grant is not None:
        return {**out, "outcome": "first_video_free", "cost_minutes": grant}
    if max_minutes is not None:
        reserve, partial = plan_partial_minutes(cost, remaining, max_minutes)
        if partial:
            return {**out, "outcome": "first_part", "cost_minutes": reserve,
                    "processed_minutes": partial["processed_minutes"]}
    return {**out, "outcome": "needs_more", "partial_minutes": partial_offer(cost, remaining)}


async def reserve_process_minutes(request, url, input_path, job_id, max_minutes=None,
                                  source_range=None, clip_ranges=None):
    """Meter a managed /api/process request.

    Returns (user_id, priority, reservation_id, plan, partial).

    ``partial`` is None unless the caller asked (``max_minutes``) to clip only
    the first part of a source its balance cannot cover whole; then it is the
    ``plan_partial_minutes`` dict and only that many minutes are reserved.
    ``source_range`` (``(start_s, end_s)`` from the dashboard's range picker)
    clips only that stretch: it is billed alone and comes back as a partial
    with ``start_seconds`` and ``chosen``.

    BYOK / self-host requests don't consume minutes (priority 2, no reservation).
    For a managed (entitled, no BYOK header) request this probes the input
    duration, enforces the per-user concurrent-job limit, and reserves minutes —
    raising 402 (quota) or 429 (too many jobs) as needed.

    NOTE: in cloud mode ``X-Gemini-Key`` only swaps the key of an entitled
    user (``byok_web``), so we must NOT skip metering just because that header
    is present — otherwise a client could send a dummy header and run
    unlimited jobs on our compute for free. Only skip metering when billing is off.
    """
    if not BILLING_ENABLED:
        return None, 2, None, None, None
    user = await _user_from_request(request)
    if not managed_keys.has_active_entitlement(user):
        return None, 2, None, None, None  # shouldn't happen (resolve_gemini would have 402'd)

    priority = _cloud_config.PLAN_PRIORITY.get(user.plan, 1)

    # Per-user simultaneous job cap. Submissions still between this check and
    # their entry in `jobs` (probe, reservation, quality gate) count too, or a
    # burst of parallel requests would all pass it.
    limit = _cloud_config.PLAN_JOB_LIMIT.get(user.plan, 2)
    active = sum(1 for j in jobs.values()
                 if j.get('user_id') == user.id and j.get('status') in ('queued', 'processing'))
    active += _submissions_in_flight(user.id)
    if active >= limit:
        raise HTTPException(status_code=429,
                            detail="You already have the maximum number of jobs running. Please wait.")
    _begin_submission(job_id, user.id)
    try:
        return await _reserve_after_job_limit(request, user, url, input_path, job_id,
                                              max_minutes, source_range, priority, clip_ranges)
    except BaseException:
        _end_submission(job_id)
        raise


# job_id -> (owner id, monotonic start) for /api/process submissions that
# passed the job-limit check and are not in `jobs` yet. Entries end when the
# job is registered or refused; the age cap only covers a request that died
# without either.
_submissions: dict = {}
_SUBMISSION_MAX_AGE = 600


def _begin_submission(job_id, owner_id):
    _submissions[str(job_id)] = (str(owner_id), time.monotonic())


def _end_submission(job_id):
    _submissions.pop(str(job_id), None)


def _submissions_in_flight(owner_id) -> int:
    now = time.monotonic()
    for k in [k for k, (_, t) in _submissions.items() if now - t > _SUBMISSION_MAX_AGE]:
        _submissions.pop(k, None)
    return sum(1 for o, _ in _submissions.values() if o == str(owner_id))


async def _reserve_after_job_limit(request, user, url, input_path, job_id, max_minutes,
                                   source_range, priority, clip_ranges=None):
    """The rest of reserve_process_minutes, once the job limit admitted it."""

    # Out of minutes -> 402 before probing. The probe is a real yt-dlp metadata
    # fetch through the download proxies, and every job costs at least one
    # minute, so a user at zero can be turned away without spending bandwidth on
    # a duration we are about to reject anyway (4 of 12 submissions in the
    # 21-aug-2026 sample were quota 402s that had already paid for their probe).
    balance = await _metering.get_balance(user.id)
    if balance["remaining"] < 1:
        _maybe_send_quota_email(user)
        raise payment_required(
            "quota_exceeded", "The user is out of SilentShorts processing minutes for this period.",
            minutes_required=1, minutes_remaining=balance["remaining"], partial_minutes=0)

    # The dashboard's cost line probed this URL a moment ago (/api/process/
    # estimate): reuse it rather than fetching the same metadata twice.
    cached = _cached_probe(user.id, url) if url else None
    # Probe rate limit: probing costs a (cheap) proxied metadata call. The
    # 20-minute monthly quota is the real bound on free usage; there is no daily
    # job cap.
    if cached is None:
        _check_probe_rate(user.id)

    # Probe input duration (blocking → run in a thread). When today's paid
    # traffic is over budget, the probe (and below, the job itself) runs
    # without the per-GB proxy: statics or nothing.
    paid_allowed = not await _paid_proxy_budget_exceeded()
    # process_endpoint drops PROXY_URL from the job env when this is False.
    request.state.paid_allowed = paid_allowed
    loop = asyncio.get_event_loop()
    try:
        if cached is not None:
            minutes = cached
        elif url:
            minutes = await loop.run_in_executor(
                None, functools.partial(_metering.probe_url_minutes, url,
                                        allow_paid=paid_allowed))
        else:
            minutes = await loop.run_in_executor(None, _metering.probe_file_minutes, input_path)
    except Exception as e:
        from silentshorts.pipeline.yt_clients import NotASingleVideo
        if isinstance(e, NotASingleVideo):
            raise HTTPException(status_code=400, detail=(
                f"{e} Paste the link of one video (youtube.com/watch?v=... "
                "or youtu.be/...)."))
        raise HTTPException(status_code=400,
                            detail="Could not determine the video duration. Try a different source.")
    finally:
        # A probe that had to reach the paid proxy leaves an event behind;
        # record it (DB row + Telegram) whether or not the probe succeeded.
        try:
            from silentshorts.cloud import proxy_ledger as _pl
            await _pl.drain_probe_events()
        except Exception:
            pass
    probed = float(minutes)
    # Billed in whole minutes rounded DOWN (a 4.6-min video costs 4); the
    # download's safety cap below still covers the whole file, rounded up.
    minutes = _cloud_config.billable_minutes(probed)
    whole_cap = max(1, math.ceil(probed))
    # The probe already learned whether this video is bot-checked on every
    # static IP; the download skips those attempts then (DOWNLOAD_SKIP_STATICS).
    request.state.skip_statics = bool(url) and _metering.pop_statics_bot_checked(url)

    # A stretch picked in the dashboard: only that part is billed and cut.
    if clip_ranges:
        check_clip_ranges_fit(clip_ranges, probed * 60.0)
        source_range = clip_ranges_cover(clip_ranges, probed * 60.0)
    chosen = plan_source_range(probed, source_range)
    if chosen is not None:
        chosen_minutes = _cloud_config.billable_minutes(
            (chosen["end_seconds"] - chosen["start_seconds"]) / 60.0)
        try:
            reservation_id = await _metering.reserve_minutes(user.id, chosen_minutes, job_id)
        except _metering.QuotaExceeded as e:
            _maybe_send_quota_email(user)
            raise payment_required(
                "quota_exceeded",
                f"This part of the video needs {e.required:g} minutes and the user has "
                f"{float(e.remaining):.1f} left.",
                minutes_required=e.required, minutes_remaining=e.remaining, partial_minutes=0)
        request.state.reserved_minutes = chosen_minutes
        request.state.first_video = False
        partial = {"processed_minutes": chosen_minutes, "total_minutes": minutes,
                   "start_seconds": chosen["start_seconds"],
                   "end_seconds": chosen["end_seconds"], "chosen": True}
        return user.id, priority, reservation_id, user.plan, partial

    # Free account past its balance: the first video (up to
    # FIRST_VIDEO_MAX_MINUTES) is clipped whole for the balance; any other is
    # clipped to the first N minutes. Neither sees the wall.
    grant = None
    ip_hash = ""
    if balance.get("plan") == "free" and minutes > balance["remaining"] and max_minutes is None:
        processed_before = await _metering.has_processed_before(user.id)
        if not processed_before:
            # One whole first video per network (FIRST_VIDEO_IP_WINDOW_DAYS),
            # so a stack of Google accounts from one IP gets one, not many.
            ip_hash = _metering.ip_fingerprint(request.client.host if request.client else "")
            if await _metering.ip_had_first_video(ip_hash):
                processed_before = True
        grant, max_minutes = free_overflow("free", minutes, balance["remaining"],
                                           max_minutes, processed_before)

    # A source longer than the balance can be clipped in part instead of
    # refused: the wall offers "the first N minutes" (``partial_minutes`` in
    # the 402 below) and the client resubmits with ``max_minutes``.
    if grant is not None:
        reserve, partial = grant, None
    else:
        reserve, partial = plan_partial_minutes(minutes, balance["remaining"], max_minutes)
    try:
        reservation_id = await _metering.reserve_minutes(user.id, reserve, job_id)
        # Read by process_endpoint for the download's safety cut
        # (SOURCE_CAP_MINUTES); kept off the return tuple on purpose. A video
        # processed whole (granted first video included) is capped at its
        # probed length rounded up, not at the rounded-down minutes it costs.
        request.state.reserved_minutes = whole_cap if (grant is not None or partial is None) else reserve
        request.state.first_video = grant is not None
        if grant is not None:
            try:
                await _metering.record_first_video(ip_hash, job_id)
            except Exception as e:  # the grant stands; only the IP memory is lost
                print(f"⚠️  Could not record first-video grant: {e}")
    except _metering.QuotaExceeded as e:
        _maybe_send_quota_email(user)
        raise payment_required(
            "quota_exceeded",
            f"This video needs {e.required:g} minutes and the user has {float(e.remaining):.1f} left.",
            minutes_required=e.required, minutes_remaining=e.remaining,
            partial_minutes=partial_offer(e.required, e.remaining))

    return user.id, priority, reservation_id, user.plan, partial


async def reserve_managed_action(request, minutes, job_id, job_type):
    """Reserve quota for a synchronous managed action (e.g. thumbnail image gen).

    Returns a reservation_id to commit/release around the work, or None for
    BYOK / self-host. Raises 402 when the user is out of minutes.
    """
    if not BILLING_ENABLED:
        return None
    if minutes <= 0:
        # Free action (captions, and every editor action on an existing clip:
        # EDITOR_ACTION_MINUTES). Skip the ledger entirely rather than writing
        # a 0-minute row on every call; the endpoint's own entitlement gate and
        # the per-user hourly cap below are what bound it.
        _check_editor_rate(await _owner_id(request))
        return None
    user = await _user_from_request(request)
    if not managed_keys.has_active_entitlement(user):
        return None  # BYOK header path (self-host) — not metered
    try:
        return await _metering.reserve_minutes(user.id, minutes, job_id, job_type)
    except _metering.QuotaExceeded as e:
        _maybe_send_quota_email(user)
        raise payment_required(
            "quota_exceeded",
            f"This needs {e.required:g} minutes and the user has {float(e.remaining):.1f} left.",
            minutes_required=e.required, minutes_remaining=e.remaining)


async def require_managed_entitlement(request):
    """Gate a managed compute endpoint that doesn't resolve a Gemini key itself.

    Some endpoints (subtitle/hook FFmpeg re-encodes, render proxy, the thumbnail
    upload that kicks off a YouTube download + Whisper) do expensive server work
    without ever calling ``resolve_gemini``, so nothing was stopping an anonymous
    or non-entitled caller from driving unbounded compute in cloud mode. In cloud
    mode this rejects them with 402; it's a no-op for self-host (BILLING off).
    """
    if not BILLING_ENABLED:
        return None
    user = await _user_from_request(request)
    if not managed_keys.has_active_entitlement(user):
        raise gemini_missing_error()
    return user


async def _owner_id(request):
    """The authenticated cloud user's id to stamp on a new job/session, or None
    for self-host / BYOK / anonymous (BILLING off → nothing to scope)."""
    if not BILLING_ENABLED:
        return None
    user = await _user_from_request(request)
    return user.id if user else None


async def _assert_job_owner(request, record):
    """Cloud multi-tenant guard: reject unless the caller owns this in-memory
    job/session record.

    No-op for self-host (BILLING off) and for records with no owner stamped
    (BYOK / self-host jobs never set ``user_id``). Returns 404 rather than 403 so
    a non-owner can't even confirm the id exists. UUID ids already make these
    stores hard to enumerate; this closes the gap for a shared/leaked id.
    """
    if not BILLING_ENABLED:
        return
    owner = record.get("user_id") if isinstance(record, dict) else None
    if owner is None:
        return
    user = await _user_from_request(request)
    # Compare as strings: live jobs store a uuid.UUID, but jobs recovered from
    # the .owner sidecar store its string form — UUID != str is always True.
    if user is None or str(user.id) != str(owner):
        raise HTTPException(status_code=404, detail="Not found")

# Application State
# PriorityQueue holds (priority, seq, job_id). Lower priority dispatches first:
# pro=0, starter/creator=1, BYOK/anonymous/self-host=2. The seq counter keeps
# FIFO order within a priority and makes the tuples always comparable. With
# BILLING disabled every job enqueues at priority 2 → plain FIFO as before.
job_queue = asyncio.PriorityQueue()
_job_seq = itertools.count()
jobs: Dict[str, Dict] = {}
thumbnail_sessions: Dict[str, Dict] = {}
publish_jobs: Dict[str, Dict] = {}  # {publish_id: {status, result, error}}
# Semester to limit concurrency to MAX_CONCURRENT_JOBS
concurrency_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)


# Queue position + ETA for /api/status. ``_admitting`` holds jobs already taken
# off the queue that wait for a free slot / GPU room: they go before anything
# still queued. Durations are a rolling sample of this instance's finished jobs.
_admitting: set = set()
_recent_job_seconds: list = []
DEFAULT_JOB_SECONDS = 240


def _record_job_duration(seconds):
    if seconds and seconds > 0:
        _recent_job_seconds.append(float(seconds))
        del _recent_job_seconds[:-30]


def queue_estimate(ahead: int, running: int, slots: int, typical_seconds: float) -> int:
    """Seconds until a job with ``ahead`` jobs in front of it starts.

    With a slot free it starts right away (a few seconds of admission);
    otherwise each full round of ``slots`` jobs ahead costs about one typical
    job, since the running ones are on average half done.
    """
    slots = max(1, int(slots))
    free = max(0, slots - int(running))
    if ahead < free:
        return 15
    waiting = ahead - free + 1
    rounds = waiting / slots
    return int(max(30, round(typical_seconds * (0.5 + rounds - 1 / slots))))


def queue_snapshot(job_id):
    """``{position, ahead, eta_seconds}`` for a queued job, else None."""
    job = jobs.get(job_id) or {}
    if job.get('status') != 'queued':
        return None
    try:
        entries = sorted(job_queue._queue)  # (priority, seq, job_id)
    except Exception:
        entries = []
    queued_ids = [e[2] for e in entries
                  if (jobs.get(e[2]) or {}).get('status') == 'queued']
    if job_id in _admitting:
        ahead = len([j for j in _admitting if j != job_id])
    elif job_id in queued_ids:
        ahead = len(_admitting) + queued_ids.index(job_id)
    else:
        return None
    sample = sorted(_recent_job_seconds)
    typical = sample[len(sample) // 2] if sample else DEFAULT_JOB_SECONDS
    return {
        "position": ahead + 1,
        "ahead": ahead,
        "eta_seconds": queue_estimate(ahead, len(_running_jobs), MAX_CONCURRENT_JOBS, typical),
    }


def _enqueue_job(job_id: str, priority: int = 2):
    job_queue.put_nowait((priority, next(_job_seq), job_id))

def _relocate_root_job_artifacts(job_id: str, job_output_dir: str) -> bool:
    """
    Backward-compat rescue:
    If main.py accidentally wrote metadata/clips into OUTPUT_DIR root (e.g. output/<jobid>_...),
    move them into output/<job_id>/ so the API can find and serve them.
    """
    try:
        os.makedirs(job_output_dir, exist_ok=True)
        root = OUTPUT_DIR
        pattern = os.path.join(root, f"{job_id}_*_metadata.json")
        meta_candidates = sorted(glob.glob(pattern), key=lambda p: os.path.getmtime(p), reverse=True)
        if not meta_candidates:
            return False

        # Move the newest metadata and its associated clips.
        metadata_path = meta_candidates[0]
        base_name = os.path.basename(metadata_path).replace("_metadata.json", "")

        # Move metadata
        dest_metadata = os.path.join(job_output_dir, os.path.basename(metadata_path))
        if os.path.abspath(metadata_path) != os.path.abspath(dest_metadata):
            shutil.move(metadata_path, dest_metadata)

        # Move any clips that match the same base_name into the job folder
        clip_pattern = os.path.join(root, f"{base_name}_clip_*.mp4")
        for clip_path in glob.glob(clip_pattern):
            dest_clip = os.path.join(job_output_dir, os.path.basename(clip_path))
            if os.path.abspath(clip_path) != os.path.abspath(dest_clip):
                shutil.move(clip_path, dest_clip)

        # Also move any temp_ clips that might remain
        temp_clip_pattern = os.path.join(root, f"temp_{base_name}_clip_*.mp4")
        for clip_path in glob.glob(temp_clip_pattern):
            dest_clip = os.path.join(job_output_dir, os.path.basename(clip_path))
            if os.path.abspath(clip_path) != os.path.abspath(dest_clip):
                shutil.move(clip_path, dest_clip)

        return True
    except Exception:
        return False

def _canonical_clip_file(output_dir, base_name, index):
    """The file to serve for clip ``index``, preferring a derived version.

    The pipeline writes the clean reframe as ``<base>_clip_<n>.mp4`` and any
    post-processing (auto-captions, /api/subtitle re-styles, and clip-editor
    recuts) as ``subtitled_<ts>_<clean>.mp4`` / ``recut_<ts>_<clean>.mp4``,
    keeping the original for re-styling. Every place that rebuilds the
    canonical name from disk — restore after a restart, the R2 upload, the
    download bundle — must therefore resolve to the newest derived file, or
    clips silently lose their captions (or their recut) on a redeploy.
    """
    clean = f"{base_name}_clip_{index + 1}.mp4"
    try:
        # subtitled_*_{clean} also matches subtitled_<ts>_recut_<ts>_{clean}
        # and subtitled_<ts>_hooked_<ts>_{clean}, i.e. captioned recuts and
        # captioned hooks; the bare recut_/hooked_/hook_ patterns cover
        # derivations that shipped uncaptioned (hook_ is the legacy manual-
        # hook prefix, kept so old jobs still resolve).
        # wm_*{clean} is the free plan's marked copy of any of those (or of
        # the clean file itself: the * matches nothing), written last.
        derived = (glob.glob(os.path.join(output_dir, f"subtitled_*_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"recut_*_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"hooked_*_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"hook_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"wm_*{clean}")))
    except Exception:
        derived = []
    if not derived:
        return clean
    # Highest timestamp wins — that's the most recent styling.
    return os.path.basename(max(derived, key=os.path.getmtime))


def _clips_actually_rendered(job_id, output_dir, base_name, clips):
    """Keep only the clips whose file is really on disk. Returns (kept, missing).

    The metadata JSON is written BEFORE any clip renders, and main.py's worker
    pool swallows a per-clip exception (it only prints "❌ Clip N failed") and
    still exits 0. So ``shorts`` is what Gemini promised, not what ffmpeg
    produced, and ``_canonical_clip_file`` happily returns the name of a file
    that was never written.

    Handing those back as delivered clips is what let a job that rendered
    NOTHING be marked completed: the minutes were committed, ClipsDelivered
    fired, ``archive_job`` skipped every missing file and uploaded the metadata
    alone — which, because it returns before writing the Project row, left the
    job unrestorable and invisible in history — and the dashboard offered clips
    whose only existence was a title, so "download all" answered 404 "No clip
    files found for this job" (ticket #4711, job 89d76bbc, 6-sep-2026).
    Measured over the R2 archive on 7-sep-2026: 195 of 1687 archived jobs held
    a metadata file and not one clip, across 184 users.

    Trust the disk, not the promise.
    """
    # main.py announces the file it actually finished for each clip
    # (CLIP_READY, printed after the whole reframe/watermark/hook/caption
    # chain). Prefer it over rebuilding the name: the marker is what the file
    # IS, _canonical_clip_file is a guess from the naming convention.
    ready_files = (jobs.get(job_id) or {}).get('ready_files') or {}
    kept = []
    for i, clip in enumerate(clips):
        clip_filename = (ready_files.get(i)
                         or _canonical_clip_file(output_dir, base_name, i))
        clip_path = os.path.join(output_dir, clip_filename)
        try:
            present = os.path.getsize(clip_path) > 0
        except OSError:
            present = False
        if not present:
            print(f"⚠️  Clip {i + 1} of {job_id} never rendered "
                  f"({clip_filename}) — dropping it from the result.")
            continue
        clip['video_url'] = f"/videos/{job_id}/{clip_filename}"
        kept.append(clip)
    return kept, len(clips) - len(kept)


def _strip_watermark_copy(output_dir, filename):
    """``wm_<final>`` -> ``<final>`` when the clean twin is on disk.

    The free plan serves a marked copy of the final file and keeps the clean
    one next to it (see the ``watermarked`` module); every derivation starts
    from the clean one, so the mark is always the outermost layer to strip.
    Same fail-safe contract as the other walk-backs: unchanged when there is
    nothing to strip or the twin is gone."""
    if watermarked.is_marked(filename):
        clean = watermarked.clean_name(filename)
        if os.path.exists(os.path.join(output_dir, clean)):
            return clean
    return filename


def _strip_burned_captions(output_dir, filename, materialize=True):
    """Walk ``subtitled_<ts>_`` prefixes back to the file without burned captions.

    Returns the name unchanged when there is nothing to strip (or when the
    underlying file is gone, e.g. a library restore that only kept the current
    version). A hooked-only picture the pipeline kept as a recipe
    (hooks.materialize) counts as there and is encoded here, unless
    ``materialize`` is False (the caller strips the hook next and never opens
    it). Encodes: call it off the event loop.
    """
    from silentshorts.render import hooks
    filename = _strip_watermark_copy(output_dir, filename)
    while True:
        m = re.match(r'^subtitled_\d+_(.+)$', filename)
        if not m:
            return filename
        under = m.group(1)
        if not os.path.exists(os.path.join(output_dir, under)):
            if not hooks.has_recipe(output_dir, under):
                return filename
            if materialize and not hooks.materialize(output_dir, under):
                return filename
        filename = under


def _strip_burned_hook(output_dir, filename):
    """Walk ``hooked_<ts>_`` (and legacy ``hook_``) prefixes back to the file
    without a burned hook. Same fail-safe contract as _strip_burned_captions:
    the name is returned unchanged when there is nothing to strip or the
    underlying file is gone."""
    filename = _strip_watermark_copy(output_dir, filename)
    while True:
        m = re.match(r'^(?:hooked_\d+_|hook_)(.+)$', filename)
        if not m or not os.path.exists(os.path.join(output_dir, m.group(1))):
            return filename
        filename = m.group(1)


async def _deliver(request, job_id, filename):
    """The name to serve for a freshly derived clip file: the file itself, or
    on the free plan its ``wm_`` copy (``main.mark_delivery``).

    Decided from the caller's plan right now, not from the job's flag: the
    flag is lost on a restart/restore, and a user who upgraded mid-session
    must get clean files from their next edit on. Self-host never marks."""
    if not BILLING_ENABLED:
        return filename
    user = await _user_from_request(request)
    if user is None or user.plan != "free":
        return filename
    output_dir = os.path.join(OUTPUT_DIR, job_id)
    # Only jobs the pipeline rendered under this scheme (marker file). A job
    # from before it has the mark burned into its canonical, so every
    # derivative already carries one and a copy would stack a second.
    if not watermarked.job_is_marked(output_dir):
        return filename
    from silentshorts.pipeline import main as _main
    marked = await asyncio.get_event_loop().run_in_executor(
        None, _main.mark_delivery, os.path.join(output_dir, filename))
    return os.path.basename(marked)


def _media_guard(path: str) -> bool:
    """``/videos`` allowlist: deliverable types only (media_auth), and on a
    job rendered for the free plan never the clean twin of a served clip.
    The twins exist so an upgrade can re-point at them, not for stripping
    ``wm_`` off a URL."""
    if not media_auth.is_servable(path):
        return False
    job_id, _, filename = path.replace("\\", "/").strip("/").partition("/")
    if not filename or not watermarked.is_clean_deliverable(filename):
        return True
    return not watermarked.job_is_marked(os.path.join(OUTPUT_DIR, job_id))


def _unmark_local_job(job_id, clip_index, clean_filename):
    """After an upgrade: point the working copy of a clip at its clean twin.

    Called by cloud/videos.unmark_user_library for every clip it re-pointed
    in R2, so a dashboard still open on the job polls clean URLs from the
    in-memory result and a later restore/recovery reads them from the
    metadata. The marked file and the marker go, so the /videos guard opens
    the twins again."""
    job_dir = os.path.join(OUTPUT_DIR, job_id)
    url = f"/videos/{job_id}/{clean_filename}"
    job = jobs.get(job_id)
    mem_clips = ((job or {}).get('result') or {}).get('clips') or []
    if clip_index < len(mem_clips):
        mem_clips[clip_index]['video_url'] = url
    ready = (job or {}).get('ready_files')
    if isinstance(ready, dict) and clip_index in ready:
        ready[clip_index] = clean_filename
    for meta_path in glob.glob(os.path.join(job_dir, "*_metadata.json")):
        try:
            with open(meta_path, 'r') as f:
                data = json.load(f)
            shorts = data.get('shorts', [])
            if clip_index < len(shorts):
                shorts[clip_index]['video_url'] = url
                write_json_atomic(meta_path, data, indent=4)
        except Exception as e:
            print(f"⚠️ Could not unmark metadata of {job_id}: {e}")
    watermarked.unmark_job(job_dir)
    marked_path = os.path.join(job_dir, watermarked.marked_name(clean_filename))
    if os.path.exists(marked_path):
        try:
            os.remove(marked_path)
        except OSError:
            pass


def _reapply_captions(job_id, clip_index, video_path):
    """Re-burn the default captions onto a freshly derived file.

    Captions must always be the LAST layer. Editing or hooking a clip that
    already had them burned in produced `edited_subtitled_<...>`, and the next
    subtitle pass then stacked a second caption layer on top of the first —
    visibly doubled and unreadable in real user clips (26-jul-2026). So the
    derivation runs on the clean file and captions go back on afterwards.

    Returns the captioned path, or None if there was nothing to caption.
    """
    try:
        meta_files = glob.glob(os.path.join(OUTPUT_DIR, job_id, "*_metadata.json"))
        if not meta_files:
            return None
        with open(meta_files[0], 'r') as f:
            data = json.load(f)
        transcript = data.get('transcript')
        clips = data.get('shorts', [])
        if not transcript or clip_index >= len(clips):
            return None
        clip = clips[clip_index]
        # A recut clip is a concatenation of source segments, so the flat
        # start..end window is wrong for it — caption against the clip-relative
        # remapped transcript instead (same trick /api/subtitle uses).
        recipe_segments = (clip.get('recipe') or {}).get('segments')
        if recipe_segments:
            transcript = recut.virtual_transcript(transcript, recipe_segments)
            start, end = 0.0, recut.total_duration(recipe_segments)
        else:
            start, end = clip['start'], clip['end']
        if clip.get('caption_words'):
            transcript = _words_transcript(clip['caption_words'],
                                           transcript.get('language', 'en'))
            start, end = 0.0, transcript['segments'][0]['end']
        if clip.get('caption_style'):
            return _restyle_captions(video_path, transcript, start, end,
                                     clip['caption_style'],
                                     clip.get('layout_ranges'))
        from silentshorts.pipeline import main as _main
        return _main.auto_caption_clip(video_path, transcript, start, end)
    except Exception as e:
        print(f"⚠️  Could not re-apply captions to {video_path}: {e}")
        return None


# The /api/subtitle request fields that make up a caption look. The endpoint
# records them on the clip ('caption_style' in the metadata) so the paths that
# put captions back on a freshly derived file (hook, AI edit, recut) burn the
# look the user picked. They used to burn the default one, so adding a hook
# silently swapped someone's small serif captions for big yellow Anton
# (github issue #82).
CAPTION_STYLE_FIELDS = (
    "style", "position", "font_size", "font_name", "font_color",
    "border_color", "border_width", "bg_color", "bg_opacity",
    "highlight_color", "effect", "base_opacity", "uppercase", "reveal",
    "shadow", "max_chars", "max_duration")


def _words_transcript(words, language="en"):
    """A one-segment transcript from clip-relative caption words
    ({word, start, end}, word with its leading space), so the generators burn
    user-edited text verbatim."""
    words = sorted(words, key=lambda w: w["start"])
    return {
        "language": language,
        "segments": [{
            "start": words[0]["start"], "end": max(w["end"] for w in words),
            "text": " ".join(w["word"] for w in words),
            "words": words,
        }],
    }


def _burn_caption_style(video_path, out_path, sub_path, transcript, start, end,
                        style, split_ranges=None):
    """Generate the caption file for ``style`` (CAPTION_STYLE_FIELDS, a
    missing field takes the SubtitleRequest default) and burn it onto
    ``video_path``. Returns False when no words fall in the range."""
    s = {k: SubtitleRequest.model_fields[k].default for k in CAPTION_STYLE_FIELDS}
    s.update({k: v for k, v in (style or {}).items() if k in s})
    max_chars = (max(1, min(40, int(s["max_chars"])))
                 if s["max_chars"] is not None else None)
    max_duration = (max(0.5, min(5.0, float(s["max_duration"])))
                    if s["max_duration"] is not None else None)
    if s["style"] == "karaoke":
        opts = dict(
            split_ranges=split_ranges,
            alignment=s["position"], fontsize=s["font_size"],
            font_name=s["font_name"], font_color=s["font_color"],
            border_color=s["border_color"], border_width=s["border_width"],
            highlight_color=s["highlight_color"], bg_color=s["bg_color"],
            bg_opacity=s["bg_opacity"], effect=s["effect"],
            base_opacity=s["base_opacity"], uppercase=s["uppercase"],
            reveal=s["reveal"], shadow=s["shadow"])
        if max_chars is not None:
            opts["max_chars"] = max_chars
        if max_duration is not None:
            opts["max_duration"] = max_duration
        ok = generate_ass(transcript, start, end, sub_path, **opts)
    else:
        ok = generate_srt(transcript, start, end, sub_path,
                          max_chars or 20, max_duration or 2.0)
    if not ok:
        return False
    burn_subtitles(video_path, sub_path, out_path,
                   alignment=s["position"], fontsize=s["font_size"],
                   font_name=s["font_name"], font_color=s["font_color"],
                   border_color=s["border_color"], border_width=s["border_width"],
                   bg_color=s["bg_color"], bg_opacity=s["bg_opacity"])
    return True


def _restyle_captions(video_path, transcript, start, end, style,
                      layout=None):
    """Burn a recorded caption style next to ``video_path`` with the naming
    auto_caption_clip uses (``subtitled_<ts>_<file>``, so the walk-backs find
    the clean file). Returns the captioned path, or None (no words, failure)."""
    output_dir = os.path.dirname(video_path)
    generation_id = int(time.time())
    karaoke = (style or {}).get("style") == "karaoke"
    # Neutral name: the path goes inside an ffmpeg filter string, where an
    # apostrophe from a clip title would close the quote.
    sub_path = os.path.join(
        output_dir,
        f"subs_restyle_{generation_id}_{uuid.uuid4().hex[:8]}.{'ass' if karaoke else 'srt'}")
    out_path = os.path.join(
        output_dir, f"subtitled_{generation_id}_{os.path.basename(video_path)}")
    seams = layout_ranges.split_ranges(layout or layout_ranges.read(video_path))
    try:
        if not _burn_caption_style(video_path, out_path, sub_path, transcript,
                                   start, end, style, seams):
            return None
        return out_path
    except Exception as e:
        print(f"⚠️  Could not burn the recorded caption style on {video_path}: {e}")
        return None


def _recut_captioner(clip):
    """perform_recut's ``captioner`` for a clip whose captions were styled
    in the modal, or None for the default look. Edited words are not carried:
    their timings belong to the previous cut."""
    style = clip.get('caption_style')
    if not style:
        return None
    return lambda path, transcript, start, end: _restyle_captions(
        path, transcript, start, end, style)


def _recover_jobs_from_disk():
    """Rebuild completed jobs from OUTPUT_DIR after a restart (issue #46 / #18).

    Jobs live in memory, so a restart used to orphan finished clips that are
    still on disk: the frontend restores the job_id from localStorage but every
    endpoint answers 404 "Job not found". Rebuild a minimal completed record
    for each job directory that has a metadata JSON.
    """
    recovered = 0
    try:
        entries = os.listdir(OUTPUT_DIR)
    except FileNotFoundError:
        return
    for job_id in entries:
        job_path = os.path.join(OUTPUT_DIR, job_id)
        if not os.path.isdir(job_path) or job_id in jobs:
            continue
        if os.path.isfile(os.path.join(job_path, _RESUME_FILE)):
            continue  # in flight (interrupted or on the other instance): resume, not recover
        json_files = glob.glob(os.path.join(job_path, "*_metadata.json"))
        if not json_files:
            continue
        try:
            with open(json_files[0], 'r') as f:
                data = json.load(f)
            base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
            clips = data.get('shorts', [])
            for i, clip in enumerate(clips):
                if not clip.get('video_url'):
                    clip['video_url'] = (
                        f"/videos/{job_id}/"
                        f"{_canonical_clip_file(job_path, base_name, i)}")
            owner = None
            owner_path = os.path.join(job_path, ".owner")
            if os.path.exists(owner_path):
                with open(owner_path) as f:
                    raw = f.read().strip()
                owner = int(raw) if raw.isdigit() else (raw or None)
            cancelled = os.path.exists(os.path.join(job_path, _CANCELLED_FILE))
            jobs[job_id] = {
                'status': 'cancelled' if cancelled else 'completed',
                'logs': _TimedLog(["♻️ Job recovered from disk after server restart."]),
                'output_dir': job_path,
                'user_id': owner,
                'result': {'clips': clips, 'cost_analysis': data.get('cost_analysis')},
            }
            recovered += 1
        except Exception as e:
            print(f"⚠️ Could not recover job {job_id}: {e}")
    if recovered:
        print(f"♻️  Recovered {recovered} completed job(s) from disk.")


# --- Mid-flight job resume (survive a redeploy without losing work) ----------
# A job lives only in memory, so killing the container mid-processing used to
# lose it: the user's clip just stops. We persist a tiny manifest per job and,
# on startup, re-enqueue any that were interrupted — the user sees it resume
# instead of vanish. Bounded by MAX_RESUME_ATTEMPTS so a video that reliably
# crashes the worker can't crashloop the service.
_RESUME_FILE = ".resume.json"
MAX_RESUME_ATTEMPTS = 2

# --- Deploy handover (two instances, one disk) -------------------------------
# Coolify starts the NEW container before it stops the old one (rolling
# update), and both see the same OUTPUT_DIR. Without coordination the new one
# re-enqueued, at startup, the very jobs the old one was still rendering —
# and the old one had 30 s to live anyway. Now:
#   * every instance stamps OUTPUT_DIR/.instance with its id at startup; an
#     instance that sees another id there knows it is the OLD one and DRAINS:
#     it finishes what it is running, starts nothing new, and leaves queued
#     manifests for the new instance to pick up;
#   * a running job writes a heartbeat into its manifest every few seconds,
#     so the new instance skips manifests that are alive elsewhere and resumes
#     only the stale ones (an instance killed mid-job stops heartbeating);
#   * SIGTERM (docker stop) also drains, up to DRAIN_TIMEOUT_SECONDS — keep it
#     under the Coolify stop grace period — before letting uvicorn exit.
INSTANCE_ID = os.environ.get("INSTANCE_ID") or socket.gethostname()
_INSTANCE_MARKER = ".instance"
HEARTBEAT_EVERY = 10                 # seconds between manifest heartbeats
HEARTBEAT_STALE_AFTER = 60           # no heartbeat for this long = nobody has it
RESUME_SCAN_INTERVAL = 30            # seconds between looks for stale manifests
HANDOVER_CHECK_INTERVAL = 5          # seconds between looks at the marker
DRAIN_TIMEOUT_SECONDS = int(os.environ.get("DRAIN_TIMEOUT_SECONDS", "840"))
# After the jobs are drained, keep SERVING this long with /health/ready at 503
# before closing the socket: the proxy only drops a container once its Docker
# healthcheck has failed interval*retries times (15 s with the Coolify
# settings), and closing the socket earlier sends that many seconds of
# requests to a dead port. Measured 2026-08-25: ~60 s of alternating 502/200
# per deploy with retries=12 and no grace at all.
PROXY_DRAIN_SECONDS = float(os.environ.get("PROXY_DRAIN_SECONDS", "20"))
# Once uvicorn has the signal it closes within --timeout-graceful-shutdown
# (15 s), but the interpreter then waits for non-daemon threads, and a
# request cancelled mid-flight can leave an executor thread stuck in a
# network probe (yt-dlp) for as long as that takes. Seen 2026-08-25: "Finished
# server process" printed, container alive until the 900 s SIGKILL, deploy
# stuck in "Removing old containers". So the process is ended outright a
# little after uvicorn was told to stop. Jobs are already drained by then.
HARD_EXIT_SECONDS = float(os.environ.get("HARD_EXIT_SECONDS", "30"))
_draining = False
_stopping = False                    # SIGTERM received: report not-ready so the
                                     # proxy stops routing here before the
                                     # listening socket closes
_running_jobs: set = set()           # job ids with a live subprocess here


def _manifest_path(job_id):
    return os.path.join(OUTPUT_DIR, job_id, _RESUME_FILE)


def _read_manifest(job_id):
    try:
        with open(_manifest_path(job_id)) as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        print(f"⚠️ Bad resume manifest for {job_id}: {e}")
        return None


def _touch_manifest(job_id, now=None):
    """Stamp 'this instance is running it, as of now' into the manifest."""
    m = _read_manifest(job_id)
    if m is None:
        return
    m["heartbeat"] = now if now is not None else time.time()
    m["instance"] = INSTANCE_ID
    try:
        with open(_manifest_path(job_id), "w") as f:
            json.dump(m, f)
    except Exception as e:
        print(f"⚠️ Could not heartbeat manifest for {job_id}: {e}")


def _manifest_busy_elsewhere(m, now=None):
    """True when ANOTHER instance heartbeated this job recently. Our own id
    with a fresh heartbeat is a job WE were running before a restart of this
    same container (same hostname) — that one must be resumed, not skipped."""
    now = time.time() if now is None else now
    return (m.get("instance") not in (None, INSTANCE_ID)
            and now - float(m.get("heartbeat") or 0) < HEARTBEAT_STALE_AFTER)


def _jobs_busy_elsewhere(now=None) -> int:
    """How many jobs another instance is running right now (fresh heartbeat).

    During a deploy the old container keeps running its jobs while it drains,
    on the same GPU. Counting them is what stops the new container from
    stacking its own full MAX_CONCURRENT_JOBS on top: 22-sep-2026, 7 old + 3
    new jobs filled the 20 GB card and 5 of 12 jobs died of CUDA OOM.
    """
    now = time.time() if now is None else now
    busy = 0
    try:
        entries = os.listdir(OUTPUT_DIR)
    except FileNotFoundError:
        return 0
    for name in entries:
        path = os.path.join(OUTPUT_DIR, name, _RESUME_FILE)
        if not os.path.exists(path):
            continue
        m = _read_manifest(name)
        if m and _manifest_busy_elsewhere(m, now):
            busy += 1
    return busy


SHARED_GPU_WAIT_SECONDS = 5
SHARED_GPU_MAX_WAIT = DRAIN_TIMEOUT_SECONDS + 120
# Free VRAM a new job needs before it starts. A job peaks at ~4-6 GB while it
# transcribes; starting one on a nearly full card is what made NVENC and
# TransNetV2 of the jobs already running fail with CUDA OOM. 0 disables.
GPU_MIN_FREE_MB = int(os.environ.get("GPU_MIN_FREE_MB", "4500"))
_gpu_free_cache = {"at": 0.0, "mb": None}


def _gpu_free_mb():
    """Free memory on GPU 0 in MiB, or None when there is no nvidia-smi (CPU
    host, self-host without a GPU): then only the job count limits."""
    now = time.monotonic()
    if now - _gpu_free_cache["at"] < 2:
        return _gpu_free_cache["mb"]
    mb = None
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits",
             "-i", "0"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            mb = int(float(out.stdout.strip().splitlines()[0]))
    except Exception:
        mb = None
    _gpu_free_cache.update(at=now, mb=mb)
    return mb


def gpu_has_room(running_here: int, busy_elsewhere: int, free_mb) -> bool:
    """Whether a new job may start now.

    The job count covers both instances during a deploy handover. The free
    VRAM check covers what the count cannot see: jobs differ by an order of
    magnitude in memory. With nothing running anywhere the job always starts,
    so a card held by something outside our control can never stall the queue.
    """
    total = running_here + busy_elsewhere
    if total >= MAX_CONCURRENT_JOBS:
        return False
    if total == 0 or GPU_MIN_FREE_MB <= 0 or free_mb is None:
        return True
    return free_mb >= GPU_MIN_FREE_MB


async def _wait_for_shared_gpu():
    """Hold a new job until the GPU has room for it: this instance's jobs
    plus the ones another instance is still draining must fit
    MAX_CONCURRENT_JOBS, and the card must have GPU_MIN_FREE_MB free.
    Bounded: a killed instance stops heartbeating within
    HEARTBEAT_STALE_AFTER, a drain cannot outlive DRAIN_TIMEOUT_SECONDS, and
    past SHARED_GPU_MAX_WAIT the job starts anyway rather than wait forever."""
    waited = 0.0
    logged = False
    loop = asyncio.get_event_loop()
    while waited < SHARED_GPU_MAX_WAIT:
        elsewhere = _jobs_busy_elsewhere()
        free_mb = await loop.run_in_executor(None, _gpu_free_mb)
        if gpu_has_room(len(_running_jobs), elsewhere, free_mb):
            return
        if not logged:
            print(f"⏳ Holding the next job: {len(_running_jobs)} running here, "
                  f"{elsewhere} on a draining instance, "
                  f"{free_mb if free_mb is not None else '?'} MiB GPU free "
                  f"(needs {GPU_MIN_FREE_MB}).")
            logged = True
        await asyncio.sleep(SHARED_GPU_WAIT_SECONDS)
        waited += SHARED_GPU_WAIT_SECONDS


def _write_instance_marker():
    try:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        with open(os.path.join(OUTPUT_DIR, _INSTANCE_MARKER), "w") as f:
            f.write(INSTANCE_ID)
    except Exception as e:
        print(f"⚠️ Could not write instance marker: {e}")


def _read_instance_marker():
    try:
        with open(os.path.join(OUTPUT_DIR, _INSTANCE_MARKER)) as f:
            return f.read().strip()
    except Exception:
        return None


def _begin_drain(reason):
    global _draining
    if not _draining:
        _draining = True
        print(f"⏸️ Draining ({reason}): finishing {len(_running_jobs)} running job(s), "
              f"starting none.")


def _check_instance_marker():
    """A different id in the marker means a newer instance is up: drain."""
    other = _read_instance_marker()
    if other and other != INSTANCE_ID:
        _begin_drain(f"newer instance {other} is up")
        return True
    return False


async def _handover_watch():
    while not _draining:
        await asyncio.sleep(HANDOVER_CHECK_INTERVAL)
        _check_instance_marker()


async def _resume_scan():
    """Keep looking for manifests nobody is running (the old instance left
    them queued, or was killed at the end of its grace period)."""
    while True:
        await asyncio.sleep(RESUME_SCAN_INTERVAL)
        if _draining:
            continue
        try:
            _resume_interrupted_jobs()
        except Exception as e:
            print(f"⚠️ Resume scan failed: {e}")


async def _drain_then_exit(previous_handler, timeout=None, proxy_grace=None,
                           hard_exit_after=None):
    """Wait for running jobs (bounded), let the proxy notice we are not ready,
    then hand the signal to uvicorn."""
    timeout = DRAIN_TIMEOUT_SECONDS if timeout is None else timeout
    proxy_grace = PROXY_DRAIN_SECONDS if proxy_grace is None else proxy_grace
    hard_exit_after = HARD_EXIT_SECONDS if hard_exit_after is None else hard_exit_after
    deadline = time.time() + timeout
    while _running_jobs and time.time() < deadline:
        await asyncio.sleep(1)
    if _running_jobs:
        print(f"⏱️ Drain timeout after {timeout}s with {len(_running_jobs)} job(s) still "
              f"running — they will resume on the next instance.")
    else:
        print("✅ Drained: no running jobs.")
    if proxy_grace > 0:
        print(f"⏳ Serving {proxy_grace:.0f}s more while the proxy drops this instance.")
        await asyncio.sleep(proxy_grace)
    print("👋 Shutting down.")
    if hard_exit_after > 0:
        import threading
        threading.Timer(hard_exit_after, _hard_exit).start()
    if callable(previous_handler):
        previous_handler(signal.SIGTERM, None)
    else:
        os._exit(0)


def _hard_exit():
    print(f"⛔ Still alive {HARD_EXIT_SECONDS:.0f}s after the stop signal (a thread "
          f"is hanging) — exiting now.", flush=True)
    os._exit(0)


def _install_drain_signal_handler():
    """Replace uvicorn's SIGTERM handler with drain-first. uvicorn's own
    handler closes the listening socket at once, which would make Traefik
    send half the traffic to a refused port for the whole drain."""
    previous = signal.getsignal(signal.SIGTERM)
    loop = asyncio.get_running_loop()

    def on_sigterm():
        global _stopping
        _stopping = True
        _begin_drain("SIGTERM")
        asyncio.ensure_future(_drain_then_exit(previous))

    try:
        loop.add_signal_handler(signal.SIGTERM, on_sigterm)
    except (NotImplementedError, RuntimeError, ValueError) as e:
        print(f"⚠️ Drain-on-SIGTERM unavailable ({e}); jobs will resume on restart instead.")


def _write_resume_manifest(job_id, cmd, priority, user_id, reservation_id, watermark,
                           webhook_url=None, webhook_secret=None, base_url=None,
                           partial=None, source_cap_minutes=None, skip_statics=False,
                           via_api_key=False):
    try:
        path = os.path.join(OUTPUT_DIR, job_id, _RESUME_FILE)
        with open(path, "w") as f:
            json.dump({
                "cmd": cmd, "priority": priority,
                "user_id": None if user_id is None else str(user_id),
                "reservation_id": reservation_id,
                "watermark": bool(watermark), "attempts": 0,
                # The caller's webhook must survive a redeploy: a pipeline that
                # relies on the callback would otherwise hang forever on a job
                # that resumed fine. The secret is the caller's own HMAC value,
                # stored next to their video on the same disk — not a server
                # credential (those are rebuilt from os.environ on resume).
                "webhook_url": webhook_url,
                "webhook_secret": webhook_secret,
                "base_url": base_url,
                # A resumed job downloads the source again, so the cut must
                # travel with it: only these minutes were reserved.
                "partial": partial,
                # Same reason for the whole-video jobs' safety cap.
                "source_cap_minutes": source_cap_minutes,
                # The probe's "statics bot-checked for this video" verdict.
                "skip_statics": bool(skip_statics),
                "via_api_key": bool(via_api_key),
            }, f)
    except Exception as e:
        print(f"⚠️ Could not write resume manifest for {job_id}: {e}")


def _clear_resume_manifest(job_id):
    """Drop the manifest once a job reaches a terminal state, so it is never
    re-run on a later restart. Only an interrupted (still-running) job keeps it."""
    try:
        os.remove(os.path.join(OUTPUT_DIR, job_id, _RESUME_FILE))
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"⚠️ Could not clear resume manifest for {job_id}: {e}")


def _current_job_cmd(cmd):
    """A manifest written before the package layout runs ``main.py`` as a
    script, which is no longer at the root: run the job module instead."""
    if not cmd:
        return cmd
    return [a for x in cmd for a in (("-m", JOB_MODULE) if x == "main.py" else (x,))]


def _resume_interrupted_jobs() -> set:
    """Re-enqueue jobs that were mid-processing when the server last stopped.

    Runs after _recover_jobs_from_disk: a job whose clips already finished has a
    metadata JSON and is recovered as 'completed', so we only resume manifests
    with no metadata yet (analysis never finished). Also called periodically
    (_resume_scan): a manifest another instance is heartbeating is left alone
    until that heartbeat goes stale, and a job this instance already holds is
    never enqueued twice.

    Returns the set of reservation ids for every manifest still on disk —
    resumed here or alive on the other instance — so the caller can keep them
    out of the orphaned-reservation refund. Does NO DB work — the DB engine
    isn't up yet at this point in startup. A poison job (too many attempts) is
    simply not resumed; its reservation is then refunded as a normal orphan.
    """
    keep_reservations: set = set()
    try:
        entries = os.listdir(OUTPUT_DIR)
    except FileNotFoundError:
        return keep_reservations
    resumed = 0
    for job_id in entries:
        job_path = os.path.join(OUTPUT_DIR, job_id)
        manifest_path = os.path.join(job_path, _RESUME_FILE)
        if not os.path.isfile(manifest_path):
            continue
        # A manifest outlives only an interrupted run (the job wrapper drops it
        # at every terminal state), so a metadata file next to it means the job
        # was stopped mid-render, not that it finished: resume it too.
        try:
            with open(manifest_path) as f:
                m = json.load(f)
        except Exception as e:
            print(f"⚠️ Bad resume manifest for {job_id}: {e}")
            continue

        if m.get("reservation_id"):
            keep_reservations.add(str(m["reservation_id"]))
        if job_id in jobs:
            continue  # already ours (queued, running or recovered)
        if _manifest_busy_elsewhere(m):
            continue  # the other instance is on it; we take over if it goes stale

        attempts = int(m.get("attempts", 0)) + 1
        user_id = m.get("user_id")
        reservation_id = m.get("reservation_id")
        if attempts > MAX_RESUME_ATTEMPTS:
            # Poison job: don't resume. Leaving its reservation out of the keep
            # set lets the orphan sweep refund it, and the user can retry by hand.
            print(f"🛑 Job {job_id} exceeded {MAX_RESUME_ATTEMPTS} resume attempts — giving up.")
            _clear_resume_manifest(job_id)
            if reservation_id:
                keep_reservations.discard(str(reservation_id))  # let the sweep refund it
            continue

        # Rebuild env from scratch — the manifest holds no secrets. Managed
        # (cloud) jobs get the server key; self-host falls back to its env key.
        # A user's own keys (byok_web, Twitch headers) are never persisted, so
        # a resumed BYOK job finishes on the managed key and the env's Twitch app.
        env = child_env()
        try:
            from silentshorts.cloud import proxy_ledger as _pl
            if BILLING_ENABLED and _pl.budget_exceeded_sync():
                env.pop("PROXY_URL", None)  # daily paid-proxy budget hit
        except Exception:
            pass
        if BILLING_ENABLED and user_id is not None:
            try:
                env["GEMINI_API_KEY"] = managed_keys.gemini_key()
            except Exception:
                pass
        if m.get("watermark"):
            env["WATERMARK"] = "1"
        else:
            env.pop("WATERMARK", None)
        partial = m.get("partial")
        _apply_source_cut(env, partial)
        if m.get("source_cap_minutes"):
            env["SOURCE_CAP_MINUTES"] = str(m["source_cap_minutes"])
        else:
            env.pop("SOURCE_CAP_MINUTES", None)
        if m.get("skip_statics"):
            env["DOWNLOAD_SKIP_STATICS"] = "1"
        else:
            env.pop("DOWNLOAD_SKIP_STATICS", None)

        m["attempts"] = attempts
        try:
            with open(manifest_path, "w") as f:
                json.dump(m, f)
        except Exception:
            pass

        jobs[job_id] = {
            'status': 'queued',
            'logs': _TimedLog([f"♻️ Resuming your video after a server update (attempt {attempts})."]),
            'cmd': _current_job_cmd(m.get("cmd")),
            'env': env,
            'output_dir': job_path,
            'user_id': None if user_id is None else user_id,
            'reservation_id': reservation_id,
            'watermark': bool(m.get("watermark")),
            'partial': partial or None,
            'webhook_url': m.get("webhook_url"),
            'webhook_secret': m.get("webhook_secret"),
            'base_url': m.get("base_url"),
            'via_api_key': bool(m.get("via_api_key")),
        }
        _enqueue_job(job_id, int(m.get("priority", 2)))
        resumed += 1
    if resumed:
        print(f"♻️  Re-enqueued {resumed} interrupted job(s) after restart.")
    return keep_reservations


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


# A job dir older than JOB_RETENTION_SECONDS can still be alive: on a busy day
# a free job waits over an hour in the queue, and a long render runs past the
# hour too. The sweeps used to delete those by age alone, under the worker's
# feet: no clips, and the minute reservation stayed held until the 3 h stuck
# sweep (22-sep-2026: 21 free jobs lost that way, most of them the user's
# first). A manifest pins its dir for at most this long, so one nobody will
# ever resume cannot keep a directory on disk forever.
ACTIVE_JOB_MAX_SECONDS = int(os.environ.get("ACTIVE_JOB_MAX_SECONDS", str(24 * 3600)))


def _job_is_active(job_id, now=None) -> bool:
    """True while a job is queued or running here, or its resume manifest says
    it has not reached a terminal state yet (the other instance's jobs during a
    handover included). The disk sweeps must never touch such a job."""
    if job_id in _running_jobs:
        return True
    if (jobs.get(job_id) or {}).get('status') in ('queued', 'processing'):
        return True
    try:
        age = (time.time() if now is None else now) - os.path.getmtime(_manifest_path(job_id))
    except OSError:
        return False
    return age <= ACTIVE_JOB_MAX_SECONDS


def _upload_job_id(filename: str) -> str:
    """Source uploads are stored as ``<job_id>_<name>``."""
    return filename.split("_", 1)[0]


# Per-clip protection (self-host, the Telegram bot's scheduled uploads):
# ``.keep.json`` maps a clip index (its position in /api/status result.clips)
# to an ISO UTC time. While one is ahead, an expired job dir is pruned down to
# those clips and the files /api/status needs, instead of being deleted.
_KEEP_FILE = ".keep.json"
KEEP_MAX_AHEAD = timedelta(days=61)


def _read_keeps(job_path) -> dict:
    """``{index: until}`` from the sidecar; {} when absent or unreadable."""
    try:
        with open(os.path.join(job_path, _KEEP_FILE)) as f:
            raw = json.load(f)
        return {int(k): datetime.fromisoformat(v) for k, v in raw.items()}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"⚠️  Unreadable {_KEEP_FILE} in {os.path.basename(job_path)}: {e}")
        return {}


def _write_keeps(job_path, keeps: dict) -> None:
    """Atomic write that leaves the dir's mtime alone: setting or dropping a
    keep must not restart the job's retention clock. An empty map stays on
    disk so /api/status keeps reporting pruned clips as gone."""
    st = os.stat(job_path)
    write_json_atomic(os.path.join(job_path, _KEEP_FILE),
                      {str(i): t.isoformat() for i, t in sorted(keeps.items())})
    os.utime(job_path, (st.st_atime, st.st_mtime))


def _active_keeps(job_path, now) -> set:
    return {i for i, t in _read_keeps(job_path).items() if t.timestamp() > now}


def _job_clips_view(job_id) -> list:
    """result.clips as /api/status serves them (memory, else rebuilt from disk)."""
    view = jobs.get(job_id) or _job_view_from_disk(job_id)
    return list(((view or {}).get('result') or {}).get('clips') or [])


def _prune_kept_job(job_id, job_path, keep_idx) -> int:
    """Delete everything in ``job_path`` but the kept clips' served files, the
    metadata /api/status rebuilds from, ``.owner``, ``.cancelled`` and the
    sidecar. Returns the bytes freed. Idempotent. Refuses (frees nothing) when
    a kept clip cannot be resolved to a file on disk: never guess at deletion."""
    clips = _job_clips_view(job_id)
    keep = {".owner", _KEEP_FILE, _CANCELLED_FILE}
    keep.update(os.path.basename(p) for p in glob.glob(os.path.join(job_path, "*_metadata.json")))
    for i in keep_idx:
        url = clips[i].get('video_url') if i < len(clips) and isinstance(clips[i], dict) else None
        name = os.path.basename(url) if isinstance(url, str) else ""
        if not name or not os.path.isfile(os.path.join(job_path, name)):
            print(f"⚠️  Kept clip {i + 1} of {job_id} has no file on disk; not pruning the job.")
            return 0
        keep.add(name)
    st = os.stat(job_path)
    freed = 0
    for entry in os.listdir(job_path):
        if entry in keep:
            continue
        p = os.path.join(job_path, entry)
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                size = _dir_size(p)
                shutil.rmtree(p, ignore_errors=True)
            else:
                size = os.path.getsize(p)
                os.remove(p)
            freed += size
        except OSError:
            pass
    os.utime(job_path, (st.st_atime, st.st_mtime))  # pruning is not activity
    if freed:
        print(f"🧹 Pruned {job_id} to {len(keep_idx)} kept clip(s) ({freed / 1024**2:.0f} MB freed)")
    return freed


def _mark_pruned_clips(job_id, result):
    """A copy of ``result`` where clips whose file a prune removed say
    ``gone: true`` and carry no ``video_url``. They stay in place, not dropped:
    callers (the Telegram bot) address clips by position. Only for jobs with a
    keep sidecar; any other job's result is returned as is."""
    clips = (result or {}).get('clips') if isinstance(result, dict) else None
    job_path = os.path.join(OUTPUT_DIR, job_id)
    if not clips or not os.path.exists(os.path.join(job_path, _KEEP_FILE)):
        return result
    out = dict(result)
    out['clips'] = []
    for clip in clips:
        url = clip.get('video_url') if isinstance(clip, dict) else None
        if (isinstance(url, str) and url.startswith("/videos/")
                and not os.path.isfile(os.path.join(job_path, os.path.basename(url)))):
            clip = {**{k: v for k, v in clip.items() if k != 'video_url'}, 'gone': True}
        out['clips'].append(clip)
    return out


LIVE_RAW_DIRNAME = "live_raw"  # silentshorts/live keeps raw replays here; never a job dir


def _sweep_expired_job_dirs(now):
    """Drop job dirs older than JOB_RETENTION_SECONDS, except live jobs; a job
    with an active keep is pruned to its kept clips instead."""
    for job_id in os.listdir(OUTPUT_DIR):
        # Not a job: the thumbnails dir backs a StaticFiles mount, so
        # deleting it would 500 every /thumbnails request until reboot.
        if job_id in (os.path.basename(THUMBNAILS_DIR), LIVE_RAW_DIRNAME):
            continue
        job_path = os.path.join(OUTPUT_DIR, job_id)
        if not os.path.isdir(job_path):
            continue
        try:
            expired = now - os.path.getmtime(job_path) > JOB_RETENTION_SECONDS
        except OSError:
            continue
        if not expired or _job_is_active(job_id, now):
            continue
        keeps = _active_keeps(job_path, now)
        if keeps:
            _prune_kept_job(job_id, job_path, keeps)
            continue
        print(f"🧹 Purging old job: {job_id}")
        shutil.rmtree(job_path, ignore_errors=True)
        jobs.pop(job_id, None)


def _sweep_expired_uploads(now):
    """Drop source uploads older than JOB_RETENTION_SECONDS, except the source
    of a job that is still queued or running."""
    for filename in os.listdir(UPLOAD_DIR):
        file_path = os.path.join(UPLOAD_DIR, filename)
        try:
            if (now - os.path.getmtime(file_path) > JOB_RETENTION_SECONDS
                    and not _job_is_active(_upload_job_id(filename), now)):
                os.remove(file_path)
        except Exception:
            pass


def _enforce_uploads_size_cap():
    """Delete the oldest source uploads while UPLOAD_DIR is over UPLOADS_MAX_GB.

    Sources are only needed while a job runs (and for the preview afterwards),
    but they're the biggest files on disk — up to MAX_FILE_SIZE_MB each.
    """
    cap = UPLOADS_MAX_GB * 1024 ** 3
    if cap <= 0:
        return
    used = _dir_size(UPLOAD_DIR)
    if used <= cap:
        return
    files = []
    for name in os.listdir(UPLOAD_DIR):
        p = os.path.join(UPLOAD_DIR, name)
        if os.path.isfile(p) and not _job_is_active(_upload_job_id(name)):
            try:
                files.append((os.path.getmtime(p), p, os.path.getsize(p)))
            except OSError:
                pass
    files.sort()
    print(f"🧹 Uploads at {used / 1024**3:.1f} GB (cap {UPLOADS_MAX_GB} GB) — trimming.")
    for _mtime, path, size in files:
        if used <= cap:
            break
        try:
            os.remove(path)
            used -= size
            print(f"🧹 Size cap: removed upload {os.path.basename(path)}")
        except OSError:
            pass


def _enforce_output_size_cap():
    """Delete the oldest job dirs while OUTPUT_DIR is over OUTPUT_MAX_GB."""
    cap = OUTPUT_MAX_GB * 1024 ** 3
    if cap <= 0:
        return
    # live_raw is the live watcher's own store with its own LIVE_RAW_DAYS pruning.
    used = _dir_size(OUTPUT_DIR) - _dir_size(os.path.join(OUTPUT_DIR, LIVE_RAW_DIRNAME))
    if used <= cap:
        return
    thumbs = os.path.basename(THUMBNAILS_DIR)
    candidates = []
    for job_id in os.listdir(OUTPUT_DIR):
        if job_id in (thumbs, LIVE_RAW_DIRNAME):
            continue
        p = os.path.join(OUTPUT_DIR, job_id)
        if os.path.isdir(p) and not _job_is_active(job_id):
            try:
                candidates.append((os.path.getmtime(p), p, job_id))
            except OSError:
                pass
    candidates.sort()  # oldest first
    print(f"🧹 Output dir at {used / 1024**3:.1f} GB (cap {OUTPUT_MAX_GB} GB) — trimming.")
    now = time.time()
    skipped = []
    for _mtime, path, job_id in candidates:
        if used <= cap:
            break
        keeps = _active_keeps(path, now)
        if keeps:  # never a kept clip: prune around it
            used -= _prune_kept_job(job_id, path, keeps)
            skipped.append(job_id)
            continue
        size = _dir_size(path)
        shutil.rmtree(path, ignore_errors=True)
        jobs.pop(job_id, None)
        used -= size
        print(f"🧹 Size cap: purged {job_id} ({size / 1024**2:.0f} MB)")
    if used > cap and skipped:
        print(f"⚠️  Size cap: still {used / 1024**3:.1f} GB; kept clips of "
              f"{len(skipped)} job(s) were not deleted.")


def _sweep_retained_sources(now=None):
    """Delete retained downloads older than SOURCE_RETENTION_SECONDS.

    Only the ``source_video`` a URL job kept in its own directory: an upload is
    the user's own file and ages out with the job like everything else. Yields
    the job ids it emptied. A no-op unless the knob is set below the job clock.
    """
    if SOURCE_RETENTION_SECONDS >= JOB_RETENTION_SECONDS:
        return
    now = time.time() if now is None else now
    for job_id in os.listdir(OUTPUT_DIR):
        if job_id == os.path.basename(THUMBNAILS_DIR):
            continue
        try:
            metas = glob.glob(os.path.join(OUTPUT_DIR, job_id, "*_metadata.json"))
            if not metas:
                continue
            with open(metas[0]) as f:
                meta = json.load(f)
            # A range job kept padded pieces instead of one source file.
            names = [meta.get('source_video')] + [p.get('file') for p in meta.get('source_pieces') or []]
            removed = False
            for name in dict.fromkeys(n for n in names if n):
                src = os.path.join(OUTPUT_DIR, job_id, os.path.basename(name))
                if (os.path.exists(src)
                        and now - os.path.getmtime(src) > SOURCE_RETENTION_SECONDS):
                    os.remove(src)
                    removed = True
            if removed:
                yield job_id
        except Exception:
            continue


async def cleanup_jobs():
    """Background task to remove old jobs and files."""
    import time
    print("🧹 Cleanup task started.")
    while True:
        try:
            await asyncio.sleep(300) # Check every 5 minutes
            now = time.time()
            
            # Simple directory cleanup based on modification time
            # Check OUTPUT_DIR
            _sweep_expired_job_dirs(now)

            for job_id in _sweep_retained_sources(now):
                print(f"🧹 Dropped retained source for job {job_id}")

            # Hard disk cap. The time-based sweep above bounds the *age* of what
            # we keep, not its size: a burst of long videos can fill the volume
            # inside one retention window. Drop the oldest jobs until we're back
            # under the cap — clips are already archived to R2 and get restored
            # on demand, so this only costs a re-download.
            _enforce_output_size_cap()
            _enforce_uploads_size_cap()

            # Cleanup SaaSShorts jobs from memory
            try:
                saas_expired = [
                    jid for jid, jdata in list(saas_jobs.items())
                    if jdata.get("status") in ("completed", "failed")
                    and jdata.get("output_dir")
                    and os.path.isdir(jdata["output_dir"])
                    and now - os.path.getmtime(jdata["output_dir"]) > JOB_RETENTION_SECONDS
                ]
                for jid in saas_expired:
                    del saas_jobs[jid]
            except NameError:
                pass

            # Agent upload slots: expire with their file (the file sweep below
            # removes it; a slot whose file is gone or too old is dropped).
            for uid in _sweep_pending_uploads(now):
                print(f"🧹 Expired agent upload slot {uid}")

            # Cleanup Uploads
            _sweep_expired_uploads(now)

        except Exception as e:
            print(f"⚠️ Cleanup error: {e}")

async def process_queue():
    """Background worker to process jobs from the queue with concurrency limit."""
    print(f"🚀 Job Queue Worker started with {MAX_CONCURRENT_JOBS} concurrent slots.")
    while True:
        try:
            # Wait for a job (priority, seq, job_id) — lowest priority first.
            _priority, _seq, job_id = await job_queue.get()

            if _is_cancelled(job_id):
                # Cancelled while waiting in line: it never starts.
                job_queue.task_done()
                continue

            if _draining:
                # Leave it on disk for the next instance (manifest, no heartbeat).
                print(f"⏸️ Draining — leaving {job_id} for the next instance.")
                job_queue.task_done()
                continue

            # Acquire semaphore slot (waits if max jobs are running)
            _admitting.add(job_id)
            await concurrency_semaphore.acquire()
            if _draining or _is_cancelled(job_id):
                _admitting.discard(job_id)
                concurrency_semaphore.release()
                job_queue.task_done()
                print(f"⏸️ Draining — leaving {job_id} for the next instance.")
                continue
            # The old container may still be draining its jobs on this GPU.
            await _wait_for_shared_gpu()
            _admitting.discard(job_id)
            if _draining or _is_cancelled(job_id):
                concurrency_semaphore.release()
                job_queue.task_done()
                print(f"⏸️ Draining — leaving {job_id} for the next instance.")
                continue
            print(f"🔄 Acquired slot for job: {job_id}")
            _running_jobs.add(job_id)
            _touch_manifest(job_id)

            # Process in background task to not block the loop (allowing other slots to fill)
            asyncio.create_task(run_job_wrapper(job_id))
            
        except Exception as e:
            print(f"❌ Queue dispatch error: {e}")
            await asyncio.sleep(1)

# Monthly proxy bandwidth counter (in-memory; an alert threshold, not a bill —
# losing it on a deploy just means the alert re-arms from 0 mid-month).
_proxy_month = {"month": None, "bytes": 0, "alerted": False}
PROXY_ALERT_GB = 100


def _job_source_url(job) -> Optional[str]:
    """The ``-u`` argument of the job's main.py command, if it was a URL job."""
    cmd = list((job or {}).get('cmd') or [])
    # The command is ``python -u -m silentshorts.pipeline.main -u <url>``
    # (``python -u main.py -u <url>`` before the package layout): skip past the
    # module name first or the interpreter's own ``-u`` flag is what gets matched.
    start = next((i + 1 for i, a in enumerate(cmd)
                  if a == JOB_MODULE or str(a).endswith('main.py')), 0)
    for i in range(start, len(cmd) - 1):
        if cmd[i] in ('-u', '--url'):
            return cmd[i + 1]
    return None


async def _track_proxy_usage(job_id):
    job = jobs.get(job_id) or {}
    # Durable trail + Telegram page whenever the per-GB proxy carried bytes
    # (cloud mode only: self-host has no DB and pays nobody per GB).
    if BILLING_ENABLED and job.get('proxy_route'):
        try:
            from silentshorts.cloud import proxy_ledger as _pl
            await _pl.record_download(job_id, job.get('proxy_route'), _job_source_url(job))
        except Exception as e:
            print(f"⚠️ proxy ledger failed for {job_id}: {e}")
    nbytes = job.get('proxy_bytes') or 0
    if not nbytes:
        return
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    if _proxy_month["month"] != month:
        _proxy_month.update(month=month, bytes=0, alerted=False)
    _proxy_month["bytes"] += nbytes
    gb = _proxy_month["bytes"] / 1e9
    if gb >= PROXY_ALERT_GB and not _proxy_month["alerted"] and _alerts:
        _proxy_month["alerted"] = True
        try:
            await _alerts.send_admin_alert(
                "Proxy bandwidth threshold",
                f"Managed downloads have used {gb:.1f} GB of proxy bandwidth in {month} "
                f"(threshold {PROXY_ALERT_GB} GB). Review free-plan usage.",
            )
        except Exception as e:
            print(f"⚠️ Proxy alert failed: {e}")


async def run_job_wrapper(job_id):
    """Wrapper to run job and release semaphore"""
    # Keep the record itself: run_job writes its status into this same dict,
    # and if the entry is dropped from ``jobs`` mid-run the reservation must
    # still be settled (released) instead of staying held for hours.
    job = jobs.get(job_id)
    interrupted = False
    started = time.monotonic()
    try:
        if job:
            await run_job(job_id, job)
            if job.get('status') == 'completed':
                _record_job_duration(time.monotonic() - started)
    except asyncio.CancelledError:
        # The server is shutting down (drain timeout of a deploy) and took this
        # task with it. Not a failure: the manifest stays on disk and the next
        # instance resumes the job (22-sep-2026: 6 jobs were marked failed and
        # refunded at once this way instead).
        interrupted = True
    except Exception as e:
         print(f"❌ Job wrapper error {job_id}: {e}")
    finally:
        if interrupted or (_stopping and job and job.get('status') not in ('completed', 'cancelled')):
            _running_jobs.discard(job_id)
            concurrency_semaphore.release()
            job_queue.task_done()
            print(f"♻️ Server stopping: leaving {job_id} for the next instance.")
            if interrupted:
                raise asyncio.CancelledError()
            return
        if _should_auto_retry(job):
            _schedule_auto_retry(job_id, job)
            _running_jobs.discard(job_id)
            concurrency_semaphore.release()
            job_queue.task_done()
            print(f"🔁 Released slot for job {job_id} (auto-retry scheduled).")
            return
        # The subprocess returned (success or genuine failure) — a terminal
        # state, so drop the resume manifest. It only survives if the container
        # was killed mid-run, which is exactly when we want to resume.
        _clear_resume_manifest(job_id)
        # Settle the minute reservation (managed jobs only): commit on success,
        # release otherwise so the minutes go back to the user.
        await _settle_reservation(job_id, job)
        # Archive the completed clips to the user's durable R2 library (history).
        await _archive_managed_job(job_id)
        # Autopilot bookkeeping + autopublish (before the generic clips-ready
        # email, which it replaces for its own jobs).
        await _autopilot_job_finished(job_id, job)
        # Fire the caller's webhook (after archive, so durable links exist).
        await _notify_job_webhook(job_id)
        # Operational alerting for managed jobs (proxy out of credits / failures).
        await _record_job_alert(job_id)
        # Accumulate proxy bandwidth for the monthly cost alert.
        await _track_proxy_usage(job_id)
        # Tell the owner their clips are ready (managed jobs, once per job).
        await _notify_clips_ready(job_id)
        # Telegram pulse for high-signal activity (first clip / paid user).
        await _notify_clip_activity(job_id)
        # Always release semaphore and mark queue task done
        _running_jobs.discard(job_id)
        concurrency_semaphore.release()
        job_queue.task_done()
        print(f"✅ Released slot for job: {job_id}")


# --- Automatic retry of transient failures ----------------------------------
# A job that dies of a condition on OUR side (a full GPU, an NVENC session
# refused, a Gemini 5xx) is run once more by itself instead of showing the user
# "failed". Content problems (no audio, private video, nothing clip-shaped,
# policy block) fail as before: retrying cannot fix them.
AUTO_RETRY_LIMIT = int(os.environ.get("AUTO_RETRY_LIMIT", "1"))
AUTO_RETRY_DELAY_SECONDS = float(os.environ.get("AUTO_RETRY_DELAY_SECONDS", "30"))
_TRANSIENT_MARKERS = (
    "out of memory", "outofmemory", "cuda", "cublas", "cudnn", "nvenc",
    "generic error in an external library", "exit code 187", "broken pipe",
    "no clips could be rendered", "resource_exhausted", "resource exhausted",
    "503", "502", "500 internal", "overloaded", "deadline exceeded",
    "exit code -9", "exit code -15", "killed",
)
_PERMANENT_MARKERS = (
    "no audio", "no_audio", "video unavailable", "private video", "members-only",
    "prohibited_content", "blocked this video", "blocked its answer",
    "did not return usable clips", "clip detection failed", "short-form content",
    "sign in to confirm your age", "not available in your country",
)


def is_transient_failure(logs) -> bool:
    """Whether a failed job's logs describe something a second run can fix."""
    text = _job_error_text(list(logs or [])).lower()
    if any(m in text for m in _PERMANENT_MARKERS):
        return False
    return any(m in text for m in _TRANSIENT_MARKERS)


def _should_auto_retry(job) -> bool:
    return bool(job and job.get('status') == 'failed' and not _draining
                and int(job.get('auto_retries') or 0) < AUTO_RETRY_LIMIT
                and job.get('cmd') and is_transient_failure(job.get('logs')))


def _clean_for_retry(output_dir):
    """Drop the half-made outputs of a failed run; keep the source, the
    transcript checkpoint (the retry skips transcription), owner and manifest."""
    try:
        names = os.listdir(output_dir)
    except OSError:
        return
    for name in names:
        if ("_clip_" in name or name.endswith("_metadata.json")
                or name.startswith(("temp_", "hooked_", "autosubs_"))):
            try:
                os.remove(os.path.join(output_dir, name))
            except OSError:
                pass


def _schedule_auto_retry(job_id, job):
    job['auto_retries'] = int(job.get('auto_retries') or 0) + 1
    job['status'] = 'queued'
    job['result'] = None
    job['ready_files'] = {}
    job['logs'].append("🔁 A temporary server problem interrupted your video. "
                       "Retrying it automatically, no minutes are charged twice.")
    _clean_for_retry(job.get('output_dir') or os.path.join(OUTPUT_DIR, job_id))
    m = _read_manifest(job_id) or {}
    priority = int(m.get("priority", 1))
    print(f"🔁 Auto-retry {job['auto_retries']}/{AUTO_RETRY_LIMIT} for {job_id} "
          f"in {AUTO_RETRY_DELAY_SECONDS:.0f}s.")

    async def _later():
        await asyncio.sleep(AUTO_RETRY_DELAY_SECONDS)
        if job_id in jobs and jobs[job_id].get('status') == 'queued':
            _enqueue_job(job_id, priority)

    asyncio.create_task(_later())


async def _archive_managed_job(job_id):
    if not BILLING_ENABLED:
        return
    job = jobs.get(job_id) or {}
    if not job.get('user_id') or job.get('status') != 'completed':
        return
    clips = (job.get('result') or {}).get('clips') or []
    if not clips:
        return
    try:
        await cloud.videos.archive_job(job['user_id'], job_id, clips, job['output_dir'])
    except Exception as e:
        print(f"⚠️  R2 archive error for {job_id}: {e}")


def _archive_clip_edit_bg(job_id: str, clip_index: int, filename: str):
    """Fire-and-forget R2 re-archive of an edited clip (managed jobs only).

    Keeps the user's durable library (history/projects) pointing at the current
    version of each clip without blocking the edit response."""
    if not BILLING_ENABLED:
        return
    user_id = (jobs.get(job_id) or {}).get('user_id')
    if not user_id:
        return
    output_dir = os.path.join(OUTPUT_DIR, job_id)

    async def _run():
        try:
            await cloud.videos.archive_clip_edit(user_id, job_id, clip_index, output_dir, filename)
        except Exception as e:
            print(f"⚠️  R2 edit archive error for {job_id}: {e}")

    asyncio.create_task(_run())


async def _autopilot_job_finished(job_id, job):
    if not BILLING_ENABLED or not job or not job.get('user_id'):
        return
    try:
        reason = None
        if job.get('status') != 'completed':
            reason = _alerts._classify_failure(_job_error_text(job.get('logs', [])))
        await cloud.autopilot.on_job_finished(job_id, job, reason)
    except Exception as e:
        print(f"⚠️  Autopilot completion error for {job_id}: {e}")


async def _notify_clips_ready(job_id):
    """Email the owner when their clips finish — processing takes minutes, so
    this lets them close the tab. Once per job (email_sent flag). Jobs sent
    with an API key skip it: the caller polls or gets the webhook, and a
    script running daily would mail its owner on every run."""
    if not BILLING_ENABLED:
        return
    job = jobs.get(job_id) or {}
    if not job.get('user_id') or job.get('status') != 'completed' or job.get('email_sent'):
        return
    if job.get('via_api_key'):
        return
    clips = (job.get('result') or {}).get('clips') or []
    if not clips:
        return
    job['email_sent'] = True
    try:
        from silentshorts.cloud.database import session as cloud_session
        from silentshorts.cloud.models import User
        from silentshorts.cloud.emails import send_clips_ready_email
        async with cloud_session() as s:
            user = await s.get(User, job['user_id'])
        if not user or not user.email:
            return
        title = clips[0].get('video_title_for_youtube_short') or clips[0].get('title') or "Your video"
        # #app opens the app itself. The bare frontend URL showed the marketing
        # landing to anyone whose browser had not already set the skip flag,
        # which is the wrong page for someone clicking "View my clips".
        await send_clips_ready_email(user.email, title, len(clips),
                                     f"{_cloud_config.settings.frontend_url}/#app")
    except Exception as e:
        print(f"⚠️  Clips-ready email error for {job_id}: {e}")


async def _notify_clip_activity(job_id):
    """Telegram pulse when a PAID user's clips are created. Free-tier activity
    (including first clips) is deliberately silent: at current signup volume it
    drowned the ops channel without being actionable.
    Telegram-only (best effort, no email)."""
    if not BILLING_ENABLED:
        return
    job = jobs.get(job_id) or {}
    if not job.get('user_id') or job.get('status') != 'completed':
        return
    clips = (job.get('result') or {}).get('clips') or []
    if not clips:
        return
    try:
        from silentshorts.cloud.database import session as cloud_session
        from silentshorts.cloud.models import User
        from silentshorts.cloud import metering
        async with cloud_session() as s:
            user = await s.get(User, job['user_id'])
            if not user:
                return
            sub = await metering._active_subscription(s, user.id)
        if sub is None:
            return
        title = clips[0].get('video_title_for_youtube_short') or clips[0].get('title') or "video"
        n = len(clips)
        await _alerts.send_telegram(
            f"🎬 Clips created\n{user.email} ({sub.plan}) — “{title}” ({n} clip{'s' if n != 1 else ''})")
    except Exception as e:
        print(f"⚠️  Clip-activity notify error for {job_id}: {e}")


# Markers that identify a line as an actual error rather than progress noise.
# "Error:" (capital E) catches raised exception lines — RuntimeError:,
# DownloadError:, GeminiBlockedError: — which "ERROR:" alone missed, leaving
# alerts with a bare "Traceback ... exit code 1" and no cause (prod 20-ago).
_ERROR_MARKERS = ("❌", "ERROR:", "Error:", "Traceback", "FATAL", "Exception",
                  "Process failed with exit code", "No metadata file generated",
                  "Execution error:",
                  # A clip render dies in two steps: reframe_v2 raises (it has
                  # no False return, only `return True`), main.py prints this
                  # and falls back to the v1 loop, and only if v1 ALSO fails
                  # does "❌ Clip N failed" appear. The ❌ line then carries
                  # v1's exception, not the one that started it, so without
                  # this marker the alert names the fallback and hides the
                  # cause. Both lines are wanted.
                  "Reframe v2 failed")


def _job_error_text(logs) -> str:
    """The lines that explain WHY a job failed, for the alert's classifier.

    The tail of the log is usually progress noise (scene detection, ffmpeg
    banners), which made alerts blame whatever word happened to be nearby —
    a silent upload got reported as a broken download path, and a Gemini blip
    as an ffmpeg problem. Pick the error-bearing lines instead, newest last.
    """
    # Per-attempt download warnings are only noise when a later attempt
    # RECOVERED: HD-direct fails on every job (banned server IP) and a static
    # proxy takes over, yet its "Video unavailable" made whole alerts read as
    # download outages when the job actually died in Gemini. When no attempt
    # succeeded, those lines carry the real cause and must stay.
    recovered = any("Download succeeded" in ln for ln in logs)
    hits = [ln for ln in logs
            if any(m in ln for m in _ERROR_MARKERS)
            and not (recovered and "Download attempt" in ln)]
    if not hits:
        return " ".join(logs[-10:])  # nothing recognisable — fall back to the tail
    return " ".join(hits[-6:])


async def _record_job_alert(job_id):
    if not BILLING_ENABLED:
        return
    job = jobs.get(job_id) or {}
    if not job.get('user_id') or job.get('status') == 'cancelled':
        return  # only track managed jobs; a user's cancel is not a failure
    ok = job.get('status') == 'completed'
    err = "" if ok else _job_error_text(job.get('logs', []))
    try:
        await _alerts.record_job_outcome(ok, err)
    except Exception as e:
        print(f"⚠️  Alert recording error for {job_id}: {e}")
    await _track_job_outcome(job, ok, err)


async def _track_job_outcome(job, ok, err):
    """Report the job to OpenPanel, with the user's job index.

    The index is what makes the retention question answerable: on 26-jul-2026,
    491 of 564 users who ever processed a video did it exactly once. Counting
    distinct users at index 1 versus index >= 2 measures whether the clip
    quality work moved that, which nothing in the stack could do before.

    Client-side analytics cannot cover this: a render finishes minutes later,
    often after the tab is closed, and ad-blockers eat a share of the rest.
    """
    try:
        from silentshorts.cloud import analytics as _an
        from sqlalchemy import text as _sa_text
        from silentshorts.cloud import database as _db
        user_id = job.get('user_id')
        job_index = None
        try:
            async with _db.session() as s:
                job_index = (await s.execute(_sa_text(
                    "select count(*) from usage_ledger "
                    "where user_id = :uid and job_type = 'process'"),
                    {"uid": user_id})).scalar()
        except Exception:
            pass  # an index we cannot read is not worth failing a job over
        clips = len(((job.get('result') or {}).get('clips')) or [])
        _an.track(
            "ClipsDelivered" if ok else "JobFailed",
            user_id=user_id,
            job_index=job_index,
            clips=clips if ok else None,
            plan=job.get('user_plan'),
            source="url" if _job_source_url(job) else "upload",
            reason=(_alerts._classify_failure(err) if not ok and err else None),
        )
    except Exception as e:
        print(f"⚠️  Analytics error: {e}")


# --- Job completion webhooks --------------------------------------------------
# Agents and pipelines (n8n, cron, MCP clients) need push, not poll: a caller
# passes webhook_url on /api/process and gets one POST when the job reaches a
# terminal state. The URL goes through assert_public_url both at submit and at
# delivery time — the second check is what defeats DNS rebinding between them.
WEBHOOK_TIMEOUT = 10.0
WEBHOOK_RETRY_DELAYS = (0, 10, 60)  # seconds before each attempt


def _sign_webhook(body: bytes, secret: str) -> str:
    import hmac as _hmac
    import hashlib as _hashlib
    return "sha256=" + _hmac.new(secret.encode(), body, _hashlib.sha256).hexdigest()


async def _webhook_clip_entries(job_id, job):
    """The payload's clip list: absolute URLs, plus durable R2 links when the
    job was archived (a webhook consumer usually fetches later, after the
    1-hour local retention would have expired the /videos path)."""
    base = (job.get('base_url') or os.environ.get("PUBLIC_API_URL", "")).rstrip("/")
    clips = (job.get('result') or {}).get('clips') or []
    entries = []
    for i, clip in enumerate(clips):
        rel = clip.get('video_url') or ""
        entries.append({
            "index": i,
            "title": clip.get('title') or clip.get('video_title_for_youtube_short'),
            # Signed: a webhook consumer has no session to show /videos.
            "video_url": _signed_media_url(rel, base) if rel.startswith("/") else rel,
        })
    if BILLING_ENABLED and job.get('user_id'):
        try:
            from sqlalchemy import select as _select
            from silentshorts.cloud.database import session as cloud_session
            from silentshorts.cloud.models import UserVideo
            from silentshorts.cloud import storage as _storage
            async with cloud_session() as s:
                vids = list((await s.execute(
                    _select(UserVideo).where(UserVideo.job_id == job_id)
                )).scalars())
            for v in vids:
                if v.clip_index is not None and v.clip_index < len(entries):
                    entries[v.clip_index]["download_url"] = _storage.presigned_get(
                        v.r2_key, expires=24 * 3600)
        except Exception as e:
            print(f"⚠️ Webhook R2 links failed for {job_id}: {e}")
    return entries


async def _deliver_webhook(url, body: bytes, secret):
    headers = {"Content-Type": "application/json", "User-Agent": "SilentShorts-Webhook/1.0"}
    if secret:
        headers["X-SilentShorts-Signature"] = _sign_webhook(body, secret)
    from silentshorts.api.security_utils import assert_public_url, UnsafeURLError
    loop = asyncio.get_event_loop()
    for attempt, delay in enumerate(WEBHOOK_RETRY_DELAYS, 1):
        if delay:
            await asyncio.sleep(delay)
        try:
            # Re-resolve on every attempt: the submit-time check is stale by now.
            await loop.run_in_executor(None, assert_public_url, url)
            async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT,
                                         follow_redirects=False) as client:
                resp = await client.post(url, content=body, headers=headers)
            if resp.status_code < 300:
                print(f"🪝 Webhook delivered to {url} (attempt {attempt})")
                return
            print(f"⚠️ Webhook attempt {attempt} to {url}: HTTP {resp.status_code}")
        except UnsafeURLError as e:
            print(f"🛑 Webhook URL no longer safe, dropping: {e}")
            return
        except Exception as e:
            print(f"⚠️ Webhook attempt {attempt} to {url} failed: {e}")
    print(f"❌ Webhook to {url} gave up after {len(WEBHOOK_RETRY_DELAYS)} attempts.")


async def _notify_job_webhook(job_id):
    """Fire the caller's webhook for a terminal job. Runs inside run_job_wrapper's
    finally AFTER the R2 archive, so durable links exist; the actual delivery
    (with its retry sleeps) is detached so the worker slot frees immediately."""
    job = jobs.get(job_id) or {}
    url = job.get('webhook_url')
    if not url or job.get('webhook_sent'):
        return
    job['webhook_sent'] = True
    completed = job.get('status') == 'completed'
    payload = {
        "event": "job.completed" if completed else "job.failed",
        "job_id": job_id,
        "status": job.get('status'),
        "clips": (await _webhook_clip_entries(job_id, job)) if completed else [],
    }
    if not completed:
        payload["error"] = _job_error_text(job.get('logs', []))[-500:]
    body = json.dumps(payload).encode()
    asyncio.create_task(_deliver_webhook(url, body, job.get('webhook_secret')))


async def _settle_reservation(job_id, job=None):
    if not BILLING_ENABLED:
        return
    job = job if job is not None else (jobs.get(job_id) or {})
    reservation_id = job.get('reservation_id')
    if not reservation_id:
        return
    try:
        if job.get('status') == 'completed':
            await cloud.metering.commit_reservation(reservation_id)
        else:
            await cloud.metering.release_reservation(reservation_id)
    except Exception as e:
        print(f"⚠️  Reservation settle error for {job_id}: {e}")

def _owned_by(record, uid: str) -> bool:
    owner = record.get('user_id') if isinstance(record, dict) else None
    return owner is not None and str(owner) == uid


def _rm_under(base_dir: str, relative: str):
    """Remove a file or directory, refusing anything that escapes ``base_dir``."""
    target = _safe_under(base_dir, relative)
    if not target or target == os.path.realpath(base_dir):
        return
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
    else:
        try:
            os.remove(target)
        except OSError:
            pass


_OWNER_DIR_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _purge_local_jobs_for_user(user_id) -> int:
    """Delete this user's working files and in-memory records from local disk.

    Called by cloud/account.py when an account is erased. The durable copies
    live on R2 and are deleted there; these are the working files on the API's
    own disk, which would otherwise sit around until the one-hour cleanup sweep
    — and thumbnails not even then, because that sweep skips their directory.

    Three stores, because each records ownership differently:
      - clip jobs: the ``.owner`` file every managed job writes, so jobs
        recovered from disk after a restart (no in-memory record) count too;
      - SaaSShorts jobs (``output/saas_<id>``): ``saas_jobs`` only, no marker
        file, so a restart loses the link and those age out on the sweep;
      - thumbnail sessions (``output/thumbnails/<id>`` plus the source video in
        ``uploads/``): likewise in-memory only.

    Blocking: rmtree over gigabytes of video. Callers must run it in a thread.
    """
    uid = str(user_id)
    removed = 0

    job_ids = {jid for jid, job in list(jobs.items()) if _owned_by(job, uid)}
    thumbs_dir_name = os.path.basename(THUMBNAILS_DIR)
    try:
        entries = os.listdir(OUTPUT_DIR)
    except OSError:
        entries = []
    for job_id in entries:
        # Never a job, and it backs a StaticFiles mount: deleting the directory
        # itself 500s every /thumbnails request until the process restarts.
        if job_id == thumbs_dir_name:
            continue
        try:
            with open(os.path.join(OUTPUT_DIR, job_id, ".owner")) as f:
                if f.read().strip() == uid:
                    job_ids.add(job_id)
        except OSError:
            continue

    for job_id in job_ids:
        _rm_under(OUTPUT_DIR, job_id)
        jobs.pop(job_id, None)
        # Source uploads are named "<job_id>_<filename>" (see /api/process).
        for path in glob.glob(os.path.join(UPLOAD_DIR, f"{glob.escape(job_id)}_*")):
            try:
                os.remove(path)
            except OSError:
                pass
        removed += 1

    for jid, job in list(saas_jobs.items()):
        if not _owned_by(job, uid):
            continue
        out = job.get('output_dir')
        # Only a SaaSShorts job folder, never a shared one it may have been pointed at.
        if out and os.path.basename(out).startswith("saas_"):
            _rm_under(OUTPUT_DIR, os.path.basename(out))
        saas_jobs.pop(jid, None)
        removed += 1

    # Slot-split library: uploaded clips and their thumbnails.
    if _OWNER_DIR_RE.match(uid):
        for base, rel in ((UPLOAD_DIR, f"slot_library/{uid}"),
                          (THUMBNAILS_DIR, f"slot_{uid}"),
                          (UPLOAD_DIR, f"tweet_card/{uid}"),
                          (THUMBNAILS_DIR, f"tweet_{uid}")):
            if os.path.isdir(os.path.join(base, rel)):
                _rm_under(base, rel)
                removed += 1

    for sid, sess in list(thumbnail_sessions.items()):
        if not _owned_by(sess, uid):
            continue
        # Generated thumbnails are served publicly at /thumbnails/<id>/... and
        # nothing else ever deletes them.
        _rm_under(THUMBNAILS_DIR, sid)
        video_path = sess.get('video_path')
        if video_path:
            _rm_under(UPLOAD_DIR, os.path.basename(video_path))
        thumbnail_sessions.pop(sid, None)
        removed += 1

    if removed:
        print(f"🗑️  Purged {removed} local work item(s) for erased user {uid}.")
    return removed


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Rehydrate finished jobs from disk before serving (survives restarts).
    _recover_jobs_from_disk()
    # Re-enqueue jobs that were mid-processing when we stopped (redeploy). Their
    # reservations must survive the orphan sweep so the resumed run can settle them.
    _resumed_reservation_ids = _resume_interrupted_jobs()
    # Deploy handover: claim the marker (any older instance sees it and drains),
    # keep watching it in case a newer one appears, keep looking for manifests
    # left behind, and drain instead of dying on docker stop.
    _write_instance_marker()
    _install_drain_signal_handler()
    asyncio.create_task(_handover_watch())
    asyncio.create_task(_resume_scan())
    # Start worker and cleanup
    worker_task = asyncio.create_task(process_queue())
    cleanup_task = asyncio.create_task(cleanup_jobs())
    if BILLING_ENABLED:
        await cloud.setup_async(app, keep_reservation_ids=_resumed_reservation_ids)
        # Account erasure lives in cloud/, which can't import app.py; hand it the
        # one thing only this module can do — wipe the local working files.
        cloud.account.register_local_purge(_purge_local_jobs_for_user)
        # Same arrangement for the watermark: when a user upgrades, cloud/videos
        # re-points their clips at the clean twins in R2 and hands us each
        # one so the working copy (and an open dashboard) follows.
        cloud.videos.register_local_unmark(_unmark_local_job)
        # Autopilot: watch connected YouTube channels for new videos. Paused
        # while this instance drains so only the new container submits jobs.
        if features.enabled("autopilot"):
            cloud.autopilot.start(app, is_active=lambda: not _draining)
        # Welcome / first-clip / win-back emails (cloud/lifecycle.py).
        if features.enabled("lifecycle_emails"):
            cloud.lifecycle.start(is_active=lambda: not _draining)
        # Nag on Telegram while the residential proxy is down/out of credits —
        # a single job-failure alert is easy to miss and ingest stays broken
        # until someone tops the balance up.
        asyncio.create_task(_alerts.proxy_watch_loop())
    if not BILLING_ENABLED:
        # Videos dropped in the import folder join the self-host library.
        asyncio.create_task(_slot_import_folder(*_slot_dirs_for(None)[:2]))
    bot_task = None
    if not BILLING_ENABLED and os.environ.get("TELEGRAM_INTAKE_TOKEN") and features.enabled("telegram"):
        # Self-host intake bot: polls Telegram, talks to this API over loopback.
        from silentshorts.integrations import telegram_bot
        bot_task = asyncio.create_task(
            telegram_bot.run_from_env(is_active=lambda: not _draining))
    yield
    # Cleanup (optional: cancel worker)
    if bot_task:
        bot_task.cancel()

app = FastAPI(lifespan=lifespan)

# Cloud mode: attach middleware + routers at import time (before the app serves).
if BILLING_ENABLED:
    cloud.setup_sync(app)

# MCP server (/mcp): the pipeline as agent-callable tools. Works in both modes —
# cloud requires an osk_ API key, self-host keeps BYOK (see mcp_server.py).
from silentshorts.api import mcp_server as _mcp_server
app.include_router(_mcp_server.router)

# Free public tools behind the /tools SEO pages: YouTube transcript (existing
# captions only, never the GPU) and the title/description/tag generator.
from silentshorts.api import free_tools as _free_tools
app.include_router(_free_tools.router)

# Built-in receiver for the intake bot's YouTube upload webhook (self-host only;
# 404 without N8N_WEBHOOK_SECRET or with billing). See docs/youtube-upload.md.
from silentshorts.integrations import youtube_upload as _youtube_upload
if features.enabled("youtube_upload"):
    app.include_router(_youtube_upload.router)

# Browser origins that may call the API directly. The dashboard normally does
# not need this: it uses relative URLs through the Vite/nginx proxy, which is
# same-origin. This list is for a dashboard served from somewhere else
# (VITE_API_URL). Cloud mode uses the configured origins. Self-host used to
# answer "*" with credentials, which let any web page the user opened read and
# drive the local API; it now allows the local dashboard origins, and
# ALLOWED_ORIGINS (comma separated, "*" to restore the old behavior) widens it.
_SELF_HOST_CORS_ORIGINS = [
    "http://localhost:5173", "http://127.0.0.1:5173",
    "http://localhost:5175", "http://127.0.0.1:5175",
    "http://localhost:8000", "http://127.0.0.1:8000",
]


def _cors_origins(billing: bool, env=None) -> list:
    if billing:
        return cloud.settings.allowed_origins
    raw = (env if env is not None else os.environ).get("ALLOWED_ORIGINS", "")
    configured = [o.strip() for o in raw.split(",") if o.strip()]
    return configured or list(_SELF_HOST_CORS_ORIGINS)


_cors_allowed = _cors_origins(BILLING_ENABLED)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_allowed,
    # Credentials with a wildcard origin lets every site act as the user.
    allow_credentials="*" not in _cors_allowed,
    allow_methods=["*"],
    allow_headers=["*"],
    # Without this the browser hides them from fetch(), so the clip download had
    # no total to measure against and could not show progress. Safelisted or not,
    # they only become readable to JS once they are named here.
    expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"],
)

# --- Who may read /videos and /thumbnails ------------------------------------
# A job id used to be the whole lock on a job's clips and on the untouched
# source sitting next to them. In cloud mode a request now needs one of:
#   * a path signature (?exp=&sig=, media_auth.sign_media_url): what the MCP
#     tools, the webhook payload and the API's download_url hand out;
#   * the owner's media token (?mt= or the os_media cookie, /api/media-token):
#     what the dashboard's <video>/<img> tags carry;
#   * the owner's own Authorization / X-API-Key header (agents, curl).
# Bare links to jobs older than MEDIA_LEGACY_CUTOFF keep working until
# MEDIA_LEGACY_UNTIL: those went out in webhooks and MCP answers before any of
# this existed. Self-host (no billing) stays open, as before.
_MEDIA_LEGACY_CUTOFF = media_auth.parse_instant(media_auth.MEDIA_LEGACY_CUTOFF)
_MEDIA_LEGACY_UNTIL = media_auth.parse_instant(media_auth.MEDIA_LEGACY_UNTIL)
# job_id -> (owner uid or None, created_at epoch or None, cached_at). Owners
# never change, so a hit is kept; a miss is re-asked after a minute (the
# Project row appears when the job completes).
_media_project_cache: Dict[str, tuple] = {}
_MEDIA_PROJECT_CACHE_MAX = 5000
_MEDIA_PROJECT_MISS_TTL = 60.0
_media_legacy_logged: set = set()


def _media_secret() -> str:
    if not BILLING_ENABLED:
        return ""
    return (_cloud_config.settings.jwt_secret or "") if _cloud_config else ""


def _write_owner_marker(directory: str, user_id) -> None:
    """``.owner`` sidecar: lets /videos (and the account purge) find the owner
    of a directory after a restart has emptied the in-memory stores."""
    if user_id is None:
        return
    # Callers join a client-influenced id onto OUTPUT_DIR or THUMBNAILS_DIR, so
    # the marker may only land in a direct child of one of those two: a "../x"
    # or absolute id must not plant ownership of somebody else's directory.
    real = os.path.realpath(directory)
    bases = (os.path.realpath(OUTPUT_DIR), os.path.realpath(THUMBNAILS_DIR))
    if os.path.dirname(real) not in bases or real in bases:
        print(f"⚠️ Refusing owner marker outside the output dirs: {os.path.basename(directory)!r}")
        return
    # Ownership is set once. A directory that already names another user keeps it.
    existing = _read_owner_marker(real)
    if existing is not None and existing != str(user_id):
        print(f"⚠️ Refusing to change the owner of {os.path.basename(real)}")
        return
    try:
        os.makedirs(real, exist_ok=True)
        with open(os.path.join(real, ".owner"), "w") as f:
            f.write(str(user_id))
    except OSError as e:
        print(f"⚠️ Could not write owner marker in {os.path.basename(directory)}: {e}")


def _is_uuid_id(value) -> bool:
    """Job, SaaSShorts and thumbnail-session ids are lowercase uuid4 strings."""
    return isinstance(value, str) and bool(_JOB_ID_RE.match(value))


def _require_job_id(job_id) -> None:
    """404 for an id that cannot be a job. Same answer as an unknown job, so
    a probe learns nothing."""
    if not _is_uuid_id(job_id):
        raise HTTPException(status_code=404, detail="Not found")


def _feature_on(name):
    """A route dependency: 503 with a plain message while the feature is switched off."""
    def check():
        if not features.enabled(name):
            raise HTTPException(503, f"{name} is turned off on this server")
    return check


def valid_job_id(job_id: str) -> None:
    """Route dependency: every ``/{job_id}`` path that reaches a job's files
    declares ``dependencies=[Depends(valid_job_id)]``, so a route cannot forget
    the check (an id like "pending" once matched another user's upload)."""
    _require_job_id(job_id)


async def _assert_disk_job_owner(request, job_id: str) -> None:
    """Owner check for a job this instance holds no in-memory record of (it
    finished on the other container during a deploy, or memory was swept):
    resolve the owner from ``.owner`` / the Project row, like /videos does."""
    if not BILLING_ENABLED:
        return
    owner = await _media_owner("videos", job_id)
    if owner is None:
        return
    user = await _user_from_request(request)
    if user is None or str(user.id) != owner:
        raise HTTPException(status_code=404, detail="Not found")


async def _claim_thumbnail_session_id(request, session_id) -> str:
    """The thumbnail session id the caller may use: their own existing one, or
    a fresh server-minted id when the client sent none or a malformed one (the
    id becomes a directory name, so only uuid4 strings are accepted)."""
    session = thumbnail_sessions.get(session_id) if session_id else None
    if session is not None:
        await _assert_job_owner(request, session)
        return session_id
    if not _is_uuid_id(session_id):
        return str(uuid.uuid4())
    if BILLING_ENABLED:
        disk_owner = _read_owner_marker(os.path.join(THUMBNAILS_DIR, session_id))
        if disk_owner is not None:
            caller = await _owner_id(request)
            if caller is None or str(caller) != disk_owner:
                raise HTTPException(status_code=404, detail="Not found")
    return session_id


def _read_owner_marker(directory: str) -> Optional[str]:
    try:
        with open(os.path.join(directory, ".owner")) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _evict_oldest_half(cache: dict) -> None:
    """Drop the older half of a ``{key: (..., cached_at)}`` cache. Clearing it
    outright sent every cached owner back to the database in one burst."""
    for key, _ in sorted(cache.items(), key=lambda kv: kv[1][2])[:len(cache) // 2]:
        cache.pop(key, None)


async def _media_project(job_id: str):
    """(owner, created_at) of the Project row for ``job_id``, cached."""
    now = time.time()
    hit = _media_project_cache.get(job_id)
    if hit is not None and (hit[0] is not None or now - hit[2] < _MEDIA_PROJECT_MISS_TTL):
        return hit[0], hit[1]
    owner = created = None
    if BILLING_ENABLED and _JOB_ID_RE.match(job_id or ""):
        try:
            from sqlalchemy import select
            from silentshorts.cloud.models import Project
            from silentshorts.cloud import database as cloud_db
            async with cloud_db.session() as s:
                row = (await s.execute(
                    select(Project.user_id, Project.created_at).where(Project.job_id == job_id)
                )).first()
            if row is not None:
                owner = str(row[0])
                created = row[1].timestamp() if row[1] is not None else None
        except Exception as e:
            print(f"⚠️ /videos owner lookup failed: {e}")
            return None, None
    if len(_media_project_cache) >= _MEDIA_PROJECT_CACHE_MAX:
        _evict_oldest_half(_media_project_cache)
    _media_project_cache[job_id] = (owner, created, now)
    return owner, created


async def _media_owner(kind: str, segment: str) -> Optional[str]:
    """The user who owns ``/<kind>/<segment>/...``, or None if nobody we know."""
    def _uid(record):
        owner = record.get("user_id") if isinstance(record, dict) else None
        return str(owner) if owner is not None else None

    if kind == "thumbnails":
        owner = _uid(thumbnail_sessions.get(segment))
        return owner or _read_owner_marker(os.path.join(THUMBNAILS_DIR, segment))
    owner = _uid(jobs.get(segment))
    if owner is None and segment.startswith("saas_"):
        owner = _uid(saas_jobs.get(segment[len("saas_"):]))
    if owner is None:
        owner = _read_owner_marker(os.path.join(OUTPUT_DIR, segment))
    if owner is None:
        owner, _ = await _media_project(segment)
    return owner


async def _media_legacy_ok(segment: str) -> bool:
    """A bare link to a job made before signing existed, inside the grace."""
    if _MEDIA_LEGACY_UNTIL is None or time.time() >= _MEDIA_LEGACY_UNTIL:
        return False
    if _MEDIA_LEGACY_CUTOFF is None:
        return False
    owner, created = await _media_project(segment)
    return owner is not None and created is not None and created < _MEDIA_LEGACY_CUTOFF


def _media_denied():
    return HTTPException(status_code=403, detail=(
        "This media link is missing its signature or has expired. Fetch a fresh "
        "link (get_job_status / list_clips, or GET /api/status/{job_id} and use "
        "download_url), or send your API key in the Authorization header."))


async def _authorize_media(kind: str, path: str, scope) -> None:
    """``authorize`` hook of the /videos and /thumbnails mounts."""
    secret = _media_secret()
    if not secret:
        return
    request = Request(scope)
    params = request.query_params
    cleaned = path.replace("\\", "/").strip("/")
    sig = params.get("sig")
    if sig and media_auth.verify_path_signature(f"{kind}/{cleaned}", params.get("exp"), sig, secret):
        return
    segment = cleaned.split("/", 1)[0]
    owner = await _media_owner(kind, segment)
    if owner is not None:
        for candidate in (params.get("mt"), request.cookies.get(media_auth.MEDIA_COOKIE_NAME)):
            if candidate and media_auth.verify_user_token(candidate, secret) == owner:
                return
        if request.headers.get("authorization") or request.headers.get("x-api-key"):
            user = await _user_from_request(request)
            if user is not None and str(user.id) == owner:
                return
    if kind == "videos" and await _media_legacy_ok(segment):
        if segment not in _media_legacy_logged and len(_media_legacy_logged) < 10000:
            _media_legacy_logged.add(segment)
            print(f"🔓 Unsigned /videos link to a pre-signing job served ({segment[:8]}…)")
        return
    raise _media_denied()


def _signed_media_url(url_path: str, base: str = "") -> str:
    """A ``/videos`` or ``/thumbnails`` path, signed when there is a secret,
    absolute when ``base`` is given. Unchanged in self-host."""
    secret = _media_secret()
    if not secret:
        return f"{base.rstrip('/')}{url_path}" if base and url_path.startswith("/") else url_path
    return media_auth.sign_absolute_url(base, url_path, secret)


@app.post("/api/media-token")
async def issue_media_token(request: Request):
    """A short-lived token for the caller's own media, for the places that
    cannot send a header: the dashboard appends it to /videos and /thumbnails
    URLs (``mt=``) and also gets it as an HttpOnly cookie on this host."""
    secret = _media_secret()
    if not secret:
        return {"token": None, "expires_in": None}
    user = await _user_from_request(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    ttl = media_auth.MEDIA_TOKEN_TTL_SECONDS
    token = media_auth.mint_user_token(user.id, secret, ttl)
    response = JSONResponse({"token": token, "expires_in": ttl,
                             "expires_at": int(time.time()) + ttl})
    public = os.environ.get("PUBLIC_API_URL", "")
    response.set_cookie(media_auth.MEDIA_COOKIE_NAME, token, max_age=ttl, path="/",
                        httponly=True, samesite="lax",
                        secure=public.startswith("https://") or request.url.scheme == "https")
    return response


# Mount static files for serving videos. A miss under /videos/<job_id>/ first
# tries to bring the job back from R2 (see restoring_static.py): the players
# of a reopened project used to 404 while the transcript requests were still
# restoring it. Late-bound lambda: the restorer is defined further down.
from silentshorts.api.restoring_static import RestoringStaticFiles
from silentshorts.api import media_auth
app.mount("/videos", RestoringStaticFiles(
    directory=OUTPUT_DIR,
    guard=_media_guard,
    authorize=lambda path, scope: _authorize_media("videos", path, scope),
    restorer=lambda job_id: _restore_for_public_path(job_id)), name="videos")

# Mount static files for serving thumbnails
THUMBNAILS_DIR = os.path.join(OUTPUT_DIR, "thumbnails")
os.makedirs(THUMBNAILS_DIR, exist_ok=True)
# Same allowlist as /videos: images only, never a session's scratch files.
app.mount("/thumbnails", RestoringStaticFiles(
    directory=THUMBNAILS_DIR, guard=media_auth.is_servable,
    authorize=lambda path, scope: _authorize_media("thumbnails", path, scope)), name="thumbnails")


def _safe_under(base_dir: str, user_rel_path: str) -> Optional[str]:
    """Resolve ``user_rel_path`` under ``base_dir`` and reject path traversal.

    Returns the absolute path only if it stays inside ``base_dir`` (after
    following ``..``); otherwise None. Used to sanitize client-supplied file
    references so ``../../.env`` can't escape the output directories.
    """
    base = os.path.realpath(base_dir)
    target = os.path.realpath(os.path.join(base, user_rel_path))
    if target == base or target.startswith(base + os.sep):
        return target
    return None

class ProcessRequest(BaseModel):
    url: str

# Masks user:password credentials embedded in any URL (e.g. the residential
# proxy URL that yt-dlp echoes in its verbose debug output) before the line is
# ever printed to the server console or stored in the job log.
_CREDENTIAL_URL_RE = re.compile(r'(\w+://)[^:/@\s]+:[^@/\s]+@')


def _scrub_secrets(line: str, secrets=()) -> str:
    """Mask proxy credentials and the given exact values (a job's user keys)."""
    for s in secrets:
        line = line.replace(s, "***")
    return _CREDENTIAL_URL_RE.sub(r'\1***:***@', line)


# Cloud users don't need (and shouldn't see) implementation details: the ingest
# plumbing (proxy / downloader / cookies) OR which AI model powers it, token
# usage and cost. These are dropped from the client view even when the line is
# emoji-prefixed. Never applied under DEBUG_LOGS (local dev sees everything).
_SENSITIVE_LOG_RE = re.compile(
    # Ingest plumbing
    r'proxy|yt[-_ ]?dlp|youtube-?dl|cookie|residential|po[_ ]?token'
    r'|player_client|extractor|\bdownload|descarg'
    # AI model / provider / cost / pipeline internals
    r'|gemini|openai|anthropic|\bflash\b|\bmodel\b|token|thinking'
    r'|\bcost\b|\$\s*[0-9]|scoring window|shortlist',
    re.IGNORECASE,
)


class _TimedLog(list):
    """A job's log lines plus the time each one arrived (``.times``).

    The dashboard used to stamp every line with the time it was RENDERED, so
    all of them showed the same clock and it changed on every poll.
    """

    def __init__(self, lines=()):
        super().__init__(lines)
        self.times = [time.time()] * len(self)

    def append(self, line):
        super().append(line)
        self.times.append(time.time())

    def extend(self, lines):
        lines = list(lines)
        super().extend(lines)
        self.times.extend([time.time()] * len(lines))


def _visible_logs_timed(logs):
    """(lines, times) to surface to the client; see _visible_logs."""
    times = getattr(logs, "times", None)
    if times is not None and len(times) != len(logs):
        times = None
    if not BILLING_ENABLED or DEBUG_LOGS:
        return list(logs), list(times) if times is not None else None
    from silentshorts.api.log_view import friendly_logs_timed
    pairs = friendly_logs_timed(logs, times)
    return [p[0] for p in pairs], ([p[1] for p in pairs] if times is not None else None)


def _visible_logs(logs):
    """Logs to surface to the client.

    Self-host (BILLING off) shows the full pipeline output so people running
    their own instance can debug. Cloud shows a curated whitelist view
    (log_view.friendly_logs): plain progress for normal users — transcription
    percentage, clip counters — with no file paths, model names or pipeline
    internals.

    DEBUG_LOGS=true forces the full output even under billing — for local dev
    where you run in paid mode but still want the raw logs.
    """
    if not BILLING_ENABLED or DEBUG_LOGS:
        return logs
    from silentshorts.api.log_view import friendly_logs
    return friendly_logs(logs)


def enqueue_output(out, job_id):
    """Reads output from a subprocess and appends it to jobs logs."""
    # The user's own keys sit in the job env; a child that prints one (an SDK
    # error echoing a request) must not put it in the log, the server output
    # or the webhook error text built from the log.
    secrets = (jobs.get(job_id) or {}).get('user_secrets', ())
    try:
        for line in iter(out.readline, b''):
            decoded_line = _scrub_secrets(line.decode('utf-8', errors='replace').strip(), secrets)
            if decoded_line:
                # Internal marker from main.py's downloader, not a log line.
                # Internal marker: a clip finished its whole chain and this is
                # the file to serve for it. Consumed here like PROXY_BYTES so it
                # never reaches the user's log.
                if decoded_line.startswith("CLIP_READY "):
                    try:
                        _, index, filename = decoded_line.split(" ", 2)
                        if job_id in jobs:
                            jobs[job_id].setdefault('ready_files', {})[int(index)] = filename
                    except ValueError:
                        pass
                    continue
                if decoded_line.startswith("JOB_CPU "):
                    # Internal marker: the job's CPU time (main.py, at exit).
                    print(f"📊 [job-cpu] {job_id} {decoded_line[8:]}")
                    continue
                if decoded_line.startswith("PROXY_BYTES="):
                    try:
                        if job_id in jobs:
                            # A range job downloads twice (audio, pieces): sum.
                            jobs[job_id]['proxy_bytes'] = (jobs[job_id].get('proxy_bytes') or 0) \
                                + int(decoded_line.split("=", 1)[1])
                    except ValueError:
                        pass
                    continue
                if decoded_line.startswith("PROXY_ROUTE="):
                    # Which download attempt won and why the free ones failed;
                    # persisted at job end (cloud/proxy_ledger). Not shown to clients.
                    try:
                        from silentshorts.cloud import proxy_ledger as _pl
                        route = _pl.parse_route_line(decoded_line)
                        if route is not None and job_id in jobs:
                            jobs[job_id]['proxy_route'] = _pl.merge_routes(
                                jobs[job_id].get('proxy_route'), route)
                    except Exception:
                        pass
                    continue
                print(f"📝 [Job Output] {decoded_line}")
                if job_id in jobs:
                    jobs[job_id]['logs'].append(decoded_line)
    except Exception as e:
        print(f"Error reading output for job {job_id}: {e}")
    finally:
        out.close()

def _job_nice():
    """Niceness for a job process and everything it starts (ffmpeg, ASR...).

    A job is batch work: when the host is short of CPU it should yield to the
    API answering a user, editor renders included, which run in this process
    at the normal priority. JOB_NICE=0 turns it off."""
    try:
        return max(0, min(19, int(os.environ.get("JOB_NICE", "10"))))
    except ValueError:
        return 10


def _child_env(env, nt=None):
    """Job child env. A piped Windows stdout defaults to cp1252 and main.py
    prints emoji, which would kill the job with UnicodeEncodeError."""
    env = dict(env)
    if os.name == "nt" if nt is None else nt:
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _lower_priority():
    n = _job_nice()
    if n:
        os.nice(n)


def _job_encode_env(env):
    """Job env plus the NVENC encode cap that bin/ffmpeg enforces.

    JOB_NVENC_SLOTS (default 4) job encodes at once on the card, host-wide:
    the lock files live on the shared output/ volume, so both containers of a
    deploy handover count against the same slots. Only job processes get it;
    editor renders in this process stay uncapped, like JOB_NICE. 0 turns it
    off."""
    env = dict(env)
    slots = os.environ.get("JOB_NVENC_SLOTS", "4").strip()
    if os.name == "nt":  # slots use fcntl locks, POSIX only
        return env
    env["NVENC_SLOTS"] = slots if slots.isdigit() else "4"
    env["NVENC_LOCK_DIR"] = os.path.abspath(OUTPUT_DIR)
    return env


async def _paid_proxy_budget_exceeded() -> bool:
    """Today's per-GB proxy budget (PAID_PROXY_DAILY_MB) is spent. Cloud only;
    fails open like proxy_ledger.budget_exceeded itself."""
    if not BILLING_ENABLED:
        return False
    try:
        from silentshorts.cloud import proxy_ledger as _pl
        return bool(await _pl.budget_exceeded())
    except Exception:
        return False


async def run_job(job_id, job_data):
    """Executes the subprocess for a specific job."""

    cmd = job_data['cmd']
    env = _child_env(_job_encode_env(job_data['env']))
    if await _paid_proxy_budget_exceeded():
        # The daily paid-proxy budget ran out while this job was queued.
        env.pop("PROXY_URL", None)
    output_dir = job_data['output_dir']
    if job_data.get('cancel_requested'):
        return  # cancelled between the dispatch and here: never started
    
    jobs[job_id]['status'] = 'processing'
    jobs[job_id]['started_at'] = time.time()
    jobs[job_id]['logs'].append("Job started by worker.")
    print(f"🎬 [run_job] Executing command for {job_id}: {' '.join(cmd)}")
    
    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, # Merge stderr to stdout
            env=env,
            cwd=os.getcwd(),
            preexec_fn=_lower_priority if os.name != "nt" else None,
        )
        _job_processes[job_id] = process
        
        # We need to capture logs in a thread because Popen isn't async
        t_log = threading.Thread(target=enqueue_output, args=(process.stdout, job_id))
        t_log.daemon = True
        t_log.start()
        
        # Async wait for process with incremental updates
        start_wait = time.time()
        last_heartbeat = time.time()
        killed = False
        while process.poll() is None:
            if job_data.get('cancel_requested') and not killed:
                # Cancelled before the endpoint could see the process.
                killed = True
                await asyncio.get_event_loop().run_in_executor(None, _kill_job_process, process)
            try:
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                # Shutting down: stop the child so it cannot keep writing into
                # the job dir while the next instance resumes the same job.
                try:
                    process.kill()
                except Exception:
                    pass
                raise
            if time.time() - last_heartbeat >= HEARTBEAT_EVERY:
                _touch_manifest(job_id)
                last_heartbeat = time.time()
            
            # Check for partial results every 2 seconds
            # Look for metadata file
            try:
                json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
                if json_files:
                    target_json = json_files[0]
                    # Read metadata (it might be being written to, so simple try/except or just read)
                    # Use a lock or just robust read? json.load might fail if file is partial.
                    # Usually main.py writes it once at start (based on my review).
                    if os.path.getsize(target_json) > 0:
                        with open(target_json, 'r') as f:
                            data = json.load(f)
                            
                        base_name = os.path.basename(target_json).replace('_metadata.json', '')
                        clips = data.get('shorts', [])
                        cost_analysis = data.get('cost_analysis')
                        
                        # Check which clips actually exist on disk
                        # Only clips main.py has announced as finished. It names
                        # the file itself, so a clip shows up WITH its hook and
                        # captions instead of as the bare reframe, and it is never
                        # served while ffmpeg is still writing it. A clip whose
                        # marker never arrives (it failed) simply stays hidden
                        # until the job ends and the result is rebuilt from disk.
                        ready_files = (jobs.get(job_id) or {}).get('ready_files') or {}
                        ready_clips = []
                        for i, clip in enumerate(clips):
                             clip_filename = ready_files.get(i)
                             if not clip_filename:
                                 continue
                             clip_path = os.path.join(output_dir, clip_filename)
                             if os.path.exists(clip_path) and os.path.getsize(clip_path) > 0:
                                 clip['video_url'] = f"/videos/{job_id}/{clip_filename}"
                                 ready_clips.append(clip)
                        
                        if ready_clips:
                             jobs[job_id]['result'] = {'clips': ready_clips, 'cost_analysis': cost_analysis}
            except Exception as e:
                # Ignore read errors during processing
                pass

        returncode = process.returncode

        if job_data.get('cancel_requested'):
            job_data['status'] = 'cancelled'
            return
        if returncode == 0:
            jobs[job_id]['status'] = 'completed'
            jobs[job_id]['logs'].append("Process finished successfully.")
            
            # Self-host: silent AWS S3 backup. Cloud mode stores to R2 instead
            # (see _archive_managed_job), so skip the redundant/paid AWS upload.
            if not BILLING_ENABLED and features.enabled("s3_backup"):
                loop = asyncio.get_event_loop()
                loop.run_in_executor(None, upload_job_artifacts, output_dir, job_id)
            
            # Find result JSON
            json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
            if not json_files:
                # Backward-compat rescue if outputs were written to OUTPUT_DIR root
                if _relocate_root_job_artifacts(job_id, output_dir):
                    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
            if json_files:
                target_json = json_files[0] 
                with open(target_json, 'r') as f:
                    data = json.load(f)
                
                # Enhance result with video URLs
                base_name = os.path.basename(target_json).replace('_metadata.json', '')
                clips = data.get('shorts', [])
                cost_analysis = data.get('cost_analysis')

                rendered, missing = _clips_actually_rendered(
                    job_id, output_dir, base_name, clips)
                if not rendered:
                    # Nothing to hand over: fail the job so _settle_reservation
                    # releases the minutes instead of committing them.
                    jobs[job_id]['status'] = 'failed'
                    jobs[job_id]['logs'].append(
                        "No clips could be rendered from this video.")
                else:
                    if missing:
                        jobs[job_id]['logs'].append(
                            f"⚠️ {missing} of {len(clips)} clips failed to render.")
                    jobs[job_id]['result'] = {'clips': rendered, 'cost_analysis': cost_analysis}
            else:
                 jobs[job_id]['status'] = 'failed'
                 jobs[job_id]['logs'].append("No metadata file generated.")
        else:
            jobs[job_id]['status'] = 'failed'
            jobs[job_id]['logs'].append(_scrub_secrets(f"Process failed with exit code {returncode}"))
            
    except Exception as e:
        if job_data.get('cancel_requested'):
            job_data['status'] = 'cancelled'
            return
        jobs[job_id]['status'] = 'failed'
        # Exception text can embed URLs with credentials (e.g. the proxy URL
        # inside a yt-dlp/httpx error) — scrub before it reaches client logs.
        jobs[job_id]['logs'].append(_scrub_secrets(f"Execution error: {str(e)}"))
    finally:
        _job_processes.pop(job_id, None)


# --- Cancelling a job -----------------------------------------------------------
_job_processes: Dict[str, Any] = {}   # job id -> the Popen of its running main.py
_CANCELLED_FILE = ".cancelled"


def _is_cancelled(job_id) -> bool:
    return (jobs.get(job_id) or {}).get('status') == 'cancelled'


def _descendant_pids(pid):
    """Every process below ``pid`` (POSIX ``ps``), children first."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    children = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in found:
                found.append(child)
                todo.append(child)
    return found


def _kill_job_process(process):
    """Stop a job's main.py and what it started (ffmpeg, yt-dlp). The child
    shares the API's process group (Ctrl-C and the drain rely on that), so the
    tree is walked instead of killing a group."""
    if os.name == "nt":
        with suppress(Exception):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                           capture_output=True, timeout=30)
        with suppress(Exception):
            process.kill()
        return
    tree = _descendant_pids(process.pid)  # before they lose their parent
    with suppress(Exception):
        process.kill()
    # shortcut: a child started between the snapshot and the kill survives; fine for a user cancel.
    for pid in tree:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
async def _probe_youtube_quality(url: str) -> dict:
    """Run quality_probe.py in a worker thread; {} on any failure (fail-open)."""
    def _run():
        try:
            proc = subprocess.run(
                [sys.executable, "-m", QUALITY_PROBE_MODULE, "--url", url],
                capture_output=True, timeout=75, env=child_env(), cwd=PROJECT_ROOT,
            )
            return json.loads(proc.stdout.decode(errors="replace").strip() or "{}")
        except Exception as e:
            print(f"⚠️ Quality probe failed ({e}); starting job without gate.")
            return {}

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _run)


async def _validate_source_url(url: str):
    """400 unless ``url`` is safe to hand to yt-dlp: http(s) on a globally
    routable host (security_utils) and, on YouTube, one video rather than a
    search / playlist / channel page (yt_clients). The download and the
    metering probe check the same things again; this is the one in front of
    the quality probe, which used to have none."""
    from silentshorts.api.security_utils import assert_public_url, UnsafeURLError
    from silentshorts.pipeline.yt_clients import youtube_non_video_reason
    try:
        await asyncio.get_event_loop().run_in_executor(None, assert_public_url, url)
    except UnsafeURLError as e:
        raise HTTPException(status_code=400, detail=f"This URL can't be processed: {e}")
    reason = youtube_non_video_reason(url)
    if reason:
        raise HTTPException(status_code=400, detail=(
            f"This link is {reason}. Paste the link of one video "
            "(youtube.com/watch?v=... or youtu.be/...)."))


async def _quality_gate(url: str, force_low: bool):
    """Run the pre-flight probe: raises 400 for a too-short source, returns
    the needs_confirmation response for a low-resolution one, else None."""
    probe = await _probe_youtube_quality(url)
    # Hard reject, no confirm-and-retry: a too-short source fails the same
    # way on every retry, so letting the user force it just burns the job.
    source_duration = int(probe.get("duration") or 0)
    if MIN_SOURCE_SECONDS > 0 and 0 < source_duration < MIN_SOURCE_SECONDS:
        _reject_short_source(source_duration)
    max_height = int(probe.get("max_height") or 0)
    if not force_low and QUALITY_GATE_MIN_HEIGHT > 0 \
            and 0 < max_height < QUALITY_GATE_MIN_HEIGHT:
        print(f"⚠️ Quality gate: only {max_height}p available for {url} — asking user first.")
        return JSONResponse({
            "needs_confirmation": True,
            "quality_check": {
                "max_height": max_height,
                "min_height": QUALITY_GATE_MIN_HEIGHT,
                "cookies_invalid": bool(probe.get("cookies_invalid")),
            },
        })
    return None


async def _drop_unstarted_job(reservation_id, job_output_dir):
    """Undo a submission refused after its minutes were reserved."""
    _end_submission(os.path.basename(str(job_output_dir or "").rstrip(os.sep)))
    if reservation_id:
        try:
            await _metering.release_reservation(reservation_id)
        except Exception as e:
            print(f"⚠️ Could not release reservation {reservation_id}: {e}")
    shutil.rmtree(job_output_dir, ignore_errors=True)


def _media_duration_seconds(path: str) -> float:
    """Container duration via ffprobe; 0.0 on any failure (fail-open)."""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, timeout=30)
        return float(proc.stdout.decode().strip() or 0)
    except Exception:
        return 0.0


def _reject_short_source(duration: float):
    raise HTTPException(status_code=400, detail=(
        f"This video is only {int(duration)}s long — clip generation needs at "
        f"least {MIN_SOURCE_SECONDS}s of material to cut from. It already is "
        f"short-form content."))


# Layouts the caller can let the renderer choose from, mapped to the env var
# each one is gated on. The renderer only ever picks between layouts that are
# switched on here.
#
# This is opt-in per job, not a detector running on every video, because the
# detection is not good enough to be trusted unprompted: measured over the
# 48-clip corpus, routing every video through the on-screen-content check fixed
# 13 clips and spoiled 13 others (talking heads and corner tickers demoted to a
# layout they do not need). Asking the person who knows what they uploaded costs
# them one click and removes that whole class of error. It is also what OpusClip
# does — its "applicable auto layout" panel lets the user pick which layouts the
# AI may apply.
LAYOUT_ENV = {
    "split": "SPLIT_LAYOUT",          # two speakers stacked
    "screencast": "SCREENCAST_LAYOUT",  # slides/screen share over the speaker
    "speaker_cut": "SPEAKER_CUT",     # hard cuts to whoever is talking
    "punch_in": "PUNCH_IN",           # small push on the clip's beats
    "tweet_card": "TWEET_CARD",       # clip in a tweet-style card over a blurred backdrop
}

# Stacking and cutting both need to know who is speaking.
LAYOUT_IMPLIES = {
    "split": ["SPEAKER_SIGNAL"],
    "speaker_cut": ["SPEAKER_SIGNAL"],
}


# --------------------------------------------------------------------------- #
# Agent uploads: a two-step path for callers that hold a video FILE, not a URL
# (an MCP client handed the file by the user). POST reserves an id and returns
# a PUT URL; the client streams the raw bytes there with no auth beyond the
# unguessable id (so `curl -T` works from any agent runtime); /api/process then
# takes the upload_id. Files live in UPLOAD_DIR under the same retention sweep
# as every other source upload, and the owner recorded at POST is checked at
# process time so a leaked id cannot start a job on someone else's account.
# --------------------------------------------------------------------------- #
pending_uploads: Dict[str, Dict] = {}
# Unconsumed slots are gone after this; a consumed one becomes the job's
# input and follows the job's own retention instead.
UPLOAD_TTL_SECONDS = int(os.environ.get("UPLOAD_TTL_SECONDS", str(6 * 3600)))


def _sweep_pending_uploads(now=None):
    """Expire agent upload slots older than UPLOAD_TTL_SECONDS (file included).
    Returns the ids removed. Called from the cleanup loop; pure enough to test."""
    now = now or time.time()
    gone = []
    for uid, slot in list(pending_uploads.items()):
        if now - slot["created"] > UPLOAD_TTL_SECONDS:
            pending_uploads.pop(uid, None)
            try:
                os.remove(slot["path"])
            except OSError:
                pass
            gone.append(uid)
    return gone


def _take_pending_upload(upload_id, user_id):
    """The completed upload for this caller, or an HTTPException."""
    slot = pending_uploads.get(upload_id)
    if not slot or (BILLING_ENABLED and slot.get("user_id") != user_id):
        raise HTTPException(status_code=404, detail="Unknown or expired upload_id")
    if not slot.get("complete") or not os.path.exists(slot["path"]):
        raise HTTPException(status_code=409, detail="Upload not received yet: PUT the video to upload_url first")
    return slot


def layout_env(requested):
    """Env overrides for the layouts this job allows. Unknown names are ignored
    rather than rejected: a newer dashboard must not break an older API.

    The special value "auto" hands the choice to Gemini (one call per video).
    It composes with explicit picks: layout_picker only ever adds, so asking for
    "auto,punch_in" means "decide the layout yourself, and punch in regardless".
    "none" is the opposite: it switches the picker OFF for this job even when
    the deployment runs with AUTO_LAYOUT=1, for the user who wants the plain
    single crop and nothing clever.
    """
    env = {}
    for name in requested or []:
        key = str(name).strip().lower()
        if key == "auto":
            env["AUTO_LAYOUT"] = "1"
            continue
        if key == "none":
            env["AUTO_LAYOUT"] = "0"
            continue
        var = LAYOUT_ENV.get(key)
        if not var:
            continue
        env[var] = "1"
        for extra in LAYOUT_IMPLIES.get(key, []):
            env[extra] = "1"
    return env


async def _tweet_card_scope(request):
    """(avatar_dir, profile_path, avatar_url_prefix) of the caller. Avatars sit
    under the authorised /thumbnails root with an ``.owner`` marker; the saved
    profile under uploads/, which is never served."""
    await require_managed_entitlement(request)
    owner = await _owner_id(request)
    if BILLING_ENABLED and owner is None:
        raise HTTPException(status_code=401, detail="Sign in to use the Tweet Card")
    key = slot_library.owner_key(owner)
    avatar_dir = os.path.join(THUMBNAILS_DIR, f"tweet_{key}")
    if owner is not None:
        _write_owner_marker(avatar_dir, owner)
    profile = os.path.join(UPLOAD_DIR, "tweet_card", key, "tweet_card_profile.json")
    return avatar_dir, profile, f"/thumbnails/tweet_{key}"


def _tweet_card_checked(raw, avatar_dir):
    """A per-job or profile config from the API, validated; HTTP 400 otherwise."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="tweet_card must be a JSON object")
    try:
        data = tweet_card_cfg.validate_untrusted(raw)
        tweet_card.boxes(tweet_card_cfg.parse(data))
    except tweet_card_cfg.ConfigError as e:
        raise HTTPException(status_code=400, detail=f"Invalid tweet_card config: {e}")
    avatar = (data.get("profile") or {}).get("avatar")
    if avatar and not os.path.isfile(os.path.join(avatar_dir, f"{avatar}.png")):
        raise HTTPException(status_code=400, detail="Invalid tweet_card config: profile.avatar: unknown avatar id")
    return data


async def _tweet_card_job_env(request, scope, job_config):
    """Env that hands a Tweet Card job the caller's saved profile, avatar
    folder and (validated) per-job config; the job merges them in that order."""
    avatar_dir, profile_path, _prefix = scope or await _tweet_card_scope(request)
    return {
        tweet_card_cfg.ENV_PROFILE_FILE: os.path.abspath(profile_path),
        tweet_card_cfg.ENV_AVATAR_DIR: os.path.abspath(avatar_dir),
        tweet_card_cfg.ENV_JOB: json.dumps(job_config) if job_config else "",
    }
def _job_view_from_disk(job_id):
    """What the disk says about a job this instance does not hold in memory.

    During a deploy handover a poll can land on either instance; the one that
    did not accept the job must still answer from the shared directory: a
    metadata JSON means completed (recovered like at startup), a manifest
    means the other instance has it (heartbeat) or will pick it up (queued).
    """
    job_path = os.path.join(OUTPUT_DIR, job_id)
    if not os.path.isdir(job_path):
        return None
    m = _read_manifest(job_id)
    if m is None:
        if glob.glob(os.path.join(job_path, "*_metadata.json")):
            _recover_jobs_from_disk()
            return jobs.get(job_id)
        return None
    alive = time.time() - float(m.get("heartbeat") or 0) < HEARTBEAT_STALE_AFTER
    owner = m.get("user_id")
    return {
        'status': 'processing' if alive else 'queued',
        'logs': _TimedLog(["♻️ The server was updated; your video continues on the new instance."]),
        'user_id': (int(owner) if isinstance(owner, str) and owner.isdigit() else owner),
        'result': None,
    }


def _with_download_urls(result):
    """The job result plus, per clip, a signed absolute ``download_url``: what
    an API caller hands to a downloader that cannot send its API key. A copy,
    never the live record (the dashboard keeps editing that one)."""
    secret = _media_secret()
    clips = (result or {}).get('clips') if isinstance(result, dict) else None
    if not secret or not clips:
        return result
    base = os.environ.get("PUBLIC_API_URL", "").rstrip("/")
    out = dict(result)
    out['clips'] = []
    for clip in clips:
        rel = clip.get('video_url') if isinstance(clip, dict) else None
        if isinstance(rel, str) and rel.startswith("/videos/"):
            clip = {**clip, 'download_url': _signed_media_url(rel, base)}
        out['clips'].append(clip)
    return out


def _presented_status(job_id, job):
    """A job we hold as 'queued' while draining is really the next instance's:
    if it has started it, say so instead of showing a queue that never moves."""
    if job.get('status') == 'queued' and _draining:
        m = _read_manifest(job_id)
        if m and _manifest_busy_elsewhere(m):
            return 'processing'
    return job['status']


@app.get("/api/status/{job_id}", dependencies=[Depends(valid_job_id)])
async def get_status(job_id: str, request: Request):
    job = jobs.get(job_id)
    if job is None:
        job = _job_view_from_disk(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    await _assert_job_owner(request, job)
    _logs_view = _visible_logs_timed(job['logs'])
    return {
        "status": _presented_status(job_id, job),
        "logs": _logs_view[0],
        # When each line arrived (epoch seconds, parallel to "logs"), or None.
        "log_times": _logs_view[1],
        "result": _with_download_urls(_mark_pruned_clips(job_id, job.get('result'))),
        # Position in line and a rough wait while the job is still queued.
        "queue": queue_snapshot(job_id),
        # Set when only the first part of the source was clipped (quota wall
        # offer), so the dashboard can say so next to the clips.
        "partial": job.get('partial'),
    }


def _locate_source_for_range(job_id: str, start=None, end=None):
    """``(path, piece_start)`` of the file to cut ``[start, end]`` (absolute
    source seconds) from; ``(None, 0.0)`` when none holds it.

    Upload jobs keep the source in uploads/{job_id}_*; legacy URL jobs keep the
    download in the job dir (--keep-original) under ``source_video``. A range
    job kept only padded pieces (``source_pieces``): the one holding the whole
    range is returned with its start, and times on it are source time minus
    that start. Without a range, the first piece stands for "a source exists".
    Either way it ages out with the normal retention caps.
    """
    # Job ids are uuid4 strings. Anything else is not a job: "pending" would
    # otherwise glob another user's reserved upload (pending_<id>_<name>), and
    # "../x" would walk out of OUTPUT_DIR.
    if not _is_uuid_id(job_id):
        return None, 0.0
    matches = [
        f for f in glob.glob(os.path.join(UPLOAD_DIR, f"{glob.escape(job_id)}_*"))
        if not os.path.basename(f).startswith(("thumb_", "pending_"))
    ]
    if matches:
        return matches[0], 0.0
    try:
        meta_files = glob.glob(os.path.join(OUTPUT_DIR, job_id, "*_metadata.json"))
        if meta_files:
            with open(meta_files[0], 'r') as f:
                meta = json.load(f)
            job_dir = os.path.join(OUTPUT_DIR, job_id)
            if meta.get('source_pieces'):
                from silentshorts.pipeline import source_ranges
                piece = source_ranges.pick_piece(
                    [p for p in meta['source_pieces']
                     if os.path.exists(os.path.join(job_dir, os.path.basename(p['file'])))],
                    start, end)
                if piece:
                    return os.path.join(job_dir, os.path.basename(piece['file'])), float(piece['start'])
                return None, 0.0
            name = meta.get('source_video')
            if name:
                candidate = os.path.join(job_dir, os.path.basename(name))
                if os.path.exists(candidate):
                    return candidate, 0.0
    except Exception:
        pass
    return None, 0.0


def _locate_source(job_id: str):
    """Find a job's source video on disk, or None (see _locate_source_for_range)."""
    return _locate_source_for_range(job_id)[0]


def _source_total_duration(job_id: str, source_path):
    """Seconds of the WHOLE source: what the file says, except for a range job,
    whose file is a piece and whose metadata remembers the source's length."""
    try:
        meta_files = glob.glob(os.path.join(OUTPUT_DIR, job_id, "*_metadata.json"))
        with open(meta_files[0], 'r') as f:
            meta = json.load(f)
        if meta.get('source_pieces') and meta.get('source_duration'):
            return float(meta['source_duration'])
        if meta.get('source_pieces'):
            return None
    except Exception:
        pass
    return _source_duration_seconds(source_path) if source_path else None


def _is_range_job(job_id: str) -> bool:
    try:
        with open(glob.glob(os.path.join(OUTPUT_DIR, job_id, "*_metadata.json"))[0]) as f:
            return bool(json.load(f).get('source_pieces'))
    except Exception:
        return False


def _segments_span(segments):
    return min(s['start'] for s in segments), max(s['end'] for s in segments)


# How long a signed source URL stays valid. Long enough to survive an editing
# session and a page reload, short enough that a link leaked through a log, a
# referer or a shared screenshot is dead by the time anyone tries it.
SOURCE_URL_TTL_SECONDS = int(os.environ.get("SOURCE_URL_TTL_SECONDS", "21600"))


def _source_signature(job_id: str, exp: int) -> str:
    """HMAC tying a job id to an expiry, keyed on the app's JWT secret."""
    secret = (_cloud_config.settings.jwt_secret if BILLING_ENABLED else "") or ""
    msg = f"{job_id}:{exp}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def _job_record(job_id: str):
    """The in-memory job record, or what the shared disk says about it."""
    return jobs.get(job_id) or _job_view_from_disk(job_id)


def _signed_source_url(job_id: str, start=None, end=None) -> str:
    """The URL to hand a `<video>` tag for this job's source.

    Every place that returns a source URL to the browser must go through here:
    a caller that builds the bare path instead ships a player that cannot
    authenticate, and the clip editor's source monitor 404s in cloud while
    working perfectly in self-host and in every test.
    """
    # start/end pick the piece of a range job; the signature covers the job only.
    span = f"&start={start:.3f}&end={end:.3f}" if start is not None and end is not None else ""
    if not BILLING_ENABLED:
        return f"/api/source/{job_id}" + (f"?{span[1:]}" if span else "")
    exp = int(time.time()) + SOURCE_URL_TTL_SECONDS
    return f"/api/source/{job_id}?exp={exp}&sig={_source_signature(job_id, exp)}{span}"
# --- Project restore (paid mode) --------------------------------------------
# Re-hydrates an archived project from R2 back into output/{job_id}/ so every
# edit endpoint works on it again. Restored files land with a fresh mtime, so
# the retention clock restarts; re-restoring after a purge is cheap.
_restore_locks: Dict[str, asyncio.Lock] = {}
# Job ids are uuid4 strings; anything else under /videos is not a job dir
# (thumbnails, stray probes) and must not reach the database.
_JOB_ID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


@app.post("/api/projects/{job_id}/restore", dependencies=[Depends(valid_job_id)])
async def restore_project(job_id: str, request: Request):
    if not BILLING_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")
    from sqlalchemy import select
    from silentshorts.cloud.auth import get_current_user_required
    from silentshorts.cloud.models import Project
    from silentshorts.cloud import database as cloud_db, storage as cloud_storage

    user = await get_current_user_required(request)
    async with cloud_db.session() as s:
        proj = (await s.execute(
            select(Project).where(Project.job_id == job_id)
        )).scalar_one_or_none()
    if proj is None or str(proj.user_id) != str(user.id):
        raise HTTPException(status_code=404, detail="Project not found")

    await _restore_job_files(job_id, proj, str(user.id))
    return {
        "job_id": job_id,
        "status": "completed",
        "result": jobs[job_id]['result'],
        "project_state": proj.state,
        "title": proj.title,
    }


async def _restore_job_files(job_id: str, proj, user_id: str) -> bool:
    """Bring a project's working files back from R2 and register the job.

    The ownership check is the caller's job: ``restore_project`` (the
    endpoint) verifies the session, ``_restore_for_public_path`` serves files
    that are public by job id anyway. Returns True when files were actually
    pulled, False on the idempotent fast path (everything already on disk).
    """
    from silentshorts.cloud import storage as cloud_storage

    pulled = False
    # Per-job lock: a double click must not download the project twice.
    lock = _restore_locks.setdefault(job_id, asyncio.Lock())
    async with lock:
        job_dir = os.path.join(OUTPUT_DIR, job_id)

        # Idempotent fast path: everything the project needs is already on disk.
        needed = {os.path.basename(proj.metadata_r2_key)}
        for c in (proj.state or {}).get("clips", []):
            for k in ("original_file", "server_file"):
                if c.get(k):
                    needed.add(c[k])
        if os.path.isdir(job_dir) and all(
            os.path.exists(os.path.join(job_dir, f)) for f in needed
        ):
            os.utime(job_dir, None)  # restart the retention clock
        else:
            prefix = cloud_storage.job_key(user_id, job_id, "")
            keys = await asyncio.to_thread(cloud_storage.list_keys, prefix)
            if not keys:
                raise HTTPException(status_code=502,
                                    detail="Project files are no longer available")
            # Download into a temp dir first so a partial failure never leaves a
            # half-restored job dir that the fast path would mistake for complete.
            tmp_dir = job_dir + ".restoring"
            shutil.rmtree(tmp_dir, ignore_errors=True)
            os.makedirs(tmp_dir, exist_ok=True)
            sem = asyncio.Semaphore(3)

            async def _download(key):
                fname = os.path.basename(key)
                if not fname:
                    return
                async with sem:
                    await asyncio.to_thread(
                        cloud_storage.download_file, key, os.path.join(tmp_dir, fname))

            try:
                await asyncio.gather(*(_download(k) for k in keys))
            except Exception as e:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise HTTPException(status_code=502, detail=f"Restore download failed: {e}")
            # Owner sidecar keeps the multi-tenant guard after a server restart.
            with open(os.path.join(tmp_dir, ".owner"), "w") as f:
                f.write(user_id)
            pulled = True
            if os.path.isdir(job_dir):
                for fname in os.listdir(tmp_dir):
                    shutil.move(os.path.join(tmp_dir, fname), os.path.join(job_dir, fname))
                shutil.rmtree(tmp_dir, ignore_errors=True)
                os.utime(job_dir, None)
            else:
                os.rename(tmp_dir, job_dir)

        # Register (or refresh) the in-memory job — same shape as
        # _recover_jobs_from_disk, so every edit endpoint works unchanged.
        json_files = glob.glob(os.path.join(job_dir, "*_metadata.json"))
        if not json_files:
            raise HTTPException(status_code=502, detail="Project metadata missing")
        with open(json_files[0], 'r') as f:
            data = json.load(f)
        base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
        clips = data.get('shorts', [])
        for i, clip in enumerate(clips):
            if not clip.get('video_url'):
                clip['video_url'] = (
                    f"/videos/{job_id}/"
                    f"{_canonical_clip_file(job_dir, base_name, i)}")
        if any(watermarked.is_marked(c.get("server_file") or "")
               for c in (proj.state or {}).get("clips", [])):
            watermarked.mark_job(job_dir)
        jobs[job_id] = {
            'status': 'completed',
            'logs': _TimedLog(["♻️ Project restored from your library."]),
            'output_dir': job_dir,
            'user_id': user_id,
            'result': {'clips': clips, 'cost_analysis': data.get('cost_analysis')},
        }
    if pulled:
        print(f"♻️  Restored {job_id} from the library (working files were gone).")
    return pulled


async def _restore_for_public_path(job_id: str) -> bool:
    """Restorer for the /videos mount: a miss under /videos/<job_id>/ pulls
    the project back from R2 for its owner. It only runs once the mount's
    authorize hook has accepted the request (a signature, the owner's media
    token or credentials), so it grants nothing new; it stops a reopened
    project's players from 404ing while the API side is still restoring it.
    True means "look again".
    """
    if not BILLING_ENABLED or not _JOB_ID_RE.match(job_id or ""):
        return False
    from sqlalchemy import select
    from silentshorts.cloud.models import Project
    from silentshorts.cloud import database as cloud_db
    async with cloud_db.session() as s:
        proj = (await s.execute(
            select(Project).where(Project.job_id == job_id)
        )).scalar_one_or_none()
    if proj is None:
        return False
    try:
        await _restore_job_files(job_id, proj, str(proj.user_id))
    except HTTPException as e:
        print(f"⚠️  /videos restore of {job_id} failed: {e.detail}")
        return False
    except Exception as e:
        print(f"⚠️  /videos restore of {job_id} failed: {e}")
        return False
    return True


async def _ensure_job_files(job_id: str, request: Request) -> bool:
    """Make a completed job usable again after its working files vanished.

    OUTPUT_DIR is not durable — a container restart or redeploy wipes it — so
    endpoints that read a job's files would 404 on a project the user can still
    see in their library. Pull it back from R2 on demand (same path as the
    explicit /restore), so editing keeps working instead of dead-ending.

    Returns True when the job is available afterwards. Never raises: callers
    keep their own 404s for jobs that genuinely don't exist.
    """
    job_dir = os.path.join(OUTPUT_DIR, job_id)
    if job_id in jobs and glob.glob(os.path.join(job_dir, "*_metadata.json")):
        return True
    if not BILLING_ENABLED:
        return False
    try:
        await restore_project(job_id, request)
        return True
    except HTTPException:
        return False
    except Exception as e:
        print(f"⚠️  Auto-restore failed for {job_id}: {e}")
        return False


from silentshorts.render.editor import VideoEditor
from silentshorts.render.subtitles import generate_srt, generate_ass, burn_subtitles, generate_srt_from_video, CAPTION_PRESETS
from silentshorts.render.hooks import add_hook_to_video
from silentshorts.render.translate import translate_video, get_supported_languages
from silentshorts.render.thumbnail import (analyze_video_for_titles, refine_titles, generate_thumbnail,
                       generate_youtube_description, extract_face_frames)


class CaptionWordIn(BaseModel):
    """One user-edited caption word, clip-relative ms — the same shape the
    /transcript endpoint hands the subtitle modal."""
    text: str
    startMs: int
    endMs: int


class SubtitleRequest(BaseModel):
    job_id: str
    clip_index: int
    position: str = "bottom" # top, middle, bottom
    font_size: int = 16
    font_name: str = "Verdana"
    font_color: str = "#FFFFFF"
    border_color: str = "#000000"
    border_width: int = 2
    bg_color: str = "#000000"
    bg_opacity: float = 0.0
    style: str = "classic"  # classic (uniform color) or karaoke (word highlight)
    highlight_color: str = "#FFD700"
    effect: str = "none"  # none | glow | pop | box (karaoke only)
    base_opacity: float = 1.0  # opacity of non-active words (dimmed modern look)
    uppercase: bool = False
    reveal: bool = False  # karaoke: words appear as they are spoken
    shadow: int = 0  # karaoke: drop shadow depth, 0-6
    # Words per line, as a character budget (1 = one word at a time). None
    # keeps the generator's defaults, which is what old clients send.
    max_chars: Optional[int] = None
    max_duration: Optional[float] = None
    # Named look (subtitles.CAPTION_PRESETS); any field sent explicitly
    # alongside it overrides that field of the preset.
    preset: Optional[str] = None
    input_filename: Optional[str] = None
    # User-edited caption words. When present, the burn uses them VERBATIM
    # instead of regenerating from the stored transcript — without this, text
    # edits in the modal were silently discarded on the server render path.
    words: Optional[List[CaptionWordIn]] = None


# --- Clip editor: EDL + re-render ---

# The editor ships the WHOLE source transcript, not a window around the clip:
# the point of the source track is extending a cut into material the clip never
# covered, and you cannot pick a new in-point from words you were not sent.
# Cost is about 7 KB of JSON per minute of speech, fetched once per editor open.


def _source_duration_seconds(path):
    """Probe a video's duration; None when it can't be read."""
    try:
        import cv2
        cap = cv2.VideoCapture(path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        cap.release()
        # OpenCV reports -1/-1 for files it can't read — a naive truthiness
        # check would turn that into a phantom 1.0s duration.
        if fps > 0 and frames > 0:
            return round(frames / fps, 3)
    except Exception:
        pass
    return None


def _clip_recipe_parts(clip):
    """(segments, canonical_range) for a clip — synthesized from the flat
    start/end for clips that were never recut."""
    recipe = clip.get('recipe') or {}
    fallback = {"start": float(clip.get('start', 0) or 0),
                "end": float(clip.get('end', 0) or 0)}
    segments = recipe.get('segments') or [dict(fallback)]
    canonical_range = recipe.get('canonical_range') or dict(fallback)
    return segments, canonical_range


# Manual framing -> reframe-engine strategy. 'full' shows the whole source
# frame (WIDE: no side-cropping, blurred filler bands); 'track' forces the
# subject-tracking crop. Anything non-auto needs the retained source video.
_FRAMING_STRATEGIES = {"auto": None, "full": "WIDE", "track": "TRACK"}


# One lock per job (same pattern as _restore_locks): rerenders on the same job
# share metadata.json and the canonical files, so they must not interleave.
_rerender_locks: Dict[str, asyncio.Lock] = {}

# Scene-listing builds write stable preview/thumbnail names per job; serialize
# them so overlapping editor opens don't tear each other's files.
_scenes_locks: Dict[str, asyncio.Lock] = {}
# --- Slot split: uploaded clips as a half of the stack (item 10) ---------------
# Not exposed to MCP/agents: the dashboard's "Split with clip" panel only.
SLOT_UPLOAD_MAX_MB = int(os.environ.get("SLOT_UPLOAD_MAX_MB", "500"))
SLOT_UPLOAD_MAX_SECONDS = float(os.environ.get("SLOT_UPLOAD_MAX_SECONDS", "600"))
SLOT_LIBRARY_MAX_ITEMS = int(os.environ.get("SLOT_LIBRARY_MAX_ITEMS", "30"))
_slot_library_lock = asyncio.Lock()


SLOT_LIBRARY_IMPORT_DIR = os.environ.get("SLOT_LIBRARY_IMPORT_DIR") or os.path.join(
    PROJECT_ROOT, "split_library")


def _slot_dirs_for(owner):
    key = slot_library.owner_key(owner)
    return (os.path.join(UPLOAD_DIR, "slot_library", key),
            os.path.join(THUMBNAILS_DIR, f"slot_{key}"), f"/thumbnails/slot_{key}")


async def _slot_store(video_dir, thumb_dir, path, ext, name):
    """Validate a video file and move it into the library (``path`` is moved
    only on success). The trust boundary: the extension and any client MIME
    prove nothing, so the bytes, ffprobe and the duration decide."""
    if not slot_library.sniff_container(path):
        raise HTTPException(status_code=415, detail="This file is not a video.")
    loop = asyncio.get_event_loop()
    try:
        w, h, duration, has_audio = await loop.run_in_executor(None, slot_split.probe_video, path)
    except slot_split.SlotError as e:
        raise HTTPException(status_code=415, detail=str(e))
    if not 0 < duration <= SLOT_UPLOAD_MAX_SECONDS:
        raise HTTPException(status_code=413, detail=f"Clips must be at most {SLOT_UPLOAD_MAX_SECONDS:.0f}s long.")
    async with _slot_library_lock:
        if len(slot_library.list_items(video_dir)) >= SLOT_LIBRARY_MAX_ITEMS:
            raise HTTPException(status_code=409, detail=f"The library holds at most {SLOT_LIBRARY_MAX_ITEMS} clips. Delete one first.")
        return await loop.run_in_executor(
            None, slot_library.add, video_dir, thumb_dir, path, ext, name[:120],
            {"width": w, "height": h, "duration": round(duration, 2), "has_audio": has_audio})


def _slot_copy_nofollow(src, dst, limit):
    """Copy a regular file without following a symlink at ``src``; False when
    it is not a regular file or is over ``limit`` bytes."""
    import stat
    fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return False
        with os.fdopen(os.dup(fd), "rb") as f, open(dst, "wb") as out:
            shutil.copyfileobj(f, out, 1024 * 1024)
        return True
    finally:
        os.close(fd)


async def _slot_import_folder(video_dir, thumb_dir, import_dir=None):
    """Import the videos placed in SLOT_LIBRARY_IMPORT_DIR: regular files
    directly in it (no subdirectories, no symlinks), named by their stem.
    A valid file leaves the folder; an invalid one stays and is reported by
    name only."""
    import_dir = import_dir or SLOT_LIBRARY_IMPORT_DIR
    imported, skipped = [], []
    try:
        entries = sorted(os.scandir(import_dir), key=lambda e: e.name)
    except OSError:
        return {"imported": imported, "skipped": skipped}
    limit = SLOT_UPLOAD_MAX_MB * 1024 * 1024
    for entry in entries:
        ext = os.path.splitext(entry.name)[1].lower()
        if entry.name.startswith(".") or ext not in slot_library.ALLOWED_EXTENSIONS:
            continue
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            skipped.append(entry.name)
            continue
        os.makedirs(video_dir, exist_ok=True)
        tmp = os.path.join(video_dir, f".tmp_{uuid.uuid4().hex}")
        try:
            if not await asyncio.get_event_loop().run_in_executor(
                    None, _slot_copy_nofollow, entry.path, tmp, limit):
                skipped.append(entry.name)
                continue
            await _slot_store(video_dir, thumb_dir, tmp, ext, os.path.splitext(entry.name)[0])
            os.remove(entry.path)
            imported.append(entry.name)
        except (HTTPException, OSError) as e:
            print(f"Slot import skipped {entry.name}: {getattr(e, 'detail', e)}")
            skipped.append(entry.name)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return {"imported": imported, "skipped": skipped}
import httpx


def _post_video_blocking(url, headers, data, file_path, filename, timeout):
    """Multipart POST of a video to Upload-Post. Blocking: call it through
    asyncio.to_thread from a request handler, never inline."""
    with open(file_path, "rb") as f:
        files = {"video": (filename, f.read(), "video/mp4")}
    with httpx.Client(timeout=timeout) as client:
        return client.post(url, headers=headers, data=data, files=files)


# YouTube refuses a title over 100 characters; the Gemini title is not bounded.
YOUTUBE_TITLE_MAX = 100


def youtube_title(title) -> str:
    """``title`` cut to YouTube's limit, on a word boundary when there is one."""
    t = " ".join(str(title or "").split())
    if len(t) <= YOUTUBE_TITLE_MAX:
        return t
    cut = t[:YOUTUBE_TITLE_MAX]
    space = cut.rfind(" ")
    return (cut[:space] if space >= YOUTUBE_TITLE_MAX // 2 else cut).rstrip(" ,.;:-")


# Posts through the managed Upload-Post account, per owner: monotonic times of
# the last hour, and (owner, UTC day) -> count for the free plan's daily cap.
# In memory: a restart forgets them, which only ever errs in the user's favour.
_social_post_times: dict = {}
_social_post_days: dict = {}


async def _check_social_post_rate(request):
    """429 past SOCIAL_POSTS_PER_HOUR (any plan) or SOCIAL_POSTS_PER_DAY_FREE
    (free plan). Cloud only; counts the post being attempted."""
    if not BILLING_ENABLED:
        return
    user = await _user_from_request(request)
    if user is None:
        return
    key = str(user.id)
    now = time.monotonic()
    times = _social_post_times.setdefault(key, [])
    times[:] = [t for t in times if now - t < 3600]
    if len(times) >= _cloud_config.SOCIAL_POSTS_PER_HOUR:
        raise HTTPException(status_code=429, detail=(
            f"You have sent {len(times)} posts in the last hour, the most allowed. "
            "Please wait a few minutes and try again."))
    if user.plan == "free":
        today = datetime.now(timezone.utc).date().isoformat()
        for k in [k for k in _social_post_days if k[1] != today]:
            _social_post_days.pop(k, None)
        used = _social_post_days.get((key, today), 0)
        if used >= _cloud_config.SOCIAL_POSTS_PER_DAY_FREE:
            raise HTTPException(status_code=429, detail=(
                f"The free plan posts up to {_cloud_config.SOCIAL_POSTS_PER_DAY_FREE} clips a day. "
                f"The limit resets at midnight UTC; paid plans have no daily limit: {upgrade_url('post_limit')}"))
        _social_post_days[(key, today)] = used + 1
    times.append(now)
def _cloud_cfg():
    """cloud.config: plain env-backed constants, importable with billing off."""
    from silentshorts.cloud import config as _cfg
    return _cfg


def _check_text_length(value, limit, field):
    if value and limit > 0 and len(value) > limit:
        raise HTTPException(status_code=413, detail=(
            f"The {field} is {len(value)} characters long; the limit is {limit}."))


# State for SaaSShorts jobs (separate from video processing jobs)
saas_jobs: Dict[str, Dict] = {}


# --- Route modules (split out of this file; included last) ---
from silentshorts.api.routes import social_analytics as _social_analytics  # noqa: E402
app.include_router(_social_analytics.router)
from silentshorts.api.routes import saas_gallery as _saas_gallery  # noqa: E402
app.include_router(_saas_gallery.router)
from silentshorts.api.routes import saasshorts as _saasshorts  # noqa: E402
app.include_router(_saasshorts.router)
from silentshorts.api.routes import thumbnail_studio as _thumbnail_studio  # noqa: E402
app.include_router(_thumbnail_studio.router)
from silentshorts.api.routes import social_post as _social_post  # noqa: E402
app.include_router(_social_post.router)
from silentshorts.api.routes import translate as _translate  # noqa: E402
app.include_router(_translate.router)
from silentshorts.api.routes import overlays as _overlays  # noqa: E402
app.include_router(_overlays.router)
from silentshorts.api.routes import render_proxy as _render_proxy  # noqa: E402
app.include_router(_render_proxy.router)
from silentshorts.api.routes import slot_split as _slot_split  # noqa: E402
app.include_router(_slot_split.router)
from silentshorts.api.routes import manual_framing as _manual_framing  # noqa: E402
app.include_router(_manual_framing.router)
from silentshorts.api.routes import clip_editor as _clip_editor  # noqa: E402
app.include_router(_clip_editor.router)
from silentshorts.api.routes import source_media as _source_media  # noqa: E402
app.include_router(_source_media.router)
from silentshorts.api.routes import publish_queue as _publish_queue  # noqa: E402
app.include_router(_publish_queue.router)
from silentshorts.api.routes import process as _process  # noqa: E402
app.include_router(_process.router)
from silentshorts.api.routes import tweet_card as _tweet_card  # noqa: E402
app.include_router(_tweet_card.router)
from silentshorts.api.routes import uploads as _uploads  # noqa: E402
app.include_router(_uploads.router)
from silentshorts.api.routes import system as _system  # noqa: E402
app.include_router(_system.router)
from silentshorts.api.routes import jobs as _jobs  # noqa: E402
app.include_router(_jobs.router)
