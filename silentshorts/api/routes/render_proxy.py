"""Remotion render proxy routes, split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import os
import re
import uuid
from fastapi import APIRouter, HTTPException, Request
from typing import Dict, Optional

from silentshorts.api import app as core

router = APIRouter()


# --- Remotion Render Proxy ---
RENDER_SERVICE_URL = os.getenv("RENDER_SERVICE_URL", "http://renderer:3100")
# render id -> owner user id (None for self-host / BYOK), for the status poll.
_render_owners: Dict[str, Optional[str]] = {}

RENDER_MAX_FRAMES = int(os.getenv("RENDER_MAX_FRAMES", str(60 * 60 * 5)))  # 5 min at 60 fps
RENDER_MAX_SIDE = int(os.getenv("RENDER_MAX_SIDE", "2160"))


async def _check_render_body(request, body):
    """What the render service may be asked to do, decided here: it trusts
    its caller, writes under OUTPUT_DIR/<jobId> and loads ``videoUrl`` in a
    headless browser. In cloud mode the job must be the caller's and the
    video one of its files; everywhere the size of the render is bounded."""
    if not isinstance(body, dict) or not isinstance(body.get("props"), dict):
        raise HTTPException(status_code=400, detail="Invalid render request")
    job_id = str(body.get("jobId") or "")
    if not core._JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="jobId must be a job id")
    props = body["props"]
    try:
        frames, fps = int(props.get("durationInFrames")), float(props.get("fps"))
        width, height = int(props.get("width")), int(props.get("height"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid render dimensions")
    if not (0 < frames <= RENDER_MAX_FRAMES and 0 < fps <= 120
            and 0 < width <= RENDER_MAX_SIDE and 0 < height <= RENDER_MAX_SIDE):
        raise HTTPException(status_code=413, detail=(
            f"Render too large: at most {RENDER_MAX_FRAMES} frames, 120 fps and "
            f"{RENDER_MAX_SIDE}px a side."))
    if core.BILLING_ENABLED:
        # The dashboard's media URLs carry its media token (?mt=); the render
        # service reads the file from disk, so the query is dropped here.
        video_url = str(props.get("videoUrl") or "").split("#", 1)[0].split("?", 1)[0]
        if not re.search(rf"(^|//[^/]+)/videos/{job_id}/[^/?#]+$", video_url):
            raise HTTPException(status_code=400, detail="videoUrl must be a file of this job")
        props["videoUrl"] = video_url
        record = core._job_record(job_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Job not found")
        await core._assert_job_owner(request, record)


@router.post("/api/render")
async def proxy_render(request: Request):
    """Proxy render requests to the Node.js Remotion render service."""
    await core.require_managed_entitlement(request)
    import httpx
    body = await request.json()
    await _check_render_body(request, body)
    render_minutes = core._cloud_config.RENDER_MINUTES if core.BILLING_ENABLED else 0
    reservation_id = await core.reserve_managed_action(
        request, render_minutes, str(uuid.uuid4()), "render")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(f"{RENDER_SERVICE_URL}/render", json=body)
        result = resp.json()
        if isinstance(result, dict) and result.get("renderId"):
            _render_owners[str(result["renderId"])] = await core._owner_id(request)
        if reservation_id:
            await core._metering.commit_reservation(reservation_id)
        return result
    except Exception as e:
        if reservation_id:
            await core._metering.release_reservation(reservation_id)
        raise HTTPException(status_code=502, detail=f"Render service unavailable: {e}")

@router.get("/api/render/{render_id}")
async def proxy_render_status(render_id: str, request: Request):
    """Proxy render status polling to the Node.js Remotion render service."""
    import httpx
    # The id goes into the upstream path: ids are uuids, nothing else passes.
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", render_id or ""):
        raise HTTPException(status_code=404, detail="Not found")
    if core.BILLING_ENABLED:
        # Only the account that started the render may poll it (and read its
        # output URL). An id this instance never issued is refused rather than
        # passed through.
        if render_id not in _render_owners:
            raise HTTPException(status_code=404, detail="Not found")
        await core._assert_job_owner(request, {"user_id": _render_owners[render_id]})
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{RENDER_SERVICE_URL}/render/{render_id}")
            return resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Render service unavailable: {e}")
