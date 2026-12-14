"""Slot split routes (uploaded clips as one half of the stack), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import glob
import json
import os
import shutil
import uuid
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from typing import Any, Dict, Optional

from silentshorts.api import app as core

router = APIRouter()


async def _slot_library_dirs(request):
    """(video_dir, thumb_dir, thumb_url_prefix) of the caller's library.
    Videos sit under uploads/ (never served); thumbnails under the authorised
    /thumbnails root with an ``.owner`` marker, so _authorize_media applies."""
    await core.require_managed_entitlement(request)
    owner = await core._owner_id(request)
    if core.BILLING_ENABLED and owner is None:
        raise HTTPException(status_code=401, detail="Sign in to use the clip library")
    video_dir, thumb_dir, prefix = core._slot_dirs_for(owner)
    if owner is not None:
        core._write_owner_marker(thumb_dir, owner)
    return video_dir, thumb_dir, prefix


def _slot_item_view(item, thumb_prefix):
    return {"id": item["id"], "name": item.get("name"),
            "duration": item.get("duration"), "width": item.get("width"),
            "height": item.get("height"), "has_audio": item.get("has_audio"),
            "thumb": f"{thumb_prefix}/{item['thumb']}" if item.get("thumb") else None}


def _slot_url_fetch(url, work_dir, allow_paid, route):
    """Blocking: the first SLOT_UPLOAD_MAX_SECONDS of ``url`` through the job
    download path (ssrf_guard, noplaylist, client list, cookies then anonymous,
    direct -> static [-> paid]). Returns (path or None, title)."""
    from silentshorts.pipeline.main import download_youtube_video
    cap = max(1.0, core.SLOT_UPLOAD_MAX_SECONDS - 1.0)  # a re-encoded range can run a frame long
    pieces, title = download_youtube_video(url, work_dir, allow_paid=allow_paid,
                                           route_out=route, ranges=[(0.0, cap)])
    return (pieces or [None])[0], title


async def _slot_download_url(url, work_dir):
    """(path, title) of a link fetched server-side for the library. Free routes
    first; the per-GB proxy only for YouTube, within budget, and only when the
    free failure is one another IP can fix (static_failure_warrants_paid)."""
    if core.DISABLE_YOUTUBE_URL:
        raise HTTPException(status_code=403, detail="URL ingest is disabled on this deployment. Upload a file instead.")
    await core._validate_source_url(url)
    from silentshorts.pipeline.main import is_youtube_url
    from silentshorts.pipeline.yt_clients import NotASingleVideo
    loop = asyncio.get_event_loop()
    route = {}
    try:
        try:
            return await loop.run_in_executor(None, _slot_url_fetch, url, work_dir, False, route)
        except NotASingleVideo:
            raise
        except Exception as e:
            from silentshorts.cloud.metering import static_failure_warrants_paid
            if not (os.environ.get("PROXY_URL", "").strip() and is_youtube_url(url)
                    and static_failure_warrants_paid(e)
                    and not await core._paid_proxy_budget_exceeded()):
                raise
            route.clear()
            return await loop.run_in_executor(None, _slot_url_fetch, url, work_dir, True, route)
    except NotASingleVideo as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        print(f"Slot link download failed: {str(e)[:200]}")
        raise HTTPException(status_code=400, detail="Could not download that link.")
    finally:
        if core.BILLING_ENABLED and route:
            try:
                from silentshorts.cloud import proxy_ledger as _pl
                await _pl.record_download(f"slot_{uuid.uuid4().hex}", route, url)
            except Exception as e:
                print(f"⚠️ Could not record slot download route: {e}")


@router.post("/api/slot-uploads")
async def slot_upload(request: Request, file: Optional[UploadFile] = File(None),
                      url: Optional[str] = Form(None), name: Optional[str] = Form(None)):
    """Add a video to the caller's library: a ``file``, or a ``url`` the
    server downloads (its first SLOT_UPLOAD_MAX_SECONDS). ``name`` overrides
    the shown name."""
    video_dir, thumb_dir, prefix = await _slot_library_dirs(request)
    url = (url or "").strip() or None
    if (file is None) == (url is None):
        raise HTTPException(status_code=400, detail="Send either a file or a url.")
    label = " ".join(str(name or "").split())[:120] or None
    os.makedirs(video_dir, exist_ok=True)
    limit = core.SLOT_UPLOAD_MAX_MB * 1024 * 1024
    if url:
        work = os.path.join(video_dir, f".dl_{uuid.uuid4().hex}")
        os.makedirs(work)
        try:
            path, title = await _slot_download_url(url, work)
            ext = os.path.splitext(path or "")[1].lower()
            if not path or not os.path.isfile(path) or ext not in core.slot_library.ALLOWED_EXTENSIONS:
                raise HTTPException(status_code=400, detail="Could not download that link.")
            if os.path.getsize(path) > limit:
                raise HTTPException(status_code=413, detail=f"File too large. Max size {core.SLOT_UPLOAD_MAX_MB}MB")
            item = await core._slot_store(video_dir, thumb_dir, path, ext, label or str(title or "link"))
            return _slot_item_view(item, prefix)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    fname = os.path.basename((file.filename or "").replace("\\", "/")) or "upload"
    ext = os.path.splitext(fname)[1].lower()
    if ext not in core.slot_library.ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Upload an MP4, MOV, WebM or MKV video.")
    tmp = os.path.join(video_dir, f".tmp_{uuid.uuid4().hex}")
    size = 0
    try:
        with open(tmp, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(status_code=413, detail=f"File too large. Max size {core.SLOT_UPLOAD_MAX_MB}MB")
                out.write(chunk)
        item = await core._slot_store(video_dir, thumb_dir, tmp, ext, label or fname)
        return _slot_item_view(item, prefix)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


@router.post("/api/slot-uploads/import")
async def slot_uploads_import(request: Request):
    """Import SLOT_LIBRARY_IMPORT_DIR into the caller's library. Self-host
    only: the folder is the operator's, never shared across cloud accounts."""
    video_dir, thumb_dir, _prefix = await _slot_library_dirs(request)
    if core.BILLING_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")
    return await core._slot_import_folder(video_dir, thumb_dir)


