"""Tweet card routes (avatar, profile, preview), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import contextlib
import os
import subprocess
import tempfile
import uuid
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import Response

from silentshorts.api import app as core

router = APIRouter()


TWEET_CARD_MAX_AVATARS = 20
TWEET_CARD_PLACEHOLDER_HEADLINE = "AOKIJI COULDN'T STAND AFTER THE DUEL BUT AKAINU LET HIM LIVE"


def _saved_tweet_card_profile(profile_path):
    return core.tweet_card_cfg.read_profile_file(profile_path) or {}


@router.post("/api/tweet-card/avatar")
async def tweet_card_avatar(request: Request, file: UploadFile = File(...)):
    """Store an avatar as a square PNG; returns its id for ``profile.avatar``."""
    avatar_dir, _profile, prefix = await core._tweet_card_scope(request)
    data = bytearray()
    while chunk := await file.read(1024 * 1024):
        data.extend(chunk)
        if len(data) > core.tweet_card.AVATAR_UPLOAD_MAX_BYTES:
            raise HTTPException(status_code=413, detail="The image is larger than 5 MB.")
    loop = asyncio.get_event_loop()
    try:
        png = await loop.run_in_executor(None, core.tweet_card.normalise_avatar, bytes(data))
    except core.tweet_card.AvatarRejected as e:
        raise HTTPException(status_code=415, detail=str(e))
    os.makedirs(avatar_dir, exist_ok=True)
    avatar_id = uuid.uuid4().hex
    tmp = os.path.join(avatar_dir, f".tmp_{avatar_id}")
    with open(tmp, "wb") as f:
        f.write(png)
    os.replace(tmp, os.path.join(avatar_dir, f"{avatar_id}.png"))
    stored = sorted((os.path.join(avatar_dir, n) for n in os.listdir(avatar_dir) if n.endswith(".png")),
                    key=os.path.getmtime)
    for old in stored[:-TWEET_CARD_MAX_AVATARS]:
        with contextlib.suppress(OSError):
            os.remove(old)
    return {"id": avatar_id, "url": f"{prefix}/{avatar_id}.png"}


def _tweet_card_profile_view(saved, avatar_dir, prefix):
    """The saved profile, what it renders as, and the URL of its avatar image (None
    when there is none or the file has been pruned)."""
    avatar = (saved.get("profile") or {}).get("avatar")
    on_disk = avatar and os.path.isfile(os.path.join(avatar_dir, f"{avatar}.png"))
    return {"config": saved, "effective": core.tweet_card_cfg.effective(saved),
            "avatar_url": f"{prefix}/{avatar}.png" if on_disk else None}


@router.get("/api/tweet-card/profile")
async def tweet_card_profile_get(request: Request):
    avatar_dir, profile_path, prefix = await core._tweet_card_scope(request)
    return _tweet_card_profile_view(_saved_tweet_card_profile(profile_path), avatar_dir, prefix)


@router.put("/api/tweet-card/profile")
async def tweet_card_profile_put(request: Request):
    """Replace the saved profile with the (partial) config in the body."""
    avatar_dir, profile_path, prefix = await core._tweet_card_scope(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="tweet_card must be a JSON object")
    saved = core._tweet_card_checked(body, avatar_dir)
    os.makedirs(os.path.dirname(profile_path), exist_ok=True)
    core.write_json_atomic(profile_path, saved)
    return _tweet_card_profile_view(saved, avatar_dir, prefix)


@router.post("/api/tweet-card/preview")
async def tweet_card_preview(request: Request):
    """A still of the card over a placeholder frame: the saved profile with the
    body's partial config on top. One render at a time."""
    avatar_dir, profile_path, _prefix = await core._tweet_card_scope(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="tweet_card must be a JSON object")
    body = core._tweet_card_checked(body, avatar_dir)
    config = core.tweet_card_cfg.parse(core.tweet_card_cfg.deep_merge(_saved_tweet_card_profile(profile_path), body))
    card = core.tweet_card.build_card(config, lambda: TWEET_CARD_PLACEHOLDER_HEADLINE, "preview", avatar_dir)
    fd, out = tempfile.mkstemp(suffix=".png", prefix="tweetpreview_")
    os.close(fd)
    try:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, core.tweet_card.render_preview, card, out)
        with open(out, "rb") as f:
            png = f.read()
    except core.tweet_card.RenderBusy:
        raise HTTPException(status_code=503, detail="A card preview is already rendering; try again in a moment.")
    except (core.tweet_card.RemotionUnavailable, subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise HTTPException(status_code=503, detail="Card previews need Remotion and Chrome, which are not available on this server.")
    finally:
        with contextlib.suppress(OSError):
            os.remove(out)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})
