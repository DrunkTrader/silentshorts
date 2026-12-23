"""Job control routes (cancel, keep clips, active jobs), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import os
import time
from contextlib import suppress
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from silentshorts.api import app as core
from silentshorts.integrations import publish_queue as _pq

router = APIRouter()


CANCEL_MESSAGE = "Cancelled by the user."


@router.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(core.valid_job_id)])
async def cancel_job(job_id: str, request: Request):
    """Cancel a queued or running job. It is final: the resume
    manifest goes, so a restart does not run it again."""
    job = core.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    status = job.get('status')
    if status not in ('queued', 'processing'):
        raise HTTPException(status_code=409, detail=f"This job is already {status}: nothing to cancel.")
    job['cancel_requested'] = True
    job['status'] = 'cancelled'
    job['logs'].append(CANCEL_MESSAGE)
    core._clear_resume_manifest(job_id)
    with suppress(OSError):
        open(os.path.join(core.OUTPUT_DIR, job_id, core._CANCELLED_FILE), "w").close()
    if status == 'queued':
        await core._notify_job_webhook(job_id)
    else:
        # run_job sees the exit and keeps 'cancelled'; its wrapper
        # frees the slot as for any finished job.
        process = core._job_processes.get(job_id)
        if process is not None and process.poll() is None:
            await asyncio.get_event_loop().run_in_executor(None, core._kill_job_process, process)
    return {"job_id": job_id, "status": "cancelled"}


class KeepRequest(BaseModel):
    until: str


async def _keep_target(job_id, index, request):
    """Job dir and current keeps for a keep call; 404/400 otherwise."""
    job = core.jobs.get(job_id) or core._job_view_from_disk(job_id)
    job_path = os.path.join(core.OUTPUT_DIR, job_id)
    if job is None or not os.path.isdir(job_path):
        raise HTTPException(status_code=404, detail="Job not found")
    if not 0 <= index < len(core._job_clips_view(job_id)):
        raise HTTPException(status_code=400, detail="No clip with that index in this job.")
    return job_path, core._read_keeps(job_path)


@router.post("/api/jobs/{job_id}/clips/{index}/keep", dependencies=[Depends(core.valid_job_id)])
async def keep_clip(job_id: str, index: int, req: KeepRequest, request: Request):
    """Protect one clip's file from the retention sweep until ``until``
    (clamped to now + 61 days). Replaces an earlier keep of the same clip."""
    job_path, keeps = await _keep_target(job_id, index, request)
    try:
        until = datetime.fromisoformat(req.until.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="until must be an ISO 8601 time.")
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if until <= now:
        raise HTTPException(status_code=400, detail="until is in the past.")
    keeps[index] = min(until.astimezone(timezone.utc), now + core.KEEP_MAX_AHEAD)
    core._write_keeps(job_path, keeps)
    return {"job_id": job_id, "index": index, "until": keeps[index].isoformat()}


@router.delete("/api/jobs/{job_id}/clips/{index}/keep", dependencies=[Depends(core.valid_job_id)])
async def unkeep_clip(job_id: str, index: int, request: Request):
    job_path, keeps = await _keep_target(job_id, index, request)
    if keeps.pop(index, None) is not None:
        core._write_keeps(job_path, keeps)
    return {"job_id": job_id, "index": index, "kept": False}


def _job_source_label(job):
    """The link of a URL job, or the uploaded file's name."""
    url = core._job_source_url(job)
    if url:
        return url
    cmd = list((job or {}).get('cmd') or [])
    for i, arg in enumerate(cmd[:-1]):
        if arg in ('-i', '--input'):
            return os.path.basename(str(cmd[i + 1])).split("_", 1)[-1]
    return None


@router.get("/api/jobs/active")
async def active_jobs(request: Request):
    """The queued and processing jobs, and the other work under way: clips being
    re-rendered, and what the bot does (uploads, Google Drive videos)."""
    out = []
    for job_id, job in list(core.jobs.items()):
        if job.get('status') not in ('queued', 'processing'):
            continue
        logs = core._logs_timed(job.get('logs') or [])[0]
        out.append({"job_id": job_id, "status": job['status'],
                    "position": (core.queue_snapshot(job_id) or {}).get('position'),
                    "stage": str(logs[-1])[:200] if logs else None,
                    "source": _job_source_label(job), "started_at": job.get('started_at'),
                    "origin": _pq.job_origin(job_id)})
    edits = [_job_source_label(core.jobs.get(job_id))
             for job_id, lock in list(core._rerender_locks.items()) if lock.locked()]
    return {"jobs": out, "now": time.time(), "edits": edits,
            **_pq.background({j["job_id"] for j in out})}


@router.post("/api/jobs/waiting/{file_id}/cancel")
async def cancel_waiting(file_id: str):
    """Take a Google Drive video someone asked for out of the line. It stays in Drive."""
    if not _pq.forget_asked(file_id):
        raise HTTPException(status_code=404, detail="That video is not waiting any more.")
    return {"file_id": file_id, "status": "cancelled"}