@router.get("/api/slot-uploads")
async def slot_uploads_list(request: Request):
    video_dir, _thumb_dir, prefix = await _slot_library_dirs(request)
    return {"items": [_slot_item_view(i, prefix) for i in core.slot_library.list_items(video_dir)]}


@router.delete("/api/slot-uploads/{upload_id}")
async def slot_upload_delete(upload_id: str, request: Request):
    video_dir, thumb_dir, _prefix = await _slot_library_dirs(request)
    if not core.slot_split.UPLOAD_ID_RE.match(upload_id):
        raise HTTPException(status_code=404, detail="Not found")
    async with core._slot_library_lock:
        if not core.slot_library.delete(video_dir, thumb_dir, upload_id):
            raise HTTPException(status_code=404, detail="Not found")
    return {"success": True}


class SlotSplitRequest(BaseModel):
    job_id: str
    clip_index: int
    slots: Dict[str, Any]
    reapply_captions: bool = True


@router.post("/api/clip/split")
async def split_clip(req: SlotSplitRequest, request: Request):
    """Re-render a clip as a top/bottom stack whose halves are the clip itself
    or an uploaded video. Separate from /api/clip/reframe (per-scene framing)
    and /api/clip/rerender (the cut); same guards and the same per-job lock."""
    await core.require_managed_entitlement(request)
    await core._ensure_job_files(req.job_id, request)
    if req.job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    job = core.jobs[req.job_id]
    await core._assert_job_owner(request, job)
    try:
        spec = core.slot_split.parse_slots(req.slots)
    except core.slot_split.SlotError as e:
        raise HTTPException(status_code=400, detail=str(e))
    video_dir, _t, _p = await _slot_library_dirs(request)
    uploads = {}
    for upload_id in core.slot_split.upload_ids(spec):
        item = core.slot_library.get(video_dir, upload_id)
        if not item or not os.path.exists(item["path"]):
            raise HTTPException(status_code=404, detail="Upload not found in your library")
        uploads[upload_id] = item
    if spec["audio"] in ("upload", "mix") and not all(u.get("has_audio") for u in uploads.values()):
        raise HTTPException(status_code=400, detail="The chosen upload has no audio track.")

    lock = core._rerender_locks.setdefault(req.job_id, asyncio.Lock())
    async with lock:
        return await _split_locked(req, request, job, spec, uploads)


