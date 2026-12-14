"""Source video and clip download routes, split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import glob
import hmac
import json
import os
import time
import uuid
import zipfile
from contextlib import suppress
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from typing import Optional

from silentshorts.api import app as core

router = APIRouter()


@router.get("/api/source-url/{job_id}", dependencies=[Depends(core.valid_job_id)])
async def get_source_url(job_id: str, request: Request):
    """Mint a short-lived signed URL for this job's source video.

    A `<video src>` cannot carry an Authorization header, which is why
    /api/source was left open in the first place. So the owner asks for a
    capability URL here, with the bearer token, and hands the player that.
    """
    record = core._job_record(job_id)
    if record is None:
        # No record means no owner to check, and minting anyway would hand out
        # a working key to whoever asked: the one door in this design that
        # gives a capability without asking who you are. A real job resolves
        # here (metadata recovers it, an in-flight one has a manifest naming
        # its owner), so the only callers this turns away are asking about a
        # job that does not exist. Off billing there is nothing to protect and
        # the self-host preview must keep working.
        if core.BILLING_ENABLED:
            raise HTTPException(status_code=404, detail="Source not found")
    else:
        await core._assert_job_owner(request, record)
    return {"url": core._signed_source_url(job_id)}


@router.get("/api/source/{job_id}", dependencies=[Depends(core.valid_job_id)])
async def get_source_video(job_id: str, request: Request,
                           exp: int = 0, sig: str = "",
                           start: Optional[float] = None, end: Optional[float] = None):
    """Stream a job's original source video for the live-analysis preview and
    the clip editor's source monitor.

    Uploaded sources are blob URLs in the browser and don't survive a reload,
    so the recovered session points the preview here instead.

    This one endpoint serves the untouched original, which for a URL job is the
    file we downloaded. Left open it is a public downloader wearing a UUID, so
    a cloud job with an owner needs either a signed URL from /api/source-url or
    a bearer token on the request. Self-host and ownerless BYOK jobs are
    unchanged: there is no owner to check and no secret to sign with.
    """
    signed = (
        core.BILLING_ENABLED and sig
        and exp > time.time()
        and hmac.compare_digest(sig, core._source_signature(job_id, exp))
    )
    # Gated on BILLING_ENABLED, not just on `signed`: _job_record falls through
    # to _job_view_from_disk, which rescans the whole output directory. Off
    # billing there is no owner to find, so that scan would run on every single
    # preview load and buy nothing.
    if not signed and core.BILLING_ENABLED:
        record = core._job_record(job_id)
        if record is not None and record.get("user_id") is not None:
            await core._assert_job_owner(request, record)
        else:
            # The job folder can be gone (size cap, sweep) while uploads/<id>_*
            # is still there: the owner then comes from .owner / the Project row.
            await core._assert_disk_job_owner(request, job_id)
    source_path = core._locate_source_for_range(job_id, start, end)[0]
    if not source_path:
        raise HTTPException(status_code=404, detail="Source not found")
    return FileResponse(source_path, media_type="video/mp4")


@router.get("/api/jobs/{job_id}/download-all", dependencies=[Depends(core.valid_job_id)])
async def download_all_clips(job_id: str, request: Request):
    """Bundle the current version of every clip of a job into one ZIP."""
    await core._ensure_job_files(job_id, request)
    if job_id in core.jobs and core.jobs[job_id].get("user_id") is not None:
        await core._assert_job_owner(request, core.jobs[job_id])
    else:
        await core._assert_disk_job_owner(request, job_id)

    output_dir = os.path.join(core.OUTPUT_DIR, job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
    if not json_files:
        raise HTTPException(status_code=404, detail="Job not found")

    with open(json_files[0], 'r', encoding='utf-8') as f:
        data = json.load(f)

    # The metadata file on disk never carries video_url — the pipeline doesn't
    # write it, it's injected into the in-memory job record. So prefer the live
    # record (it also tracks edits like subtitled_/hook_ renames) and fall back
    # to the canonical name a job/restore rebuilds, instead of finding nothing.
    base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
    mem_clips = ((core.jobs.get(job_id) or {}).get('result') or {}).get('clips') or []

    files = []
    for i, clip in enumerate(data.get('shorts', [])):
        url = None
        if i < len(mem_clips):
            url = (mem_clips[i] or {}).get('video_url')
        url = url or clip.get('video_url')
        filename = (os.path.basename(url.split('/')[-1]) if url
                    else core._canonical_clip_file(output_dir, base_name, i))
        path = os.path.join(output_dir, filename)
        if filename and os.path.exists(path):
            files.append((i, path))

    if not files:
        raise HTTPException(status_code=404, detail="No clip files found for this job")

    # One file per request: two downloads of the same job in the same second
    # used to share a timestamped name, so the second truncated the ZIP the
    # first was still streaming and the first cleanup deleted it under the second.
    zip_path = os.path.join(output_dir, f"clips_{uuid.uuid4().hex}.zip")

    def build_zip():
        # Videos are already compressed; store instead of deflate for speed.
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED) as zf:
            for i, path in files:
                zf.write(path, arcname=f"clip_{i + 1:02d}_{os.path.basename(path)}")

    def remove_zip():
        with suppress(FileNotFoundError):
            os.remove(zip_path)

    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(None, build_zip)
    except BaseException:
        remove_zip()
        raise

    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"silentshorts_clips_{job_id[:8]}.zip",
        background=BackgroundTask(remove_zip),
    )
