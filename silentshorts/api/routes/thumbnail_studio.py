"""Thumbnail Studio routes (upload, analyze, titles, generate, publish), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import functools
import httpx
import json
import math
import os
import time
import uuid
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Header, Request, UploadFile
from pydantic import BaseModel
from typing import Optional

from silentshorts.api import app as core

router = APIRouter()


# --- Thumbnail Studio Endpoints ---

def thumbnail_transcribe_minutes(source_minutes) -> int:
    """Minutes a Thumbnail Studio transcription costs: one per
    THUMBNAIL_SOURCE_MINUTES_PER_CHARGED minutes of source, never less than the
    flat TRANSCRIBE_MINUTES a typical video always cost."""
    from silentshorts.cloud import config as _cfg  # plain constants; importable with billing off
    per = max(1, int(_cfg.THUMBNAIL_SOURCE_MINUTES_PER_CHARGED))
    minutes = max(0.0, float(source_minutes or 0))
    return max(int(_cfg.TRANSCRIBE_MINUTES), int(math.ceil(minutes / per - 1e-9)))


def _check_thumbnail_length(minutes):
    from silentshorts.cloud import config as _cfg
    cap = int(_cfg.THUMBNAIL_MAX_SOURCE_MINUTES)
    if cap > 0 and float(minutes) > cap + 0.5:
        raise HTTPException(status_code=413, detail=(
            f"This video is {float(minutes):.0f} minutes long. Thumbnail Studio takes videos "
            f"up to {cap} minutes: upload the part you want titles for."))


async def _probe_thumbnail_url(request, url, user):
    """Check a Thumbnail Studio link before anything downloads it.

    Returns ``(minutes, paid_allowed)``. The URL passes the same validation as
    /api/process; in cloud mode the caller needs at least a minute left, the
    probe counts against the hourly probe cap, never uses the per-GB proxy past
    its daily budget, and a source longer than THUMBNAIL_MAX_SOURCE_MINUTES is
    refused. Self-host only validates (``minutes`` None)."""
    if core.DISABLE_YOUTUBE_URL:
        raise HTTPException(status_code=403, detail="YouTube URL ingest is disabled on this deployment. Please upload a file you own.")
    await core._validate_source_url(url)
    if not core.BILLING_ENABLED:
        return None, True
    balance = await core._metering.get_balance(user.id)
    if balance["remaining"] < 1:
        core._maybe_send_quota_email(user)
        raise core.payment_required(
            "quota_exceeded", "The user is out of SilentShorts processing minutes for this period.",
            minutes_required=1, minutes_remaining=balance["remaining"])
    core._check_probe_rate(user.id)
    paid_allowed = not await core._paid_proxy_budget_exceeded()
    loop = asyncio.get_event_loop()
    try:
        minutes = await loop.run_in_executor(
            None, functools.partial(core._metering.probe_url_minutes, url, allow_paid=paid_allowed))
    except Exception as e:
        from silentshorts.pipeline.yt_clients import NotASingleVideo
        if isinstance(e, NotASingleVideo):
            raise HTTPException(status_code=400, detail=str(e))
        raise HTTPException(status_code=400,
                            detail="Could not determine the video duration. Try a different source.")
    finally:
        try:
            from silentshorts.cloud import proxy_ledger as _pl
            await _pl.drain_probe_events()
        except Exception:
            pass
    _check_thumbnail_length(minutes)
    return float(minutes), paid_allowed


async def _download_thumbnail_source(url, session_id, paid_allowed=True, cap_minutes=None):
    """Download a Thumbnail Studio link in a worker thread (never on the event
    loop) and record any per-GB proxy bytes in the ledger, like a job does."""
    from silentshorts.pipeline.main import download_youtube_video
    route = {}
    loop = asyncio.get_event_loop()
    try:
        vpath, _ = await loop.run_in_executor(None, functools.partial(
            download_youtube_video, url, core.UPLOAD_DIR, allow_paid=paid_allowed,
            cap_minutes=cap_minutes, route_out=route))
    finally:
        if core.BILLING_ENABLED and route:
            try:
                from silentshorts.cloud import proxy_ledger as _pl
                await _pl.record_download(session_id, route, url)
            except Exception as e:
                print(f"⚠️ Could not record thumbnail download route: {e}")
    if core.BILLING_ENABLED and cap_minutes:
        # The download is a second request: a server may answer it with more
        # than the probe saw. Transcribe only what was paid for.
        try:
            got = await loop.run_in_executor(None, core._metering.probe_file_minutes, vpath)
        except Exception:
            got = 0.0
        if got > float(cap_minutes) + 5:
            try:
                os.remove(vpath)
            except OSError:
                pass
            raise RuntimeError("The downloaded video is longer than the link reported.")
    return vpath


async def _save_thumbnail_upload(file, session_id):
    """Stream an uploaded file to UPLOAD_DIR (size-capped) and, in cloud mode,
    probe its length. Returns ``(path, minutes)``; the file is deleted when it
    is refused (too big, unreadable or too long)."""
    # basename() stops a "../../x" filename from escaping UPLOAD_DIR; the
    # chunked read caps memory so a huge body can't OOM.
    safe_name = os.path.basename(file.filename or "upload") or "upload"
    video_path = os.path.join(core.UPLOAD_DIR, f"thumb_{session_id}_{safe_name}")
    size = 0
    limit_bytes = core.MAX_FILE_SIZE_MB * 1024 * 1024
    with open(video_path, "wb") as buffer:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > limit_bytes:
                buffer.close()
                os.remove(video_path)
                raise HTTPException(status_code=413, detail=f"File too large. Max size {core.MAX_FILE_SIZE_MB}MB")
            buffer.write(chunk)
    if not core.BILLING_ENABLED:
        return video_path, None
    try:
        minutes = await asyncio.get_event_loop().run_in_executor(
            None, core._metering.probe_file_minutes, video_path)
    except Exception:
        _remove_quietly(video_path)
        raise HTTPException(status_code=400, detail="The upload is not a readable video file.")
    try:
        _check_thumbnail_length(minutes)
    except HTTPException:
        _remove_quietly(video_path)
        raise
    return video_path, float(minutes)


def _remove_quietly(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


@router.post("/api/thumbnail/upload")
async def thumbnail_upload(
    request: Request,
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
):
    """Upload video and start background Whisper transcription immediately."""
    user = await core.require_managed_entitlement(request)
    url = (url or "").strip() or None
    if not url and not file:
        raise HTTPException(status_code=400, detail="Must provide URL or File")

    session_id = str(uuid.uuid4())
    transcript_event = asyncio.Event()

    # Everything is checked and reserved BEFORE the background download or
    # Whisper start: the URL, the source length and the balance.
    video_path = None
    source_minutes = None
    paid_allowed = True
    if file:
        url = None
        video_path, source_minutes = await _save_thumbnail_upload(file, session_id)
    else:
        source_minutes, paid_allowed = await _probe_thumbnail_url(request, url, user)

    # Meter the background download + Whisper transcription by the source's
    # length so an entitled user can't loop it for free. Settled when the job
    # finishes.
    transcribe_minutes = thumbnail_transcribe_minutes(source_minutes) if core.BILLING_ENABLED else 0
    try:
        reservation_id = await core.reserve_managed_action(
            request, transcribe_minutes, session_id, "thumbnail_transcribe")
    except BaseException:
        _remove_quietly(video_path)
        raise

    # Initialize session
    _thumb_owner = await core._owner_id(request)
    core._write_owner_marker(os.path.join(core.THUMBNAILS_DIR, session_id), _thumb_owner)
    core.thumbnail_sessions[session_id] = {
        "user_id": _thumb_owner,
        "video_path": video_path,
        "transcript_event": transcript_event,
        "transcript_ready": False,
        "transcript": None,
        "transcript_segments": [],
        "video_duration": 0,
        "language": "en",
        "context": "",
        "titles": [],
        "conversation": [],
        "_url": url,  # Store URL for deferred download
    }

    async def run_background_whisper():
        try:
            vpath = video_path
            # Download the video if a URL was provided
            if not vpath and url:
                vpath = await _download_thumbnail_source(
                    url, session_id, paid_allowed=paid_allowed, cap_minutes=source_minutes)
                core.thumbnail_sessions[session_id]["video_path"] = vpath

            from silentshorts.pipeline.main import transcribe_video
            loop = asyncio.get_event_loop()
            try:
                transcript = await loop.run_in_executor(None, transcribe_video, vpath)
            finally:
                # See transcribe_backends.release_models: the API process is
                # long-lived and the GPU is shared with every running job.
                from silentshorts.pipeline import transcribe_backends
                await loop.run_in_executor(None, transcribe_backends.release_models)
            segments = transcript.get("segments", [])
            duration = segments[-1]["end"] if segments else 0

            core.thumbnail_sessions[session_id].update({
                "transcript_ready": True,
                "transcript": transcript,
                "transcript_segments": segments,
                "video_duration": duration,
                "language": transcript.get("language", "en"),
                "metered": True,  # the transcription was paid for
            })
            print(f"✅ [Thumbnail] Background Whisper complete for session {session_id}")
            if reservation_id:
                await core._metering.commit_reservation(reservation_id)
        except Exception as e:
            print(f"❌ [Thumbnail] Background Whisper failed: {e}")
            core.thumbnail_sessions[session_id]["transcript_error"] = str(e)
            if reservation_id:
                await core._metering.release_reservation(reservation_id)
        finally:
            transcript_event.set()

    asyncio.create_task(run_background_whisper())

    return {"session_id": session_id}


@router.post("/api/thumbnail/analyze")
async def thumbnail_analyze(
    request: Request,
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
    session_id: Optional[str] = Form(None),
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key")
):
    """Analyze a video and suggest viral YouTube titles."""
    api_key = await core.resolve_gemini(request)
    if not api_key:
        raise core.gemini_missing_error()

    pre_transcript = None
    url = (url or "").strip() or None
    # Managed Gemini analysis (no-op for self-host); a source analysed here
    # directly also pays for its transcription, as /upload would have.
    analyze_minutes = core._cloud_config.MANAGED_ANALYSIS_MINUTES if core.BILLING_ENABLED else 0
    download_url = None
    paid_allowed = True
    source_minutes = None
    video_path = None

    # Check for pre-existing session with background Whisper
    if session_id and session_id in core.thumbnail_sessions:
        session = core.thumbnail_sessions[session_id]
        await core._assert_job_owner(request, session)

        # Wait for background Whisper to complete
        transcript_event = session.get("transcript_event")
        if transcript_event:
            print(f"⏳ [Thumbnail] Waiting for background Whisper to finish...")
            await transcript_event.wait()

        if session.get("transcript_error"):
            raise HTTPException(status_code=500, detail=f"Transcription failed: {session['transcript_error']}")

        video_path = session["video_path"]
        if not video_path or not os.path.exists(video_path):
            raise HTTPException(status_code=404, detail="Video file not found in session")

        if session.get("transcript_ready"):
            pre_transcript = session["transcript"]
    else:
        # No pre-existing session — need file or URL
        if not url and not file:
            raise HTTPException(status_code=400, detail="Must provide URL, File, or session_id")

        session_id = str(uuid.uuid4())

        if file:
            video_path, source_minutes = await _save_thumbnail_upload(file, session_id)
        else:
            user = await core._user_from_request(request) if core.BILLING_ENABLED else None
            source_minutes, paid_allowed = await _probe_thumbnail_url(request, url, user)
            download_url = url
        if core.BILLING_ENABLED:
            analyze_minutes += thumbnail_transcribe_minutes(source_minutes)

    try:
        reservation_id = await core.reserve_managed_action(request, analyze_minutes, session_id, "thumbnail_analyze")
    except BaseException:
        if not pre_transcript and video_path and session_id not in core.thumbnail_sessions:
            _remove_quietly(video_path)
        raise

    try:
        if download_url:
            video_path = await _download_thumbnail_source(
                download_url, session_id, paid_allowed=paid_allowed, cap_minutes=source_minutes)

        # Run analysis in thread pool (skips Whisper if pre_transcript is available)
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, core.analyze_video_for_titles, api_key, video_path, pre_transcript)

        # Store/update session context
        if session_id not in core.thumbnail_sessions:
            core.thumbnail_sessions[session_id] = {"user_id": await core._owner_id(request)}
            core._write_owner_marker(os.path.join(core.THUMBNAILS_DIR, session_id),
                                core.thumbnail_sessions[session_id]["user_id"])

        core.thumbnail_sessions[session_id].update({
            "context": result.get("transcript_summary", ""),
            "titles": result.get("titles", []),
            "thumbnail_texts": result.get("thumbnail_texts", []),
            "language": result.get("language", "en"),
            "conversation": core.thumbnail_sessions[session_id].get("conversation", []),
            "video_path": video_path,
            "transcript_segments": result.get("segments", []),
            "video_duration": result.get("video_duration", 0),
            # A metered analysis ran on this session: its follow-up text calls
            # (refine, describe) are part of what was paid for.
            "metered": True,
        })

        if reservation_id:
            await core._metering.commit_reservation(reservation_id)
        return {
            "session_id": session_id,
            "titles": result.get("titles", []),
            "thumbnail_texts": result.get("thumbnail_texts", []),
            "context": result.get("transcript_summary", ""),
            "language": result.get("language", "en"),
            "recommended": result.get("recommended", [])
        }

    except Exception as e:
        if reservation_id:
            await core._metering.release_reservation(reservation_id)
        print(f"❌ Thumbnail Analyze Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


_thumbnail_text_times: dict = {}  # owner id -> [monotonic timestamps]


async def _thumbnail_text_gate(request, session):
    """Bounds on the Gemini text calls of Thumbnail Studio (refine, describe).

    Cloud only. An hourly cap per user, and a free account at zero minutes can
    only keep working on a session it already paid for (analysis or
    transcription); a
    manual-title session (no analysis, no charge) needs a minute left."""
    if not core.BILLING_ENABLED:
        return
    user = await core._user_from_request(request)
    if user is None:
        return
    now = time.monotonic()
    times = _thumbnail_text_times.setdefault(str(user.id), [])
    times[:] = [t for t in times if now - t < 3600]
    if len(times) >= core._cloud_config.THUMBNAIL_TEXT_CALLS_PER_HOUR:
        raise HTTPException(status_code=429,
                            detail="Too many title requests this hour. Please wait a few minutes.")
    if user.plan == "free" and not (session or {}).get("metered"):
        balance = await core._metering.get_balance(user.id)
        if balance["remaining"] < 1:
            core._maybe_send_quota_email(user)
            raise core.payment_required(
                "quota_exceeded",
                "The user is out of SilentShorts minutes; analyze a video to get title suggestions.",
                minutes_required=1, minutes_remaining=balance["remaining"])
    times.append(now)


class ThumbnailTitlesRequest(BaseModel):
    session_id: Optional[str] = None
    message: Optional[str] = None
    title: Optional[str] = None

@router.post("/api/thumbnail/titles")
async def thumbnail_titles(
    req: ThumbnailTitlesRequest,
    request: Request,
):
    """Refine title suggestions or accept a manual title."""
    api_key = await core.resolve_gemini(request)
    if not api_key:
        raise core.gemini_missing_error()
    core._check_text_length(req.title, core._cloud_cfg().THUMBNAIL_TITLE_MAX_CHARS, "title")
    core._check_text_length(req.message, core._cloud_cfg().THUMBNAIL_MESSAGE_MAX_CHARS, "message")

    # Manual title mode - just create a session with the user's title
    if req.title:
        session_id = await core._claim_thumbnail_session_id(request, req.session_id)
        if session_id not in core.thumbnail_sessions:
            core.thumbnail_sessions[session_id] = {
                "user_id": await core._owner_id(request),
                "context": "",
                "titles": [req.title],
                "language": "en",
                "conversation": []
            }
            core._write_owner_marker(os.path.join(core.THUMBNAILS_DIR, session_id),
                                core.thumbnail_sessions[session_id]["user_id"])
        else:
            await core._assert_job_owner(request, core.thumbnail_sessions[session_id])
        return {"session_id": session_id, "titles": [req.title]}

    # Refinement mode
    if not req.session_id or req.session_id not in core.thumbnail_sessions:
        raise HTTPException(status_code=404, detail="Session not found")

    if not req.message:
        raise HTTPException(status_code=400, detail="Must provide message or title")

    session = core.thumbnail_sessions[req.session_id]
    await core._assert_job_owner(request, session)
    await _thumbnail_text_gate(request, session)
    refines = int(session.get("refines", 0))
    if refines >= core._cloud_cfg().THUMBNAIL_REFINES_PER_SESSION:
        raise HTTPException(status_code=429, detail=(
            f"This video has had {refines} title refinements, the most per analysis. "
            "Analyze the video again to keep refining."))
    session["refines"] = refines + 1

    # Add user message to conversation history; only the latest turns go back
    # to the model, so the prompt stays bounded however long the chat runs.
    session["conversation"].append({"role": "user", "content": req.message})
    del session["conversation"][:-core._cloud_cfg().THUMBNAIL_CONVERSATION_MAX_TURNS]

    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            core.refine_titles,
            api_key,
            session["context"],
            req.message,
            session["conversation"]
        )

        new_titles = result.get("titles", [])
        session["titles"] = new_titles
        session["thumbnail_texts"] = result.get("thumbnail_texts", [])
        # The user may have asked for another language ("in English"): the
        # thumbnail text must follow the titles, not the transcript.
        if result.get("language"):
            session["language"] = result["language"]
        session["conversation"].append({"role": "assistant", "content": json.dumps(new_titles)})
        del session["conversation"][:-core._cloud_cfg().THUMBNAIL_CONVERSATION_MAX_TURNS]

        return {"titles": new_titles, "thumbnail_texts": session["thumbnail_texts"],
                "language": session["language"]}

    except Exception as e:
        print(f"❌ Thumbnail Titles Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/thumbnail/generate")
async def thumbnail_generate(
    request: Request,
    session_id: str = Form(...),
    title: str = Form(...),
    extra_prompt: str = Form(""),
    count: int = Form(3),
    burn_text: bool = Form(True),
    frame: str = Form(""),
    face: Optional[UploadFile] = File(None),
    background: Optional[UploadFile] = File(None),
):
    """Generate YouTube thumbnails with Gemini image generation.

    burn_text: the image model paints the scene with clean negative space and
    PIL sets the hook text (Anton, black stroke). Off = the model renders the
    text itself, which is prettier when it works and misspelled when it does
    not. frame: url of a frame from /api/thumbnail/frames to use as the
    person reference when no face photo is uploaded."""
    api_key = await core.resolve_gemini(request)
    if not api_key:
        raise core.gemini_missing_error()

    # Image generation is the one expensive managed Gemini call — paid plans only.
    if core.BILLING_ENABLED:
        user = await core._user_from_request(request)
        if user is not None and user.plan == "free":
            raise HTTPException(status_code=403, detail={
                "error": "plan_required",
                "message": "AI thumbnail generation is available on paid plans.",
            })
    # The session carries someone's transcript, titles and frames: only its
    # owner may generate from it (and be billed for it).
    # The id becomes output/thumbnails/<id>: an unknown or malformed one
    # ("manual", "../x") gets a fresh id of its own instead of a shared folder.
    session_id = await core._claim_thumbnail_session_id(request, session_id)
    core._write_owner_marker(os.path.join(core.THUMBNAILS_DIR, session_id), await core._owner_id(request))

    # Clamp count
    count = min(max(1, count), 6)

    # Gemini image generation is the expensive managed call — meter it against the
    # plan quota (a batch ≈ THUMBNAIL_MINUTES). No-op for BYOK / self-host.
    thumb_minutes = core._cloud_config.THUMBNAIL_MINUTES if core.BILLING_ENABLED else 0
    reservation_id = await core.reserve_managed_action(request, thumb_minutes, session_id, "thumbnail")

    # Save optional uploaded images. basename() on the session id and filenames
    # keeps everything inside UPLOAD_DIR (no "../" escape from client input).
    face_path = None
    bg_path = None
    safe_session = os.path.basename(session_id) or "session"
    thumb_upload_dir = os.path.join(core.UPLOAD_DIR, f"thumb_{safe_session}")
    os.makedirs(thumb_upload_dir, exist_ok=True)

    try:
        if face and face.filename:
            face_name = os.path.basename(face.filename)
            face_path = os.path.join(thumb_upload_dir, f"face_{face_name}")
            with open(face_path, "wb") as f:
                f.write(await face.read())

        if background and background.filename:
            bg_name = os.path.basename(background.filename)
            bg_path = os.path.join(thumb_upload_dir, f"bg_{bg_name}")
            with open(bg_path, "wb") as f:
                f.write(await background.read())

        # Session context: transcript summary, the thumbnail text the critic
        # paired with this title, the language, and the chosen video frame.
        video_context, text_hint, language, frame_reference = "", "", "en", None
        session = core.thumbnail_sessions.get(session_id)
        if session:
            video_context = session.get("context", "")
            language = session.get("language", "en")
            titles = session.get("titles", [])
            texts = session.get("thumbnail_texts", [])
            if title in titles and titles.index(title) < len(texts):
                text_hint = texts[titles.index(title)]
            if frame:
                frame_reference = next((f for f in session.get("frames", []) if f["url"] == frame), None)

        loop = asyncio.get_event_loop()
        thumbnails = await loop.run_in_executor(
            None,
            functools.partial(
                core.generate_thumbnail, api_key, title, session_id, face_path, bg_path,
                extra_prompt, count, video_context, burn_text=burn_text,
                thumbnail_text_hint=text_hint, language=language,
                frame_reference=frame_reference),
        )

        if not thumbnails:
            raise HTTPException(status_code=500, detail="Thumbnail generation failed. Please check your Gemini API key has access to image generation (gemini-3.1-flash-image-preview model).")

        # Success — charge the reserved minutes.
        if reservation_id:
            await core._metering.commit_reservation(reservation_id)
        return {"thumbnails": thumbnails}

    except HTTPException:
        if reservation_id:
            await core._metering.release_reservation(reservation_id)
        raise
    except Exception as e:
        if reservation_id:
            await core._metering.release_reservation(reservation_id)
        print(f"❌ Thumbnail Generate Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/thumbnail/frames/{session_id}")
async def thumbnail_frames(session_id: str, request: Request):
    """Frames of the session's video with a large, sharp face, as candidates
    for the thumbnail's person reference. Computed once and cached."""
    session = core.thumbnail_sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    await core._assert_job_owner(request, session)
    if "frames" in session:
        return {"frames": session["frames"]}

    # A URL session downloads in the background before transcribing; the
    # event fires after both, so waiting on it means the file is on disk.
    transcript_event = session.get("transcript_event")
    if transcript_event:
        await transcript_event.wait()
    video_path = session.get("video_path")
    if not video_path or not os.path.exists(video_path):
        return {"frames": []}

    lock = session.setdefault("_frames_lock", asyncio.Lock())
    async with lock:
        if "frames" not in session:
            loop = asyncio.get_event_loop()
            try:
                frames = await loop.run_in_executor(None, core.extract_face_frames, video_path, session_id)
            except Exception as e:
                print(f"❌ [Thumbnail] Frame extraction failed: {e}")
                frames = []
            session["frames"] = frames
    return {"frames": session["frames"]}


