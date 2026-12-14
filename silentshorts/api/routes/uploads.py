"""Agent upload routes (reserve, upload, delete a slot), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import os
import time
import uuid
from contextlib import suppress
from fastapi import APIRouter, HTTPException, Request

from silentshorts.api import app as core

router = APIRouter()


# Self-host has no per-user cap, so this bounds the unused slots (and the disk
# they can fill) for the whole server.
MAX_PENDING_UPLOADS_SELF_HOST = int(os.environ.get("MAX_PENDING_UPLOADS_SELF_HOST", "20"))


def _upload_url_base(request):
    return os.environ.get("PUBLIC_API_URL", "").rstrip("/") or str(request.base_url).rstrip("/")


@router.post("/api/uploads")
async def create_upload(request: Request):
    """Reserve an upload slot. Body (JSON, optional): {"filename": "..."}."""
    user_id = await core._owner_id(request)
    if core.BILLING_ENABLED and user_id is None:
        raise HTTPException(status_code=401, detail="Sign in or use an API key to upload")
    try:
        body = await request.json()
    except Exception:
        body = {}
    filename = os.path.basename(str((body or {}).get("filename") or "video.mp4")) or "video.mp4"
    # Each slot can hold MAX_FILE_SIZE_MB on disk until it expires. Cloud caps
    # it per user; self-host has no users, so one cap for the whole server.
    now = time.time()
    if core.BILLING_ENABLED:
        open_slots = sum(1 for sl in core.pending_uploads.values()
                         if sl.get("user_id") == user_id
                         and now - sl["created"] <= core.UPLOAD_TTL_SECONDS)
        cap = core._cloud_config.MAX_PENDING_UPLOADS_PER_USER
    else:
        open_slots = sum(1 for sl in core.pending_uploads.values()
                         if now - sl["created"] <= core.UPLOAD_TTL_SECONDS)
        cap = MAX_PENDING_UPLOADS_SELF_HOST
    if open_slots >= cap:
        raise HTTPException(status_code=429, detail=(
            f"{'You have' if core.BILLING_ENABLED else 'There are'} {open_slots} unused upload "
            f"slots open (the most is {cap}). Process or DELETE one, or wait for it to expire."))
    upload_id = str(uuid.uuid4())
    core.pending_uploads[upload_id] = {
        "user_id": user_id,
        "filename": filename,
        "path": os.path.join(core.UPLOAD_DIR, f"pending_{upload_id}_{filename}"),
        "created": time.time(),
        "bytes": 0,
        "complete": False,
    }
    return {
        "upload_id": upload_id,
        "upload_url": f"{_upload_url_base(request)}/api/uploads/{upload_id}",
        "method": "PUT",
        "max_mb": core.MAX_FILE_SIZE_MB,
        "expires_in": core.UPLOAD_TTL_SECONDS,
        "hint": "PUT the raw video bytes to upload_url (e.g. curl -T video.mp4 <upload_url>), "
                "then call /api/process (or the process_video tool) with this upload_id. "
                "The slot and file are deleted after expires_in seconds if unused, or "
                "DELETE this URL to drop them sooner.",
    }


_UPLOAD_WRITE_BATCH = 1024 * 1024


@router.put("/api/uploads/{upload_id}")
async def put_upload(upload_id: str, request: Request):
    """Receive the raw video body for a reserved slot. Streams to disk, capped
    at MAX_FILE_SIZE_MB; a second PUT replaces the first."""
    slot = core.pending_uploads.get(upload_id)
    if not slot or time.time() - slot["created"] > core.UPLOAD_TTL_SECONDS:
        core.pending_uploads.pop(upload_id, None)
        raise HTTPException(status_code=404, detail="Unknown or expired upload_id")
    limit_bytes = core.MAX_FILE_SIZE_MB * 1024 * 1024
    loop = asyncio.get_running_loop()
    # A second PUT rewrites the file, so the slot is not usable until it ends.
    slot["complete"] = False
    size = 0
    try:
        out = await loop.run_in_executor(None, open, slot["path"], "wb")
        try:
            # Disk writes go through the executor so a slow disk does not stall
            # every other request, and are batched so a 2 GB upload is not
            # tens of thousands of thread hand-offs.
            buf = bytearray()
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit_bytes:
                    raise HTTPException(status_code=413, detail=f"File too large. Max size {core.MAX_FILE_SIZE_MB}MB")
                buf += chunk
                if len(buf) >= _UPLOAD_WRITE_BATCH:
                    await loop.run_in_executor(None, out.write, bytes(buf))
                    buf.clear()
            if buf:
                await loop.run_in_executor(None, out.write, bytes(buf))
        finally:
            await loop.run_in_executor(None, out.close)
    except BaseException:
        # Too large, the client went away mid-body (cancelled), or the disk
        # failed: never leave a half-written file behind.
        with suppress(OSError):
            os.remove(slot["path"])
        raise
    if size == 0:
        os.remove(slot["path"])
        raise HTTPException(status_code=400, detail="Empty body")
    slot.update({"bytes": size, "complete": True})
    duration = await asyncio.get_event_loop().run_in_executor(None, core._media_duration_seconds, slot["path"])
    if duration <= 0:
        os.remove(slot["path"])
        slot["complete"] = False
        raise HTTPException(status_code=400, detail="The body is not a readable video file")
    return {"upload_id": upload_id, "bytes": size, "duration_seconds": round(duration, 1),
            "hint": "Now call /api/process with upload_id."}


@router.delete("/api/uploads/{upload_id}")
async def delete_upload(upload_id: str, request: Request):
    """Drop a slot and its file before it expires (owner only in cloud mode)."""
    slot = core.pending_uploads.get(upload_id)
    if not slot or (core.BILLING_ENABLED and slot.get("user_id") != await core._owner_id(request)):
        raise HTTPException(status_code=404, detail="Unknown or expired upload_id")
    core.pending_uploads.pop(upload_id, None)
    try:
        os.remove(slot["path"])
    except OSError:
        pass
    return {"deleted": upload_id}
