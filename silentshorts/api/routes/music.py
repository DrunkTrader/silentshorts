"""Music routes: the library of tracks, and the background music of a finished clip."""
import os
import shutil
import uuid
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from silentshorts.api import app as core
from silentshorts.api import clip_music
from silentshorts.api.routes.slot_split import fetch_link
from silentshorts.layouts import slot_library

router = APIRouter()


@router.get("/api/music")
async def music_list():
    return {"items": clip_music.tracks()}


@router.post("/api/music")
async def music_add(file: Optional[UploadFile] = File(None), url: Optional[str] = Form(None),
                    name: Optional[str] = Form(None)):
    """Add a track: a ``file`` (audio, or a video whose sound is used) or a ``url`` the
    server downloads. ``name`` overrides the shown name."""
    url = (url or "").strip() or None
    if (file is None) == (url is None):
        raise HTTPException(status_code=400, detail="Send either a file or a url.")
    work = os.path.join(clip_music.folder(), f".in_{uuid.uuid4().hex}")
    os.makedirs(work)
    limit = clip_music.MAX_MB * 1024 * 1024
    too_large = HTTPException(status_code=413, detail=f"File too large. Max size {clip_music.MAX_MB}MB")
    try:
        if url:
            path, title = await fetch_link(url, _fetch_sound, work)
            if not path or not os.path.isfile(path):
                raise HTTPException(status_code=400, detail="Could not download that link.")
            if os.path.getsize(path) > limit:
                raise too_large
            return await clip_music.store(path, name or title)
        fname = os.path.basename((file.filename or "").replace("\\", "/")) or "track"
        stem, ext = os.path.splitext(fname)
        if ext.lower() not in clip_music.EXTENSIONS:
            raise HTTPException(status_code=415, detail="Send an audio file (MP3, M4A, WAV, OGG, FLAC) or a video.")
        path, size = os.path.join(work, "in" + ext.lower()), 0
        with open(path, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise too_large
                out.write(chunk)
        return await clip_music.store(path, name or stem)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _fetch_sound(url, work_dir, allow_paid, route):
    from silentshorts.pipeline.main import download_youtube_video
    return download_youtube_video(url, work_dir, allow_paid=allow_paid, route_out=route, audio_only=True,
                                  cap_minutes=clip_music.MAX_SECONDS / 60)


@router.post("/api/music/import")
async def music_import():
    """Import MUSIC_IMPORT_DIR into the library."""
    return await clip_music.import_folder()


@router.get("/api/music/{music_id}/audio")
async def music_audio(music_id: str):
    return FileResponse(clip_music.track(music_id)["path"], media_type="audio/mp4")


@router.delete("/api/music/{music_id}")
async def music_delete(music_id: str):
    """Clips that already have the track keep it: their job has its own copy."""
    if not slot_library.delete(clip_music.folder(), None, music_id):
        raise HTTPException(status_code=404, detail="Not found")
    return {"success": True}


class ClipMusicRequest(BaseModel):
    job_id: str
    clip_index: int
    music_id: Optional[str] = None      # None with a volume: keep the track the clip has
    volume: Optional[float] = None      # percent of the clip's own loudness; both None: no music


@router.post("/api/clip/music")
async def clip_music_set(req: ClipMusicRequest):
    """Add background music to a finished clip, change its volume, or remove it. The
    picture is copied, so it takes seconds."""
    job = core.jobs.get(req.job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != "completed":
        # main.py rewrites metadata.json until it exits.
        raise HTTPException(status_code=409, detail="The job is not finished yet.")
    wanted = clip_music.choice(req.music_id, req.volume)
    if wanted is None and req.volume is not None:
        wanted = clip_music.same_track(req.job_id, req.clip_index, req.volume)
    url = await clip_music.set_music(req.job_id, req.clip_index, wanted)
    return {"success": True, "new_video_url": url, "music": wanted and clip_music.music.record(wanted)}
