import os
from silentshorts.selection import llm_backend
import re
import sys
import uuid
import subprocess
import threading
import json
import shutil
import glob
import time
import math
import functools
import asyncio
import signal
from datetime import datetime, timedelta
from dotenv import load_dotenv
from typing import Any, Dict, Optional, List
from contextlib import asynccontextmanager, suppress
from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from silentshorts.pipeline.s3_uploader import upload_job_artifacts
from silentshorts.render import recut
from silentshorts.selection import clip_selection, language_notes, manual_cut
from silentshorts.layouts import slot_library
from silentshorts.layouts import tweet_card, tweet_card_config as tweet_card_cfg
from silentshorts.layouts import slot_split
from silentshorts.layouts import layout_ranges
from silentshorts.api import idle
from silentshorts.api.media_files import is_servable
from silentshorts import features
from silentshorts.pipeline.jsonfile import write_json_atomic
from silentshorts.integrations import youtube_cookies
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
MAX_FILE_SIZE_MB = int(os.environ.get("MAX_FILE_SIZE_MB", "2048"))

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
# Short cannot yield 30-60s clips: Gemini returns nothing, the job
# runs for minutes and dies with "no usable clips".
MIN_SOURCE_SECONDS = int(os.environ.get("MIN_SOURCE_SECONDS", "45"))
# Pipeline children run as modules of the package, from the repository root.
JOB_MODULE = "silentshorts.pipeline.main"
QUALITY_PROBE_MODULE = "silentshorts.pipeline.quality_probe"