async def _split_locked(req, request, job, spec, uploads):
    output_dir = os.path.join(core.OUTPUT_DIR, req.job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")
    with open(json_files[0], 'r') as f:
        data = json.load(f)
    clips = data.get('shorts', [])
    if req.clip_index < 0 or req.clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")
    clip = clips[req.clip_index]
    if data.get('output_format') in ('horizontal', 'square'):
        raise HTTPException(status_code=400,
                            detail="Slot split needs a vertical (9:16) clip.")

    segments, canonical_range = core._clip_recipe_parts(clip)
    source_path, source_offset = core._locate_source_for_range(req.job_id, *core._segments_span(segments))
    if not source_path:
        raise HTTPException(
            status_code=409,
            detail="The source video is no longer on the server, so this clip can no longer be split.")

    reservation_id = await core.reserve_managed_action(
        request, core._cloud_config.EDITOR_ACTION_MINUTES if core.BILLING_ENABLED else 0,
        req.job_id, "split")
    v_transcript = (core.recut.virtual_transcript(data.get('transcript') or {}, segments)
                    if req.reapply_captions else None)
    base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
    clean_name = f"{base_name}_clip_{req.clip_index + 1}.mp4"
    out_size = (1080, 1920)
    try:
        w, h, _d, _a = core.slot_split.probe_video(os.path.join(output_dir, clean_name))
        out_size = (w - w % 2, h - h % 2)
    except Exception:
        pass  # canonical gone: the delivery default

    def run():
        return core.slot_split.perform_split(
            source_path=source_path,
            segments=core.recut.rebase_segments(segments, source_offset),
            spec=spec, uploads=uploads, output_dir=output_dir,
            clean_name=clean_name, out_size=out_size,
            captions_transcript=v_transcript, captioner=core._recut_captioner(clip))

    try:
        loop = asyncio.get_event_loop()
        served_name, _clean = await loop.run_in_executor(None, run)
        served_name = await core._deliver(request, req.job_id, served_name)
        new_video_url = f"/videos/{req.job_id}/{served_name}"
        new_recipe = {"v": 1, "segments": segments,
                      "canonical_range": canonical_range, "split_slots": spec}
        updates = {
            'video_url': new_video_url,
            'recipe': new_recipe,
            'layout_ranges': core.layout_ranges.read(os.path.join(output_dir, _clean)),
        }
        clip.update(updates)
        data['shorts'] = clips
        core.write_json_atomic(json_files[0], data, indent=2)
        mem_clips = (job.get('result') or {}).get('clips') or []
        if req.clip_index < len(mem_clips):
            mem_clips[req.clip_index].update(updates)
        core._archive_clip_edit_bg(req.job_id, req.clip_index, served_name)
        if reservation_id:
            await core._metering.commit_reservation(reservation_id)
        return {"success": True, "new_video_url": new_video_url,
                "recipe": new_recipe,
                "start": min(s['start'] for s in segments),
                "end": max(s['end'] for s in segments)}
    except Exception as e:
        if reservation_id:
            await core._metering.release_reservation(reservation_id)
        print(f"Slot split error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
