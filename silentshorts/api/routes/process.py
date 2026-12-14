"""Job submission routes (estimate, process, status), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import functools
import json
import os
import shutil
import sys
import time
import uuid
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from typing import Optional

from silentshorts.api import app as core

router = APIRouter()


class EstimateRequest(BaseModel):
    url: Optional[str] = None
    seconds: Optional[float] = None  # a local file: the browser read its duration


@router.post("/api/process/estimate")
async def process_estimate(req: EstimateRequest, request: Request):
    """Cost line for the dashboard: what this source would cost before it runs.

    Probes a URL's duration the same way /api/process does (and caches it so
    the submit does not probe twice), or takes the duration of a local file the
    browser already read. Never on the per-GB proxy: a link only that proxy
    can read gets no estimate (``outcome`` None) and is probed again on submit
    with every route. Reserves nothing.
    """
    if not core.BILLING_ENABLED:
        return {"billing": False}
    user = await core._user_from_request(request)
    if not core.managed_keys.has_active_entitlement(user):
        return {"billing": True, "outcome": None}
    url = (req.url or "").strip()
    if url:
        minutes = core._cached_probe(user.id, url)
        if minutes is None:
            # Its own hourly window: pasting a few links must not use up the
            # probes the submit itself needs.
            core._check_probe_rate(f"estimate:{user.id}")
            loop = asyncio.get_event_loop()
            try:
                minutes = await loop.run_in_executor(
                    None, functools.partial(core._metering.probe_url_minutes, url, allow_paid=False))
            except Exception as e:
                from silentshorts.pipeline.yt_clients import NotASingleVideo
                if isinstance(e, NotASingleVideo):
                    return {"billing": True, "outcome": None, "error": str(e)}
                return {"billing": True, "outcome": None}
            core._store_probe(user.id, url, minutes)
    elif req.seconds and req.seconds > 0:
        minutes = float(req.seconds) / 60.0
    else:
        raise HTTPException(status_code=400, detail="Send a url or the file's seconds.")
    balance = await core._metering.get_balance(user.id)
    processed_before = True
    if balance.get("plan") == "free":
        processed_before = await core._metering.has_processed_before(user.id)
        if not processed_before:
            ip_hash = core._metering.ip_fingerprint(request.client.host if request.client else "")
            processed_before = await core._metering.ip_had_first_video(ip_hash)
    return {"billing": True, **core.estimate_outcome(
        balance.get("plan"), minutes, balance["remaining"], processed_before)}


@router.post("/api/process")
async def process_endpoint(
    request: Request,
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
    acknowledged: Optional[str] = Form(None),
    output_format: Optional[str] = Form(None),
    layouts: Optional[str] = Form(None),
    force_low_quality: Optional[str] = Form(None),
    webhook_url: Optional[str] = Form(None),
    webhook_secret: Optional[str] = Form(None),
    target_clips: Optional[str] = Form(None),
    clip_min_seconds: Optional[str] = Form(None),
    clip_max_seconds: Optional[str] = Form(None),
    auto_hook: Optional[str] = Form(None),
    auto_hook_style: Optional[str] = Form(None),
    thumbnail_session_id: Optional[str] = Form(None),
    captions: Optional[str] = Form(None),
    upload_id: Optional[str] = Form(None),
    max_minutes: Optional[str] = Form(None),
    source_start: Optional[str] = Form(None),
    source_end: Optional[str] = Form(None),
    clip_ranges: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    hindi_script: Optional[str] = Form(None),
    tweet_card_json: Optional[str] = Form(None, alias="tweet_card"),
):
    api_key = await core.resolve_gemini(request)
    if not api_key and not (core.llm_backend.active() and not core.BILLING_ENABLED):
        # Self-host with an OpenAI-compatible server configured needs no
        # Google key for the core pipeline: the moment picker runs there and
        # the frame-based stages degrade on their own (layout_picker returns
        # "none", silent videos fail with a message that says why).
        raise core.gemini_missing_error()

    ack_flag = str(acknowledged).lower() in ("1", "true", "yes")
    force_low = str(force_low_quality).lower() in ("1", "true", "yes")

    # Handle JSON body manually for URL payload
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        url = body.get("url")
        ack_flag = bool(body.get("acknowledged"))
        force_low = bool(body.get("force_low_quality"))
        output_format = body.get("output_format")
        layouts = body.get("layouts")
        webhook_url = body.get("webhook_url")
        webhook_secret = body.get("webhook_secret")
        target_clips = body.get("target_clips")
        clip_min_seconds = body.get("clip_min_seconds")
        clip_max_seconds = body.get("clip_max_seconds")
        auto_hook = body.get("auto_hook")
        auto_hook_style = body.get("auto_hook_style")
        thumbnail_session_id = body.get("thumbnail_session_id")
        captions = body.get("captions")
        upload_id = body.get("upload_id")
        max_minutes = body.get("max_minutes")
        source_start = body.get("source_start")
        source_end = body.get("source_end")
        clip_ranges = body.get("clip_ranges")
        language = body.get("language")
        hindi_script = body.get("hindi_script")
        tweet_card_json = body.get("tweet_card")

    # Normalize output format (auto = keep pipeline default).
    if output_format not in ("vertical", "horizontal", "square"):
        output_format = "auto"

    # Accepts a JSON list or a comma-separated form field.
    if isinstance(layouts, str):
        layouts = [p for p in layouts.split(",") if p.strip()]
    elif not isinstance(layouts, list):
        layouts = []

    clip_ranges = core._parse_clip_ranges(clip_ranges)
    source_range = core._parse_source_range(source_start, source_end)
    if clip_ranges and source_range:
        raise HTTPException(status_code=400, detail=(
            "clip_ranges and source_start / source_end cannot be combined."))
    # A bad per-job card config is the caller's mistake: 400 before any work.
    card_scope = card_job = None
    if tweet_card_json not in (None, ""):
        card_scope = await core._tweet_card_scope(request)
        card_job = core._tweet_card_checked(tweet_card_json, card_scope[0])

    # Module handover (issue #68): reuse the Thumbnail Studio source video and
    # its transcript so publishing to YouTube can flow straight into clip
    # generation without re-uploading or re-transcribing.
    thumb_session = None
    if thumbnail_session_id and not url and not file:
        thumb_session = core.thumbnail_sessions.get(thumbnail_session_id)
        if not thumb_session:
            raise HTTPException(status_code=404, detail="Thumbnail session not found or expired")
        await core._assert_job_owner(request, thumb_session)
        src = thumb_session.get("video_path")
        if not src or not os.path.exists(src):
            raise HTTPException(status_code=404, detail="Source video for this session is no longer on disk")

    # Agent upload (POST /api/uploads + PUT): the file is already on disk.
    upload_slot = None
    if upload_id and not url and not file and not thumb_session:
        upload_slot = core._take_pending_upload(upload_id, await core._owner_id(request))

    if not url and not file and not thumb_session and not upload_slot:
        raise HTTPException(status_code=400, detail="Must provide URL, File or upload_id")

    # Completion callback: reject unsafe targets NOW (clear 400) — delivery
    # re-validates anyway, but failing at submit is the debuggable behavior.
    if webhook_url:
        from silentshorts.api.security_utils import assert_public_url, UnsafeURLError
        try:
            await asyncio.get_event_loop().run_in_executor(
                None, assert_public_url, webhook_url)
        except UnsafeURLError as e:
            raise HTTPException(status_code=400, detail=f"Invalid webhook_url: {e}")

    if not ack_flag:
        raise HTTPException(status_code=400, detail="You must confirm you own the content or have rights to process it.")

    if url and core.DISABLE_YOUTUBE_URL:
        raise HTTPException(status_code=403, detail="YouTube URL ingest is disabled on this deployment. Please upload a file you own.")

    # Refuse a URL no server-side fetch may touch before anything fetches it:
    # the quality probe below used to run yt-dlp on it unvalidated (tailnet
    # hosts included) and ahead of the balance / rate checks.
    if url:
        await core._validate_source_url(url)

    # Capture attestation context for legal record (IP + timestamp + UA)
    client_ip = request.client.host if request.client else "unknown"
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        client_ip = fwd.split(",")[0].strip()
    user_agent = request.headers.get("user-agent", "")
    attestation = {
        "acknowledged": True,
        "ip": client_ip,
        "user_agent": user_agent,
        "timestamp": time.time(),
        "source": ("thumbnail_session" if thumb_session else "upload_id" if upload_slot
                   else "url" if url else "file"),
    }

    job_id = str(uuid.uuid4())
    job_output_dir = os.path.join(core.OUTPUT_DIR, job_id)
    os.makedirs(job_output_dir, exist_ok=True)

    # Prepare Command
    # sys.executable, not "python": bare "python" resolves against PATH, which
    # outside Docker is whatever interpreter happens to be first — not the venv
    # running this server. Every job then dies on `import cv2`. The quality
    # probe above already gets this right.
    cmd = [sys.executable, "-u", "-m", core.JOB_MODULE] # -u for unbuffered
    env = core.child_env()
    if api_key:
        env["GEMINI_API_KEY"] = api_key # Override with key from request
    else:
        env.pop("GEMINI_API_KEY", None)  # local-LLM job: main.py must not find a stale key
    # Keys the caller supplied: they travel to the child in env only (never
    # argv, the manifest or .owner) and are masked in the job's log.
    user_secrets = [k for k in (core._user_secret(request, "X-Gemini-Key"),)
                    if k and k == (api_key or "").strip()]
    if core._byok_headers_allowed():
        twitch_id = core._user_secret(request, "X-Twitch-Client-Id")
        twitch_secret = core._user_secret(request, "X-Twitch-Client-Secret")
        if twitch_id and twitch_secret:
            env["TWITCH_CLIENT_ID"], env["TWITCH_CLIENT_SECRET"] = twitch_id, twitch_secret
            user_secrets += [twitch_id, twitch_secret]
    # The stdio fix above only covers this process. main.py prints an emoji on
    # its first line and configures nothing, so on a cp1252 console the child
    # still dies before it renders anything -- the server starts and every job
    # fails instead. setdefault, so an explicit PYTHONIOENCODING still wins.
    env.setdefault("PYTHONIOENCODING", "utf-8")

    # Optional layouts are per job. The renderer reads these at import time in
    # the subprocess, so they must be set before Popen — same path WATERMARK
    # already takes.
    chosen = core.layout_env(layouts)
    env.update(chosen)
    if chosen:
        print(f"[layouts] job={job_id} enabled={sorted(chosen)}")
    if chosen.get("TWEET_CARD") == "1":
        env.update(await core._tweet_card_job_env(request, card_scope, card_job))

    # Auto-hook: burn each clip's Gemini hook text during the render. Off when
    # the field is absent, so API/MCP/webhook callers keep their old output
    # byte-for-byte; the dashboard sends an explicit value either way.
    if str(auto_hook).lower() in ("1", "true", "yes"):
        env["AUTO_HOOK"] = "1"
        from silentshorts.render.hooks import HOOK_STYLES
        if auto_hook_style in HOOK_STYLES:
            env["AUTO_HOOK_STYLE"] = auto_hook_style
        print(f"[auto-hook] job={job_id} style={env.get('AUTO_HOOK_STYLE', 'classic')}")

    # Manual generation controls (discussion #65): optional clip-count target
    # and duration band, forwarded to the selection prompts via the same env
    # overrides the A/B harness already reads (clip_selection.py). All three
    # are honest TARGETS, not guarantees — the model may return fewer clips
    # when the material doesn't hold them. Bad values 400 instead of silently
    # producing something the user didn't ask for.
    def _gen_control(raw, name, lo, hi, integer=False):
        if raw in (None, ""):
            return None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{name} must be a number")
        if integer and val != int(val):
            raise HTTPException(status_code=400, detail=f"{name} must be an integer")
        if not (lo <= val <= hi):
            raise HTTPException(status_code=400,
                                detail=f"{name} must be between {lo:g} and {hi:g}")
        return int(val) if integer else val

    n_clips = _gen_control(target_clips, "target_clips", 1, 15, integer=True)
    from silentshorts.selection.clip_selection import CLIP_BAND_GAP, CLIP_MAX_CEILING, CLIP_MIN_FLOOR
    min_secs = _gen_control(clip_min_seconds, "clip_min_seconds",
                            CLIP_MIN_FLOOR, CLIP_MAX_CEILING - CLIP_BAND_GAP)
    max_secs = _gen_control(clip_max_seconds, "clip_max_seconds",
                            CLIP_MIN_FLOOR + CLIP_BAND_GAP, CLIP_MAX_CEILING)
    if min_secs is not None and max_secs is not None and max_secs < min_secs + CLIP_BAND_GAP:
        raise HTTPException(status_code=400,
                            detail=f"clip_max_seconds must be at least {CLIP_BAND_GAP:g}s above clip_min_seconds")
    if n_clips is not None:
        env["CLIP_TARGET_MIN"] = env["CLIP_TARGET_MAX"] = str(n_clips)
    if min_secs is not None:
        env["CLIP_MIN_SECONDS"] = str(min_secs)
    if max_secs is not None:
        env["CLIP_MAX_SECONDS"] = str(max_secs)
    if n_clips is not None or min_secs is not None or max_secs is not None:
        print(f"[gen-controls] job={job_id} clips={n_clips} band={min_secs}-{max_secs}")

    # Spoken language and, for Hindi, the script of captions and copy. Anything
    # unknown means auto / hinglish; the job's env is the only place they live.
    from silentshorts.pipeline.transcribe_backends import normalize_language
    from silentshorts.render.hinglish import normalize_script
    env["TRANSCRIBE_LANGUAGE"] = normalize_language(language)
    env["HINDI_SCRIPT"] = normalize_script(hindi_script)

    # captions=false: the source already carries burned-in subtitles (or the
    # caller adds its own later), so skip the free auto-caption pass instead
    # of stacking a second layer. Absent → the deployment default (on).
    if captions is not None and str(captions).lower() in ("0", "false", "no"):
        env["AUTO_CAPTIONS"] = "0"
        print(f"[captions] job={job_id} auto-captions off")
    elif captions is not None:
        # captions=<preset name>: auto-captions on, in that CAPTION_PRESETS look.
        from silentshorts.render.subtitles import CAPTION_PRESETS as _presets
        if str(captions).strip().lower() in _presets:
            env["AUTO_CAPTION_PRESET"] = str(captions).strip().lower()

    input_path = None
    if url:
        # Keep the downloaded source inside the job dir: the clip editor's
        # re-render path cuts new segments from it, and it ages out with the
        # rest of the job (retention window + OUTPUT_MAX_GB cap) either way.
        cmd.extend(["-u", url, "--keep-original"])
    elif thumb_session:
        # Hardlink (or copy) the session's video under the job's name so source
        # lookup, the clip editor and the preview treat it exactly like a normal
        # upload; the transcript rides along so the pipeline skips Whisper.
        src = thumb_session["video_path"]
        src_duration = core._media_duration_seconds(src)
        if core.MIN_SOURCE_SECONDS > 0 and 0 < src_duration < core.MIN_SOURCE_SECONDS:
            shutil.rmtree(job_output_dir, ignore_errors=True)
            core._reject_short_source(src_duration)
        input_path = os.path.join(core.UPLOAD_DIR, f"{job_id}_{os.path.basename(src)}")
        try:
            os.link(src, input_path)
        except OSError:
            shutil.copyfile(src, input_path)
        cmd.extend(["-i", input_path])
        # An empty transcript (e.g. a silent or music-only source) is not worth
        # forwarding: main.py would reject it and retranscribe anyway.
        if thumb_session.get("transcript_ready") and (thumb_session.get("transcript") or {}).get("segments"):
            transcript_path = os.path.join(job_output_dir, "source_transcript.json")
            with open(transcript_path, "w") as f:
                json.dump(thumb_session["transcript"], f)
            cmd.extend(["--transcript", transcript_path])
    elif upload_slot:
        # Move the pre-uploaded file under the job's name so it is cleaned up
        # with the job like any other upload; the slot is consumed.
        src = upload_slot["path"]
        src_duration = core._media_duration_seconds(src)
        if core.MIN_SOURCE_SECONDS > 0 and 0 < src_duration < core.MIN_SOURCE_SECONDS:
            shutil.rmtree(job_output_dir, ignore_errors=True)
            core._reject_short_source(src_duration)
        input_path = os.path.join(core.UPLOAD_DIR, f"{job_id}_{upload_slot['filename']}")
        os.replace(src, input_path)
        core.pending_uploads.pop(upload_id, None)
        cmd.extend(["-i", input_path])
    else:
        # Save uploaded file with size limit check.
        # basename() strips any path components from the client-supplied
        # filename so a name like "../../main.py" can't escape UPLOAD_DIR.
        safe_name = os.path.basename(file.filename or "upload") or "upload"
        input_path = os.path.join(core.UPLOAD_DIR, f"{job_id}_{safe_name}")

        # Read file in chunks to check size
        size = 0
        limit_bytes = core.MAX_FILE_SIZE_MB * 1024 * 1024

        with open(input_path, "wb") as buffer:
            while content := await file.read(1024 * 1024): # Read 1MB chunks
                size += len(content)
                if size > limit_bytes:
                    os.remove(input_path)
                    shutil.rmtree(job_output_dir)
                    raise HTTPException(status_code=413, detail=f"File too large. Max size {core.MAX_FILE_SIZE_MB}MB")
                buffer.write(content)

        upload_duration = core._media_duration_seconds(input_path)
        if core.MIN_SOURCE_SECONDS > 0 and 0 < upload_duration < core.MIN_SOURCE_SECONDS:
            os.remove(input_path)
            shutil.rmtree(job_output_dir, ignore_errors=True)
            core._reject_short_source(upload_duration)

        cmd.extend(["-i", input_path])

    cmd.extend(["-o", job_output_dir])
    if clip_ranges:
        cmd.extend(["--clip-ranges", json.dumps(clip_ranges)])
    if output_format and output_format != "auto":
        cmd.extend(["--format", output_format])

    print(f"[attestation] job={job_id} ip={attestation['ip']} source={attestation['source']} ack=true")

    # Meter + reserve minutes for managed users (no-op for BYOK / self-host).
    # A refusal (402 quota, 429 job limit, 400 unreadable source) deletes the
    # source it was handed instead of leaving up to MAX_FILE_SIZE_MB on disk
    # until the retention sweep; an agent upload goes back to its slot.
    try:
        user_id, priority, reservation_id, user_plan, partial = await core.reserve_process_minutes(
            request, url, input_path, job_id, max_minutes=max_minutes, source_range=source_range,
            **({"clip_ranges": clip_ranges} if clip_ranges else {}))
        if partial is None and reservation_id is None and (source_range or clip_ranges):
            duration = 0.0 if url or not input_path else core._media_duration_seconds(input_path)
            if clip_ranges:
                core.check_clip_ranges_fit(clip_ranges, duration)
                source_range = core.clip_ranges_cover(clip_ranges, duration)
            partial = core.unmetered_partial(source_range, duration)
    except BaseException:
        core._discard_rejected_source(input_path, job_output_dir,
                                 upload_slot=upload_slot, upload_id=upload_id)
        raise
    if getattr(request.state, "paid_allowed", True) is False:
        # Daily paid-proxy budget hit: this job runs on the free routes only.
        env.pop("PROXY_URL", None)

    # Pre-flight quality gate: probe the offered resolution BEFORE starting, so
    # the user can abort (refresh cookies / update yt-dlp) instead of burning
    # 20 min on a 360p-only source. Fail-open: any probe error starts normally.
    # The probe also runs under force_low_quality so the short-source check
    # can't be bypassed through the quality-gate confirm. It runs AFTER the
    # metering step (entitlement, job limit, balance, the hourly probe cap), so
    # an account with no minutes cannot use it as a free yt-dlp runner; a
    # rejection hands the reservation back.
    if url and (core.QUALITY_GATE_MIN_HEIGHT > 0 or core.MIN_SOURCE_SECONDS > 0):
        try:
            gate = await core._quality_gate(url, force_low)
        except BaseException:
            await core._drop_unstarted_job(reservation_id, job_output_dir)
            raise
        if gate is not None:
            await core._drop_unstarted_job(reservation_id, job_output_dir)
            return gate

    # A metered URL job never processes more than it paid for: the duration
    # came from the metering probe, but the download is a second request and
    # a server can answer it with a much longer file. main.py cuts anything
    # clearly past the reserved minutes (partial jobs already carry a cut).
    source_cap = getattr(request.state, "reserved_minutes", None)
    if url and source_cap and not partial:
        env["SOURCE_CAP_MINUTES"] = str(source_cap)
    else:
        env.pop("SOURCE_CAP_MINUTES", None)
        source_cap = None
    skip_statics = bool(url) and bool(getattr(request.state, "skip_statics", False))
    if skip_statics:
        env["DOWNLOAD_SKIP_STATICS"] = "1"
    else:
        env.pop("DOWNLOAD_SKIP_STATICS", None)
    if partial:
        # main.py cuts the source down to this many minutes before anything
        # reads it, so the whole pipeline (and the editor) sees a short video.
        core._apply_source_cut(env, partial)
    if user_plan == "free":
        # Free-plan clips carry a burned-in watermark (applied by the main.py
        # subprocess after each clip renders).
        env["WATERMARK"] = "1"

    # Absolute-URL base for the webhook payload: explicit env wins (the API may
    # sit behind a proxy whose forwarded headers we can't trust), else what the
    # caller connected to.
    api_base = os.environ.get("PUBLIC_API_URL", "").rstrip("/") or str(request.base_url).rstrip("/")

    # Enqueue Job
    core._end_submission(job_id)  # from here the job counts in `jobs` itself
    core.jobs[job_id] = {
        'status': 'queued',
        'logs': core._TimedLog([f"Job {job_id} queued."]),
        'cmd': cmd,
        'env': env,
        'user_secrets': tuple(user_secrets),
        'output_dir': job_output_dir,
        'attestation': attestation,
        'user_id': user_id,
        'reservation_id': reservation_id,
        'watermark': env.get("WATERMARK") == "1",
        'partial': partial,
        'webhook_url': webhook_url,
        'webhook_secret': webhook_secret,
        'base_url': api_base,
        # Read by the ClipsDelivered/JobFailed analytics event (plan).
        'user_plan': user_plan,
        # API callers poll or get the webhook; the clips-ready email is for
        # people who left the dashboard tab.
        'via_api_key': core.request_uses_api_key(request),
    }

    # Persist the owner so recovered jobs keep their multi-tenant guard after a
    # restart (see _recover_jobs_from_disk).
    if user_id is not None:
        try:
            os.makedirs(job_output_dir, exist_ok=True)
            with open(os.path.join(job_output_dir, ".owner"), "w") as f:
                f.write(str(user_id))
        except Exception as e:
            print(f"⚠️ Could not persist job owner for {job_id}: {e}")

    # Resume manifest: enough to re-run this job if the container dies mid-flight
    # (a redeploy). No secrets — the env is rebuilt from os.environ on resume.
    core._write_resume_manifest(job_id, cmd, priority, user_id, reservation_id,
                           watermark=core.jobs[job_id]['watermark'],
                           webhook_url=webhook_url, webhook_secret=webhook_secret,
                           base_url=api_base, partial=partial,
                           source_cap_minutes=source_cap, skip_statics=skip_statics,
                           via_api_key=core.jobs[job_id]['via_api_key'])

    core._enqueue_job(job_id, priority)

    return {"job_id": job_id, "status": "queued", "partial": partial,
            "first_video": bool(getattr(request.state, "first_video", False))}
