"""The music library and the music layer of finished clips, for the routes.

``keeps_music`` goes on every route that makes a new file of a clip: the edit works
on the file without music, and the music goes back on what it made.
"""
import asyncio
import functools
import glob
import json
import os
import uuid

from fastapi import HTTPException

from silentshorts.api import app as core
from silentshorts.layouts import slot_library
from silentshorts.paths import PROJECT_ROOT
from silentshorts.render import music

MAX_MB = int(os.environ.get("MUSIC_MAX_MB", "200"))
MAX_SECONDS = 15 * 60.0          # of a track; the rest of a longer one is left out
MAX_ITEMS = int(os.environ.get("MUSIC_MAX_ITEMS", "50"))
EXTENSIONS = (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac", ".mp4", ".mov", ".webm", ".mkv")
IMPORT_DIR = os.environ.get("MUSIC_IMPORT_DIR") or os.path.join(PROJECT_ROOT, "music_library")
_lock = asyncio.Lock()


# --- the library --------------------------------------------------------------------
def folder() -> str:
    """Under uploads/, which is never served and whose cleanup skips folders."""
    return os.path.join(core.UPLOAD_DIR, "music_library")


def view(item) -> dict:
    return {k: item.get(k) for k in ("id", "name", "duration", "created", "gain_db")}


def tracks() -> list:
    return [view(i) for i in slot_library.list_items(folder())]


def track(music_id):
    item = slot_library.get(folder(), str(music_id))
    if item is None or not os.path.exists(item["path"]):
        raise HTTPException(status_code=404, detail="That track is not in the music library.")
    return item


async def store(path, name) -> dict:
    """Add the sound of a file to the library. The file itself stays where it is."""
    os.makedirs(folder(), exist_ok=True)
    tmp = os.path.join(folder(), f".tmp_{uuid.uuid4().hex}")
    try:
        async with _lock:   # one at a time: converting is the slow part of a small server
            if len(slot_library.list_items(folder())) >= MAX_ITEMS:
                raise HTTPException(status_code=409, detail=f"The library holds at most {MAX_ITEMS} tracks. "
                                                            "Delete one first.")
            info = await asyncio.to_thread(music.prepare, path, tmp, MAX_SECONDS)
            label = " ".join(str(name or "").split())[:120] or "track"
            return view(slot_library.add(folder(), None, tmp, ".m4a", label, info))
    except music.MusicError as e:
        raise HTTPException(status_code=415, detail=str(e)) from None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


async def import_folder() -> dict:
    """Import the files placed in MUSIC_IMPORT_DIR; a file that joined leaves it."""
    imported, skipped = [], []
    try:
        entries = sorted(os.scandir(IMPORT_DIR), key=lambda e: e.name)
    except OSError:
        return {"imported": imported, "skipped": skipped}
    for entry in entries:
        stem, ext = os.path.splitext(entry.name)
        if entry.name.startswith(".") or ext.lower() not in EXTENSIONS:
            continue
        copy = os.path.join(folder(), f".in_{uuid.uuid4().hex}")
        try:
            os.makedirs(folder(), exist_ok=True)
            if entry.is_symlink() or not await asyncio.to_thread(
                    core._slot_copy_nofollow, entry.path, copy, MAX_MB * 1024 * 1024):
                skipped.append(entry.name)
                continue
            await store(copy, stem)
            os.remove(entry.path)
            imported.append(entry.name)
        except (HTTPException, OSError) as e:
            print(f"Music import skipped {entry.name}: {getattr(e, 'detail', e)}")
            skipped.append(entry.name)
        finally:
            if os.path.exists(copy):
                os.remove(copy)
    return {"imported": imported, "skipped": skipped}


def choice(music_id, volume=None):
    """A checked choice for a job or a clip (400 or 404 otherwise); None for no music."""
    if music_id in (None, ""):
        return None
    try:
        percent = music.volume(volume)
    except music.MusicError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    item = track(music_id)
    return {"id": item["id"], "name": item["name"], "volume": percent, "gain_db": item["gain_db"],
            "path": os.path.abspath(item["path"])}


# --- a finished clip ------------------------------------------------------------------
def _on_disk(job_id):
    files = glob.glob(os.path.join(glob.escape(os.path.join(core.OUTPUT_DIR, job_id)), "*_metadata.json"))
    if not files:
        raise HTTPException(status_code=404, detail="Metadata not found")
    with open(files[0], encoding="utf-8") as f:
        return files[0], json.load(f)


def _clip(job_id, index) -> dict:
    """The clip as it is now: the saved one, with the file that is being served."""
    _path, data = _on_disk(job_id)
    shorts = data.get("shorts") or []
    if not 0 <= index < len(shorts):
        raise HTTPException(status_code=404, detail="Clip not found")
    live = ((core.jobs[job_id].get("result") or {}).get("clips") or [])
    served = (live[index] if index < len(live) else {}).get("video_url") or shorts[index].get("video_url")
    return {**shorts[index], "file": os.path.basename(served or "")}


def _save(job_id, index, filename, record) -> str:
    """Point the clip at ``filename``, in memory and on disk. No await in here: nothing
    else on this loop can write the metadata in between."""
    url = f"/videos/{job_id}/{filename}"
    path, data = _on_disk(job_id)
    live = ((core.jobs[job_id].get("result") or {}).get("clips") or [])
    for clip in [data["shorts"][index]] + ([live[index]] if index < len(live) else []):
        clip["video_url"] = url
        if record:
            clip["music"] = record
        else:
            clip.pop("music", None)
    core.write_json_atomic(path, data, indent=2)
    return url


async def _add(job_id, index, clip, wanted) -> str:
    output_dir = os.path.join(core.OUTPUT_DIR, job_id)
    name = await asyncio.to_thread(music.add_layer, output_dir, clip["file"], wanted)
    return _save(job_id, index, name, music.record(wanted))


async def set_music(job_id, index, wanted) -> str:
    """Add, change or (None) remove the music of a clip; the new video_url."""
    async with core._rerender_locks.setdefault(job_id, asyncio.Lock()):
        clip = _clip(job_id, index)
        try:
            if wanted:
                return await _add(job_id, index, clip, wanted)
        except music.MusicError as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        except (RuntimeError, OSError) as e:
            print(f"Music error: {e}")
            raise HTTPException(status_code=500, detail="The music could not be added.") from None
        output_dir = os.path.join(core.OUTPUT_DIR, job_id)
        name = music.under(output_dir, clip["file"])
        if music.is_mixed(name):
            raise HTTPException(status_code=409, detail="The version of this clip without music is no longer "
                                                        "on the server.")
        os.utime(os.path.join(output_dir, name))   # after a restart the newest file is the clip
        return _save(job_id, index, name, None)


def same_track(job_id, index, volume) -> dict:
    """The music a clip has, at another volume."""
    has = _clip(job_id, index).get("music")
    if not has:
        raise HTTPException(status_code=409, detail="This clip has no music yet. Choose a track first.")
    try:
        return {**has, "volume": music.volume(volume)}
    except music.MusicError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


async def _put_back(job_id, index):
    """The music on what an edit just made; None when the clip has none to add."""
    async with core._rerender_locks.setdefault(job_id, asyncio.Lock()):
        clip = _clip(job_id, index)
        if not clip.get("music") or music.is_mixed(clip["file"]):
            return None
        try:
            return await _add(job_id, index, clip, clip["music"])
        except (music.MusicError, RuntimeError, OSError) as e:
            print(f"Music error: {e}")
            raise HTTPException(status_code=500, detail="The edit is saved, but its music could not be added "
                                                        "again. Add the music once more.") from None


def keeps_music(route):
    """For a route with a ``req`` that names ``job_id`` and ``clip_index``."""
    @functools.wraps(route)
    async def wrapped(*args, **kwargs):
        req = kwargs.get("req") or args[0]
        known = req.job_id in core.jobs
        if known and "input_filename" in type(req).model_fields:
            name = os.path.basename(req.input_filename or "") or _served(req)
            if name:
                req.input_filename = music.under(os.path.join(core.OUTPUT_DIR, req.job_id), name)
        answer = await route(*args, **kwargs)
        if isinstance(answer, dict) and answer.get("new_video_url"):
            answer["new_video_url"] = await _put_back(req.job_id, req.clip_index) or answer["new_video_url"]
        return answer
    return wrapped


def _served(req):
    try:
        return _clip(req.job_id, req.clip_index)["file"]
    except HTTPException:
        return None   # the route says what is wrong