class ThumbnailDescribeRequest(BaseModel):
    session_id: str
    title: str

@router.post("/api/thumbnail/describe")
async def thumbnail_describe(
    req: ThumbnailDescribeRequest,
    request: Request,
):
    """Generate a YouTube description with chapters from the transcript."""
    api_key = await core.resolve_gemini(request)
    if not api_key:
        raise core.gemini_missing_error()

    core._check_text_length(req.title, core._cloud_cfg().THUMBNAIL_TITLE_MAX_CHARS, "title")
    if req.session_id not in core.thumbnail_sessions:
        raise HTTPException(status_code=404, detail="Session not found")

    session = core.thumbnail_sessions[req.session_id]
    await core._assert_job_owner(request, session)
    await _thumbnail_text_gate(request, session)
    segments = session.get("transcript_segments", [])
    if not segments:
        raise HTTPException(status_code=400, detail="No transcript segments available. Please analyze a video first.")

    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            core.generate_youtube_description,
            api_key,
            req.title,
            segments,
            session.get("language", "en"),
            session.get("video_duration", 0),
            core._cloud_cfg().DESCRIBE_TRANSCRIPT_MAX_CHARS,
        )
        return {"description": result.get("description", "")}

    except Exception as e:
        print(f"❌ Thumbnail Describe Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/thumbnail/publish")