# Server credentials the pipeline subprocesses (main.py, quality_probe.py) never
# read: main.py and everything it imports use GEMINI_API_KEY / LLM_* / the
# proxies / YOUTUBE_COOKIES. A child that runs yt-dlp and ffmpeg on arbitrary
# URLs and files has no business holding the bot token or the storage keys.
CHILD_ENV_DENYLIST = frozenset({
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_INTAKE_TOKEN", "TELEGRAM_CHAT_ID",
    "N8N_WEBHOOK_SECRET",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
    "ELEVENLABS_API_KEY",
    # No longer read by the app, but an older .env may still hold them.
    "DATABASE_URL", "POSTGRES_PASSWORD", "JWT_SECRET",
    "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
    "SMTP_USER", "SMTP_PASSWORD", "GOOGLE_CLIENT_SECRET", "AGENTLEDGER_API_KEY",
    "MANAGED_UPLOAD_POST_API_KEY", "MANAGED_GEMINI_API_KEY", "UPLOAD_POST_API_KEY",
    "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "OPENPANEL_CLIENT_SECRET",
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

# Job/file retention (issue #46): 24h, so a finished project is not deleted under
# someone who never touched their env. The OUTPUT_MAX_GB / UPLOADS_MAX_GB caps
# above already bound the disk.
JOB_RETENTION_SECONDS = int(os.environ.get("JOB_RETENTION_SECONDS", "86400"))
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


_USER_SECRET_RE = re.compile(r"[\x21-\x7e]{8,256}")


def _user_secret(request: Request, header: str) -> Optional[str]:
    """A caller-supplied key from ``header`` if it is shaped like one, else None.
    Never echoed: the value only ever reaches a job's env or a provider call."""
    value = (request.headers.get(header) or "").strip()
    return value if _USER_SECRET_RE.fullmatch(value) else None


async def resolve_gemini(request: Request) -> Optional[str]:
    """The Gemini key for a request: the ``X-Gemini-Key`` header, else the env."""
    header = request.headers.get("X-Gemini-Key")
    if header:
        return header
    return os.environ.get("GEMINI_API_KEY")


def gemini_missing_error():
    """The 4xx when no Gemini key could be resolved."""
    return HTTPException(status_code=400, detail="Missing X-Gemini-Key header")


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


def source_cut(source_range, duration_s=0.0):
    """The cut for a chosen range, or None for the whole video. ``duration_s`` 0
    means the source was not probed (a URL), so an open end runs to the end of
    whatever is downloaded."""
    chosen = plan_source_range(duration_s / 60.0, source_range)
    if chosen is None:
        return None
    minutes = max(1, int((chosen["end_seconds"] - chosen["start_seconds"]) // 60))
    return {"processed_minutes": minutes,
            "total_minutes": max(minutes, int(duration_s // 60)), **chosen, "chosen": True}
def _apply_source_cut(env, partial):
    """Put a partial job's cut in the main.py env (MAX_SOURCE_MINUTES, and
    SOURCE_START_SECONDS for a chosen range), or clear it.

    A chosen range is cut to its exact length, not to rounded-down minutes.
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

# Application State
job_queue = asyncio.Queue()
jobs: Dict[str, Dict] = {}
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
    queued_ids = [j for j in job_queue._queue
                  if (jobs.get(j) or {}).get('status') == 'queued']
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


def _enqueue_job(job_id: str):
    job_queue.put_nowait(job_id)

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
    canonical name from disk — restore after a restart, the
    download bundle — must therefore resolve to the newest derived file, or
    clips silently lose their captions (or their recut) on a restart.
    """
    clean = f"{base_name}_clip_{index + 1}.mp4"
    try:
        # subtitled_*_{clean} also matches subtitled_<ts>_recut_<ts>_{clean}
        # and subtitled_<ts>_hooked_<ts>_{clean}, i.e. captioned recuts and
        # captioned hooks; the bare recut_/hooked_/hook_ patterns cover
        # derivations that shipped uncaptioned (hook_ is the legacy manual-
        # hook prefix, kept so old jobs still resolve).
        derived = (glob.glob(os.path.join(output_dir, f"subtitled_*_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"recut_*_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"hooked_*_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"hook_{clean}"))
                   # The music layer is made last, on top of any of them.
                   + glob.glob(os.path.join(output_dir, f"music_*_{clean}"))
                   + glob.glob(os.path.join(output_dir, f"wm_*{clean}")))
    except Exception:
        derived = []
    if not derived:
        return clean
    # Highest timestamp wins — that's the most recent styling.
    return os.path.basename(max(derived, key=os.path.getmtime))


def _clip_layout(clean_path, clip):
    """How a clip is laid out: what its last render saved, else the sidecar of
    the clean clip (the pipeline does not always write it to the metadata)."""
    return clip.get('layout_ranges') or layout_ranges.read(clean_path)


def _clips_actually_rendered(job_id, output_dir, base_name, clips):
    """Keep only the clips whose file is really on disk. Returns (kept, missing).

    The metadata JSON is written BEFORE any clip renders, and main.py's worker
    pool swallows a per-clip exception (it only prints "❌ Clip N failed") and
    still exits 0. So ``shorts`` is what Gemini promised, not what ffmpeg
    produced, and ``_canonical_clip_file`` happily returns the name of a file
    that was never written.

    Handing those back as delivered clips let a job that rendered NOTHING be
    marked completed, with clips whose only existence was a title.

    Trust the disk, not the promise.
    """
    # main.py announces the file it actually finished for each clip
    # (CLIP_READY, printed after the whole reframe/hook/caption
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
        clip['layout_ranges'] = _clip_layout(
            os.path.join(output_dir, f"{base_name}_clip_{i + 1}.mp4"), clip)
        kept.append(clip)
    return kept, len(clips) - len(kept)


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
    while True:
        m = re.match(r'^(?:hooked_\d+_|hook_)(.+)$', filename)
        if not m or not os.path.exists(os.path.join(output_dir, m.group(1))):
            return filename
        filename = m.group(1)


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
            continue  # in flight (interrupted): resume, not recover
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
                clip['layout_ranges'] = _clip_layout(
                    os.path.join(job_path, f"{base_name}_clip_{i + 1}.mp4"), clip)
            cancelled = os.path.exists(os.path.join(job_path, _CANCELLED_FILE))
            jobs[job_id] = {
                'status': 'cancelled' if cancelled else 'completed',
                'logs': _TimedLog(["♻️ Job recovered from disk after server restart."]),
                'output_dir': job_path,
                'result': {'clips': clips, 'cost_analysis': data.get('cost_analysis')},
            }
            recovered += 1
        except Exception as e:
            print(f"⚠️ Could not recover job {job_id}: {e}")
    if recovered:
        print(f"♻️  Recovered {recovered} completed job(s) from disk.")


# --- Restart and resume ------------------------------------------------------
# Jobs live in memory. Each running job keeps a small manifest in its folder;
# when the server stops mid-job the manifest stays, and the next start runs the
# job again. Bounded by MAX_RESUME_ATTEMPTS so a video that reliably crashes
# the worker cannot loop forever.
_RESUME_FILE = ".resume.json"
MAX_RESUME_ATTEMPTS = 2

_stopping = False                    # stop signal received: a job that dies now
                                     # was interrupted, it did not fail
_running_jobs: set = set()           # job ids with a live subprocess here


def _manifest_path(job_id):
    return os.path.join(OUTPUT_DIR, job_id, _RESUME_FILE)


GPU_WAIT_SECONDS = 5
GPU_MAX_WAIT = 960
# Free VRAM a new job needs before it starts. A job peaks at ~4-6 GB while it
# transcribes; starting one on a nearly full card is what made NVENC and
# TransNetV2 of the jobs already running fail with CUDA OOM. 0 disables.
GPU_MIN_FREE_MB = int(os.environ.get("GPU_MIN_FREE_MB", "4500"))
_gpu_free_cache = {"at": 0.0, "mb": None}


def _gpu_free_mb():
    """Free memory on GPU 0 in MiB, or None when there is no nvidia-smi (CPU
    host): then only the job count limits."""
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


def gpu_has_room(running: int, free_mb) -> bool:
    """Whether the card has memory for one more job. Jobs differ by an order of
    magnitude in memory, which the job count cannot see. With nothing running
    the job always starts, so a card held by something outside our control can
    never stall the queue.
    """
    if running == 0 or GPU_MIN_FREE_MB <= 0 or free_mb is None:
        return True
    return free_mb >= GPU_MIN_FREE_MB


async def _wait_for_gpu():
    """Hold a new job until the card has GPU_MIN_FREE_MB free. Bounded: past
    GPU_MAX_WAIT the job starts anyway rather than wait forever."""
    waited = 0
    loop = asyncio.get_event_loop()
    while waited < GPU_MAX_WAIT:
        free_mb = await loop.run_in_executor(None, _gpu_free_mb)
        if gpu_has_room(len(_running_jobs), free_mb):
            return
        if not waited:
            print(f"⏳ Holding the next job: {free_mb} MiB GPU free (needs {GPU_MIN_FREE_MB}).")
        await asyncio.sleep(GPU_WAIT_SECONDS)
        waited += GPU_WAIT_SECONDS


_bot_task = None


def start_queue() -> None:
    """Start the Telegram bot, which owns the publish queue; without a bot the queue,
    its upload scheduler and the Drive watcher run alone, once a Google account or an
    upload webhook (n8n) is set up. Does nothing when they already run."""
    global _bot_task
    if _bot_task and not _bot_task.done():
        return
    _bot_task = None
    from silentshorts.integrations import google_accounts
    if not (os.environ.get("TELEGRAM_INTAKE_TOKEN") or os.environ.get("N8N_UPLOAD_WEBHOOK_URL")
            or google_accounts.connected()):
        return
    from silentshorts.integrations import telegram_bot
    if telegram_bot.queue_only(os.environ):
        _bot_task = asyncio.create_task(telegram_bot.run_queue_only(lambda: not _stopping))
    elif os.environ.get("TELEGRAM_INTAKE_TOKEN") and features.enabled("telegram"):
        _bot_task = asyncio.create_task(telegram_bot.run_from_env(is_active=lambda: not _stopping))


def _busy() -> bool:
    """Work a restart would interrupt: a job, an edit or an upload to YouTube."""
    from silentshorts.integrations import publish_queue
    return (any(j.get('status') in ('queued', 'processing') for j in jobs.values())
            or any(lock.locked() for locks in (_rerender_locks, _scenes_locks) for lock in locks.values())
            or publish_queue.working())


def _flag_stop_signals():
    """Set ``_stopping`` before uvicorn handles the signal: systemd signals the
    job processes at the same moment, and they must not be recorded as failed."""
    def on_signal(signum, frame, previous):
        global _stopping
        _stopping = True
        if callable(previous):
            previous(signum, frame)
        else:
            raise KeyboardInterrupt

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, functools.partial(on_signal, previous=signal.getsignal(sig)))
        except ValueError:  # not the main thread (tests)
            return


# Keys a caller sent with the request, and the YouTube cookies (which Settings can
# change while a job is being submitted): never written to disk with a job.
_REQUEST_SECRETS = frozenset({"GEMINI_API_KEY", "TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET",
                              "YOUTUBE_COOKIES"})


def _job_options(env):
    """What this job set on top of the server's environment (layout, hook, card,
    language...), so a resumed job renders the same thing."""
    return {k: v for k, v in env.items()
            if os.environ.get(k) != v and k not in _REQUEST_SECRETS}


def _write_resume_manifest(job_id, cmd, webhook_url=None, webhook_secret=None,
                           base_url=None, partial=None, options=None):
    try:
        with open(_manifest_path(job_id), "w") as f:
            json.dump({
                "cmd": cmd, "attempts": 0,
                # The caller's webhook must survive a restart: a pipeline that
                # relies on the callback would otherwise hang forever on a job
                # that resumed fine.
                "webhook_url": webhook_url,
                "webhook_secret": webhook_secret,
                "base_url": base_url,
                # A resumed job downloads the source again, so the cut must
                # travel with it.
                "partial": partial,
                "options": options or {},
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


def _resume_interrupted_jobs() -> None:
    """Re-enqueue jobs that were mid-processing when the server last stopped.

    Runs once at startup, after _recover_jobs_from_disk. A job that keeps
    dying (MAX_RESUME_ATTEMPTS) is dropped instead of looping forever.
    """
    try:
        entries = os.listdir(OUTPUT_DIR)
    except FileNotFoundError:
        return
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

        if job_id in jobs:
            continue  # already ours (queued, running or recovered)
        attempts = int(m.get("attempts", 0)) + 1
        if attempts > MAX_RESUME_ATTEMPTS:
            print(f"🛑 Job {job_id} exceeded {MAX_RESUME_ATTEMPTS} resume attempts — giving up.")
            _clear_resume_manifest(job_id)
            continue

        # The manifest holds no keys: the environment is rebuilt from ours, plus
        # the choices made for this job.
        env = {**child_env(), **(m.get("options") or {})}
        partial = m.get("partial")
        _apply_source_cut(env, partial)
        m["attempts"] = attempts
        try:
            with open(manifest_path, "w") as f:
                json.dump(m, f)
        except Exception:
            pass

        jobs[job_id] = {
            'status': 'queued',
            'logs': _TimedLog([f"♻️ Resuming your video after a restart (attempt {attempts})."]),
            'cmd': _current_job_cmd(m.get("cmd")),
            'env': env,
            'output_dir': job_path,
            'partial': partial or None,
            'webhook_url': m.get("webhook_url"),
            'webhook_secret': m.get("webhook_secret"),
            'base_url': m.get("base_url"),
        }
        _enqueue_job(job_id)
        resumed += 1
    if resumed:
        print(f"♻️  Re-enqueued {resumed} interrupted job(s) after restart.")


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


# A job dir older than JOB_RETENTION_SECONDS can still be alive: it may wait
# in the queue or render for a long time, and the sweeps must not delete it by
# age alone. A manifest pins its dir for at most this long, so one nobody will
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


# Per-clip protection (the Telegram bot's scheduled uploads):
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
    metadata /api/status rebuilds from, ``.cancelled`` and the
    sidecar. Returns the bytes freed. Idempotent. Refuses (frees nothing) when
    a kept clip cannot be resolved to a file on disk: never guess at deletion."""
    clips = _job_clips_view(job_id)
    keep = {_KEEP_FILE, _CANCELLED_FILE}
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
            # under the cap.
            _enforce_output_size_cap()
            _enforce_uploads_size_cap()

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
            job_id = await job_queue.get()
            if _is_cancelled(job_id):
                # Cancelled while waiting in line: it never starts.
                job_queue.task_done()
                continue

            # Acquire semaphore slot (waits if max jobs are running)
            _admitting.add(job_id)
            await concurrency_semaphore.acquire()
            await _wait_for_gpu()
            _admitting.discard(job_id)
            if _stopping or _is_cancelled(job_id):  # stopping: the manifest brings it back
                concurrency_semaphore.release()
                job_queue.task_done()
                continue
            print(f"🔄 Acquired slot for job: {job_id}")
            _running_jobs.add(job_id)

            # Process in background task to not block the loop (allowing other slots to fill)
            asyncio.create_task(run_job_wrapper(job_id))
            
        except Exception as e:
            print(f"❌ Queue dispatch error: {e}")
            await asyncio.sleep(1)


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


async def run_job_wrapper(job_id):
    """Wrapper to run job and release semaphore"""
    # Keep the record itself: run_job writes its status into this same dict.
    job = jobs.get(job_id)
    interrupted = False
    started = time.monotonic()
    try:
        if job:
            await run_job(job_id, job)
            if job.get('status') == 'completed':
                _record_job_duration(time.monotonic() - started)
    except asyncio.CancelledError:
        # The server is shutting down. Not a failure: the manifest stays on
        # disk and the next start resumes the job.
        interrupted = True
    except Exception as e:
         print(f"❌ Job wrapper error {job_id}: {e}")
    finally:
        if interrupted or (_stopping and job and job.get('status') not in ('completed', 'cancelled')):
            _running_jobs.discard(job_id)
            concurrency_semaphore.release()
            job_queue.task_done()
            print(f"♻️ Server stopping: {job_id} resumes on the next start.")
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
        # state, so drop the resume manifest. It only survives if the server
        # was stopped mid-run, which is exactly when we want to resume.
        _clear_resume_manifest(job_id)
        await _notify_job_webhook(job_id)
        # Always release semaphore and mark queue task done
        _running_jobs.discard(job_id)
        concurrency_semaphore.release()
        job_queue.task_done()
        print(f"✅ Released slot for job: {job_id}")


# --- Automatic retry of transient failures ----------------------------------
# A job that dies of a passing condition (a full GPU, an NVENC session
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
    return bool(job and job.get('status') == 'failed' and not _stopping
                and int(job.get('auto_retries') or 0) < AUTO_RETRY_LIMIT
                and job.get('cmd') and is_transient_failure(job.get('logs')))


def _clean_for_retry(output_dir):
    """Drop the half-made outputs of a failed run; keep the source, the
    transcript checkpoint (the retry skips transcription) and manifest."""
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
                       "Retrying it automatically.")
    _clean_for_retry(job.get('output_dir') or os.path.join(OUTPUT_DIR, job_id))
    print(f"🔁 Auto-retry {job['auto_retries']}/{AUTO_RETRY_LIMIT} for {job_id} "
          f"in {AUTO_RETRY_DELAY_SECONDS:.0f}s.")

    async def _later():
        await asyncio.sleep(AUTO_RETRY_DELAY_SECONDS)
        if job_id in jobs and jobs[job_id].get('status') == 'queued':
            _enqueue_job(job_id)

    asyncio.create_task(_later())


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
    """The payload's clip list, with absolute URLs."""
    base = (job.get('base_url') or os.environ.get("PUBLIC_API_URL", "")).rstrip("/")
    clips = (job.get('result') or {}).get('clips') or []
    entries = []
    for i, clip in enumerate(clips):
        rel = clip.get('video_url') or ""
        entries.append({
            "index": i,
            "title": clip.get('title') or clip.get('video_title_for_youtube_short'),
            "video_url": _absolute_url(rel, base),
        })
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
    """Fire the caller's webhook for a terminal job. The delivery (with its retry
    sleeps) is detached so the worker slot frees immediately."""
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    youtube_cookies.load()  # before any job environment is built
    # Rehydrate finished jobs from disk before serving (survives restarts).
    _recover_jobs_from_disk()
    _resume_interrupted_jobs()
    _flag_stop_signals()
    # Start worker and cleanup
    worker_task = asyncio.create_task(process_queue())
    cleanup_task = asyncio.create_task(cleanup_jobs())
    asyncio.create_task(idle.watch(_busy))
    # Videos dropped in the import folder join the library.
    asyncio.create_task(_slot_import_folder(*_slot_dirs()[:2]))
    from silentshorts.api import clip_music
    asyncio.create_task(clip_music.import_folder())
    start_queue()
    yield
    # Cleanup (optional: cancel worker)
    if _bot_task:
        _bot_task.cancel()

app = FastAPI(lifespan=lifespan)
app.add_middleware(idle.Activity)

# MCP server (/mcp): the pipeline as agent-callable tools.
from silentshorts.api import mcp_server as _mcp_server
app.include_router(_mcp_server.router)


# Built-in receiver for the intake bot's YouTube upload webhook (404
# without N8N_WEBHOOK_SECRET). See docs/youtube-upload.md.
from silentshorts.integrations import youtube_upload as _youtube_upload
if features.enabled("youtube_upload"):
    app.include_router(_youtube_upload.router)

# Browser origins that may call the API directly. The dashboard normally does
# not need this: it uses relative URLs through the Vite/nginx proxy, which is
# same-origin. This list is for a dashboard served from somewhere else
# (VITE_API_URL). Never "*" by default: that lets any web page the user opens
# read and drive the local API. ALLOWED_ORIGINS (comma separated) replaces it.
_LOCAL_CORS_ORIGINS = [
    "http://localhost:5173", "http://127.0.0.1:5173",
    "http://localhost:5175", "http://127.0.0.1:5175",
    "http://localhost:8000", "http://127.0.0.1:8000",
]


def _cors_origins(env=None) -> list:
    raw = (env if env is not None else os.environ).get("ALLOWED_ORIGINS", "")
    configured = [o.strip() for o in raw.split(",") if o.strip()]
    return configured or list(_LOCAL_CORS_ORIGINS)


_cors_allowed = _cors_origins()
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

def _is_uuid_id(value) -> bool:
    """Job ids are lowercase uuid4 strings."""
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


def _absolute_url(url_path: str, base: str = "") -> str:
    """``url_path`` with ``base`` in front, for consumers outside the dashboard."""
    return f"{base.rstrip('/')}{url_path}" if url_path.startswith("/") else url_path


class GuardedStaticFiles(StaticFiles):
    """Static files limited to deliverables: job folders also hold transcripts,
    manifests and metadata (see media_files.is_servable)."""

    async def get_response(self, path, scope):
        if not is_servable(path):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


app.mount("/videos", GuardedStaticFiles(directory=OUTPUT_DIR), name="videos")

# Tweet Card avatars and slot-library thumbnails.
THUMBNAILS_DIR = os.path.join(OUTPUT_DIR, "thumbnails")
os.makedirs(THUMBNAILS_DIR, exist_ok=True)
app.mount("/thumbnails", GuardedStaticFiles(directory=THUMBNAILS_DIR), name="thumbnails")


# Masks user:password credentials embedded in any URL (e.g. the residential
# proxy URL that yt-dlp echoes in its verbose debug output) before the line is
# ever printed to the server console or stored in the job log.
_CREDENTIAL_URL_RE = re.compile(r'(\w+://)[^:/@\s]+:[^@/\s]+@')


def _scrub_secrets(line: str, secrets=()) -> str:
    """Mask proxy credentials and the given exact values (a job's user keys)."""
    for s in secrets:
        line = line.replace(s, "***")
    return _CREDENTIAL_URL_RE.sub(r'\1***:***@', line)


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


def _logs_timed(logs):
    """(lines, times) to surface to the client."""
    times = getattr(logs, "times", None)
    if times is not None and len(times) != len(logs):
        times = None
    return list(logs), list(times) if times is not None else None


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
                if decoded_line.startswith("DOWNLOAD="):
                    if job_id in jobs:
                        with suppress(ValueError):
                            new, old = json.loads(decoded_line[9:]), jobs[job_id].get('download') or {}
                            before = old.get('before') if old.get('what') == new.get('what') else old
                            jobs[job_id]['download'] = {**new, "at": time.time(),
                                                        **({"before": before} if before else {})}
                    continue
                if decoded_line.startswith(("PROXY_BYTES=", "PROXY_ROUTE=")):
                    continue  # internal markers of the downloader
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
    the lock files live in output/. Only job processes get it;
    editor renders in this process stay uncapped, like JOB_NICE. 0 turns it
    off."""
    env = dict(env)
    slots = os.environ.get("JOB_NVENC_SLOTS", "4").strip()
    if os.name == "nt":  # slots use fcntl locks, POSIX only
        return env
    env["NVENC_SLOTS"] = slots if slots.isdigit() else "4"
    env["NVENC_LOCK_DIR"] = os.path.abspath(OUTPUT_DIR)
    return env


async def run_job(job_id, job_data):
    """Executes the subprocess for a specific job."""

    cmd = job_data['cmd']
    env = _child_env(_job_encode_env(job_data['env']))
    youtube_cookies.refresh(env)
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
                # the job dir while the next start resumes the same job.
                try:
                    process.kill()
                except Exception:
                    pass
                raise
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
            
            # Optional S3 backup (does nothing without AWS credentials).
            if features.enabled("s3_backup"):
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
                    # Nothing to hand over: the job failed.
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
    search / playlist / channel page (yt_clients). The download
    checks the same things again; this is the one in front of the quality probe."""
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
# as every other source upload.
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


def _take_pending_upload(upload_id):
    """The completed upload, or an HTTPException."""
    slot = pending_uploads.get(upload_id)
    if not slot:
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


def _tweet_card_scope():
    """(avatar_dir, profile_path, avatar_url_prefix). Avatars are served from
    /thumbnails; the saved profile sits under uploads/, which is never served."""
    avatar_dir = os.path.join(THUMBNAILS_DIR, "tweet_local")
    profile = os.path.join(UPLOAD_DIR, "tweet_card", "local", "tweet_card_profile.json")
    return avatar_dir, profile, "/thumbnails/tweet_local"


def _clip_card(canonical_path, clip):
    """The Tweet Card a clip was made with, or None. The canonical file keeps
    it even while the clip shows a cut that went out without one."""
    ranges = layout_ranges.read(canonical_path) or clip.get('layout_ranges')
    return tweet_card.recorded_card(ranges, _tweet_card_scope()[0])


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


def _tweet_card_job_env(job_config):
    """Env that hands a Tweet Card job the saved profile, avatar
    folder and (validated) per-job config; the job merges them in that order."""
    avatar_dir, profile_path, _prefix = _tweet_card_scope()
    return {
        tweet_card_cfg.ENV_PROFILE_FILE: os.path.abspath(profile_path),
        tweet_card_cfg.ENV_AVATAR_DIR: os.path.abspath(avatar_dir),
        tweet_card_cfg.ENV_JOB: json.dumps(job_config) if job_config else "",
    }
def _job_view_from_disk(job_id):
    """A finished job that is on disk but not in memory (swept, or restored by
    hand), registered again. None when there is no such job."""
    if glob.glob(os.path.join(OUTPUT_DIR, job_id, "*_metadata.json")):
        _recover_jobs_from_disk()
    return jobs.get(job_id)


@app.get("/api/status/{job_id}", dependencies=[Depends(valid_job_id)])
async def get_status(job_id: str, request: Request):
    job = jobs.get(job_id)
    if job is None:
        job = _job_view_from_disk(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    _logs_view = _logs_timed(job['logs'])
    return {
        "status": job['status'],
        "logs": _logs_view[0],
        # When each line arrived (epoch seconds, parallel to "logs"), or None.
        "log_times": _logs_view[1],
        "result": _mark_pruned_clips(job_id, job.get('result')),
        # Position in line and a rough wait while the job is still queued.
        "queue": queue_snapshot(job_id),
        # Set when only part of the source was clipped (a chosen range).
        "partial": job.get('partial'),
        # How far the download of a link is, with "at" = when that was, or None.
        "download": job.get('download'),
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


def _source_url(job_id: str, start=None, end=None) -> str:
    """The URL to hand a `<video>` tag for this job's source. start/end pick the
    piece of a range job."""
    span = f"?start={start:.3f}&end={end:.3f}" if start is not None and end is not None else ""
    return f"/api/source/{job_id}{span}"


# Job ids are uuid4 strings; nothing else may be used as a job folder name.
_JOB_ID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


from silentshorts.render.editor import VideoEditor
from silentshorts.render.subtitles import generate_srt, generate_ass, burn_subtitles, generate_srt_from_video, CAPTION_PRESETS
from silentshorts.render.hooks import add_hook_to_video
from silentshorts.render.translate import translate_video, get_supported_languages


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


def _slot_dirs():
    """(video_dir, thumb_dir, thumb_url_prefix) of the slot library. Videos sit
    under uploads/, which is never served; thumbnails under /thumbnails."""
    return (os.path.join(UPLOAD_DIR, "slot_library", "local"),
            os.path.join(THUMBNAILS_DIR, "slot_local"), "/thumbnails/slot_local")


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


# --- Route modules (split out of this file; included last) ---
from silentshorts.api.routes import translate as _translate  # noqa: E402
app.include_router(_translate.router)
from silentshorts.api.routes import overlays as _overlays  # noqa: E402
app.include_router(_overlays.router)
from silentshorts.api.routes import slot_split as _slot_split  # noqa: E402
app.include_router(_slot_split.router)
from silentshorts.api.routes import music as _music  # noqa: E402
app.include_router(_music.router)
from silentshorts.api.routes import manual_framing as _manual_framing  # noqa: E402
app.include_router(_manual_framing.router)
from silentshorts.api.routes import clip_editor as _clip_editor  # noqa: E402
app.include_router(_clip_editor.router)
from silentshorts.api.routes import source_media as _source_media  # noqa: E402
app.include_router(_source_media.router)
from silentshorts.api.routes import publish_queue as _publish_queue  # noqa: E402
app.include_router(_publish_queue.router)
from silentshorts.api.routes import google as _google  # noqa: E402
app.include_router(_google.router)
from silentshorts.api.routes import youtube_cookies as _youtube_cookies  # noqa: E402
app.include_router(_youtube_cookies.router)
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


def mount_dashboard(app, dist):
    """Serve the built dashboard (``npm run build``) at /, so one process is the
    whole app. Without a build the API runs alone and Vite serves the page."""
    if not os.path.isfile(os.path.join(dist, "index.html")):
        return

    class Dashboard(StaticFiles):
        def file_response(self, full_path, *args, **kwargs):
            response = super().file_response(full_path, *args, **kwargs)
            if str(full_path).endswith(".html"):  # assets are content-hashed, the page is not
                response.headers["Cache-Control"] = "no-cache"
            return response

    app.mount("/", Dashboard(directory=dist, html=True), name="dashboard")


# Last: a mount at / would answer before any route added after it.
mount_dashboard(app, os.path.join(PROJECT_ROOT, "dashboard", "dist"))