async def thumbnail_publish(
    request: Request,
    background_tasks: BackgroundTasks,
    session_id: str = Form(...),
    title: str = Form(...),
    description: str = Form(...),
    thumbnail_url: str = Form(...),
    api_key: Optional[str] = Form(None),   # BYOK; ignored for managed users
    user_id: Optional[str] = Form(None),   # BYOK profile; ignored for managed users
):
    """Kick off a background upload to YouTube via Upload-Post and return immediately."""
    if session_id not in core.thumbnail_sessions:
        raise HTTPException(status_code=404, detail="Session not found")

    # Managed users: server key + forced own profile; body fields ignored.
    upload_key, forced_profile = await core.resolve_upload_post(request, api_key)
    if not upload_key:
        raise HTTPException(status_code=400, detail="Missing Upload-Post API key")
    post_user = core.resolve_post_profile(forced_profile, user_id)
    await core._check_social_post_rate(request)

    session = core.thumbnail_sessions[session_id]
    await core._assert_job_owner(request, session)
    video_path = session.get("video_path")
    if not video_path or not os.path.exists(video_path):
        raise HTTPException(status_code=404, detail="Original video file not found")

    # Resolve thumbnail path from URL — sanitize against path traversal so a
    # crafted thumbnail_url (e.g. "thumbnails/../../.env") can't read server
    # files and exfiltrate them via the Upload-Post multipart body.
    # Only an image of THIS session may be attached: resolving under all of
    # OUTPUT_DIR let "thumbnails/../<other job>/x.jpg" pick another tenant's file.
    thumb_relative = thumbnail_url.split("?", 1)[0].lstrip("/")
    if thumb_relative.startswith("thumbnails/"):
        thumb_relative = thumb_relative[len("thumbnails/"):]
    session_prefix = f"{session_id}/"
    thumb_path = None
    if thumb_relative.startswith(session_prefix) and \
            thumb_relative.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        thumb_path = core._safe_under(os.path.join(core.THUMBNAILS_DIR, session_id),
                                 thumb_relative[len(session_prefix):])

    if not thumb_path:
        raise HTTPException(status_code=400, detail="Invalid thumbnail path")
    if not os.path.exists(thumb_path):
        raise HTTPException(status_code=404, detail="Thumbnail file not found")

    # Generate a unique ID for this publish job so the frontend can poll
    publish_id = str(uuid.uuid4())
    core.publish_jobs[publish_id] = {"status": "uploading", "result": None, "error": None,
                                "user_id": session.get("user_id")}

    def do_upload():
        """Runs in a thread via BackgroundTasks — does the actual multipart upload."""
        try:
            upload_url = "https://api.upload-post.com/api/upload"
            headers = {"Authorization": f"Apikey {upload_key}"}
            data_payload = {
                "user": post_user,
                "platform[]": ["youtube"],
                "title": title,          # required base field (fallback)
                "async_upload": "true",
                "youtube_title": core.youtube_title(title),
                "youtube_description": description,
                "privacyStatus": "public",
            }
            video_filename = os.path.basename(video_path)
            thumb_filename = os.path.basename(thumb_path)

            print(f"📡 [Thumbnail] Publishing to YouTube via Upload-Post... (publish_id={publish_id})")
            with open(video_path, "rb") as vf, open(thumb_path, "rb") as tf:
                files = {
                    "video": (video_filename, vf.read(), "video/mp4"),
                    "thumbnail": (thumb_filename, tf.read(), "image/jpeg"),
                }

            # Use a long timeout — video uploads can take several minutes
            with httpx.Client(timeout=600.0) as client:
                response = client.post(upload_url, headers=headers, data=data_payload, files=files)

            if response.status_code not in [200, 201, 202]:
                err = f"Upload-Post API Error ({response.status_code}): {response.text}"
                print(f"❌ {err}")
                core.publish_jobs[publish_id]["status"] = "failed"
                core.publish_jobs[publish_id]["error"] = err
            else:
                print(f"✅ [Thumbnail] Published successfully (publish_id={publish_id})")
                core.publish_jobs[publish_id]["status"] = "done"
                core.publish_jobs[publish_id]["result"] = response.json()

        except Exception as e:
            err = str(e)
            print(f"❌ Thumbnail Publish Background Error: {err}")
            core.publish_jobs[publish_id]["status"] = "failed"
            core.publish_jobs[publish_id]["error"] = err

    background_tasks.add_task(do_upload)
    return {"publish_id": publish_id, "status": "uploading"}


@router.get("/api/thumbnail/publish/status/{publish_id}")
async def thumbnail_publish_status(publish_id: str, request: Request):
    """Poll the status of a background publish job (owner only in cloud mode)."""
    if publish_id not in core.publish_jobs:
        raise HTTPException(status_code=404, detail="Publish job not found")
    record = core.publish_jobs[publish_id]
    await core._assert_job_owner(request, record)
    return {k: v for k, v in record.items() if k != "user_id"}
