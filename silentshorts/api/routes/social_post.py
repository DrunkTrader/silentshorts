"""Social posting routes (Upload-Post publish, status, account), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import httpx
import os
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from typing import List, Optional

from silentshorts.api import app as core

router = APIRouter()


class SocialPostRequest(BaseModel):
    job_id: str
    clip_index: int
    api_key: Optional[str] = None  # BYOK; ignored for managed users
    user_id: Optional[str] = None  # BYOK profile; ignored for managed users
    platforms: List[str] # ["tiktok", "instagram", "youtube"]
    # Optional overrides if frontend wants to edit them
    title: Optional[str] = None
    description: Optional[str] = None
    scheduled_date: Optional[str] = None # ISO-8601 string
    timezone: Optional[str] = "UTC"


# Async uploads started here, so the status proxy below only ever answers the
# account that started them (managed users share one Upload-Post key).
# request_id -> owner id; in memory, an unknown id after a restart is "unknown".
_post_request_owners: dict = {}


async def _platforms_needing_reconnect(profile, platforms):
    """Requested platforms whose Upload-Post login has expired (reauth_required).

    Upload-Post accepts an async upload to such an account and fails it later,
    out of sight: "it worked once and never again" (cancel survey, 1-oct-2026).
    Fail-open: any error reading the accounts lets the upload go ahead.
    """
    try:
        from silentshorts.cloud.autopilot import fetch_social_accounts
        accounts = await fetch_social_accounts(profile)
    except Exception:
        return []
    return [p for p in platforms if (accounts.get(p) or {}).get("reauth_required")]


@router.post("/api/social/post", dependencies=[Depends(core._feature_on("social_post"))])
async def post_to_socials(req: SocialPostRequest, request: Request):
    await core._ensure_job_files(req.job_id, request)
    if req.job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    # Resolve the Upload-Post key + profile. For managed users the server key is
    # used and their own profile is forced (body api_key / user_id are ignored).
    upload_key, forced_profile = await core.resolve_upload_post(request, req.api_key)
    if not upload_key:
        raise HTTPException(status_code=400, detail="Missing Upload-Post API key")
    post_user = core.resolve_post_profile(forced_profile, req.user_id)

    job = core.jobs[req.job_id]
    await core._assert_job_owner(request, job)
    if 'result' not in job or 'clips' not in job['result']:
        raise HTTPException(status_code=400, detail="Job result not available")
    await core._check_social_post_rate(request)

    if core.BILLING_ENABLED and forced_profile:
        stale = await _platforms_needing_reconnect(post_user, req.platforms)
        if stale:
            print(f"[social-post-failed] request=none platform={','.join(stale)} "
                  f"status=reauth_required message='refused before upload: reconnect needed'")
            names = ", ".join(p.capitalize() if p != "youtube" else "YouTube" for p in stale)
            raise HTTPException(status_code=409, detail=(
                f"Reconnect {names} first: its login has expired, so the post would "
                "fail. Use \"connect socials\" and try again."))

    try:
        clip = job['result']['clips'][req.clip_index]
        # Video URL is relative /videos/..., we need absolute file path
        # clip['video_url'] is like "/videos/{job_id}/{filename}"
        # We constructed it as: f"/videos/{job_id}/{clip_filename}"
        # And file is at f"{OUTPUT_DIR}/{job_id}/{clip_filename}"
        
        filename = clip['video_url'].split('/')[-1]
        file_path = os.path.join(core.OUTPUT_DIR, req.job_id, filename)
        
        if not os.path.exists(file_path):
             raise HTTPException(status_code=404, detail=f"Video file not found: {file_path}")

        # Construct parameters for Upload-Post API
        # Fallbacks
        final_title = req.title or clip.get('title', 'Viral Short')
        final_description = req.description or clip.get('video_description_for_instagram') or clip.get('video_description_for_tiktok') or "Check this out!"
        
        # Prepare form data
        url = "https://api.upload-post.com/api/upload"
        headers = {
            "Authorization": f"Apikey {upload_key}"
        }

        # Prepare data as dict (httpx handles lists for multiple values)
        data_payload = {
            "user": post_user,
            "title": final_title,
            "platform[]": req.platforms, # Pass list directly
            "async_upload": "true"  # Enable async upload
        }

        # Add scheduling if present
        if req.scheduled_date:
            data_payload["scheduled_date"] = req.scheduled_date
            if req.timezone:
                data_payload["timezone"] = req.timezone
        
        # Add Platform specifics
        if "tiktok" in req.platforms:
             data_payload["tiktok_title"] = final_description
             data_payload["post_mode"] = core.TIKTOK_POST_MODE
             
        if "instagram" in req.platforms:
             data_payload["instagram_title"] = final_description
             data_payload["media_type"] = "REELS"

        if "youtube" in req.platforms:
             yt_title = req.title or clip.get('video_title_for_youtube_short', final_title)
             data_payload["youtube_title"] = core.youtube_title(yt_title)
             data_payload["youtube_description"] = final_description
             data_payload["privacyStatus"] = "public"

        # The upload is a blocking multipart POST of the whole clip (tens of
        # seconds for TikTok+YouTube). Run inline, it froze the event loop:
        # 23-sep-2026 19:47:48 UTC one post stalled every request, /health
        # included, for 42 s and the uptime monitor paged "silentshorts-api
        # down". It runs in a worker thread so the API keeps answering.
        print(f"📡 Sending to Upload-Post for platforms: {req.platforms}")
        response = await asyncio.to_thread(
            core._post_video_blocking, url, headers, data_payload, file_path, filename, 120.0
        )

        if response.status_code not in [200, 201, 202]: # Added 201
             print(f"❌ Upload-Post Error: {response.text}")
             raise HTTPException(status_code=response.status_code, detail=f"Vendor API Error: {response.text}")

        out = response.json()
        if isinstance(out, dict) and out.get("request_id"):
            _post_request_owners[str(out["request_id"])] = await core._owner_id(request)
        return out

    except Exception as e:
        print(f"❌ Social Post Exception: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/social/post-status/{request_id}")
async def social_post_status(request_id: str, request: Request):
    """Where an async upload started by /api/social/post really ended up.

    A 200 from the upload only means Upload-Post accepted the file; the post
    itself can still fail per platform, and the dashboard used to say "Posted
    successfully!" either way.
    """
    owner = _post_request_owners.get(request_id)
    if owner is None:
        return {"status": "unknown"}
    if owner != await core._owner_id(request):
        raise HTTPException(status_code=404, detail="Not found")
    upload_key, _ = await core.resolve_upload_post(request, None)
    if not upload_key:
        return {"status": "unknown"}
    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            resp = await client.get("https://api.upload-post.com/api/uploadposts/status",
                                    headers={"Authorization": f"Apikey {upload_key}"},
                                    params={"request_id": request_id})
            data = resp.json()
        except Exception:
            return {"status": "unknown"}
    results = [
        {"platform": r.get("platform"), "success": r.get("success"),
         "message": r.get("message") or r.get("error")}
        for r in (data.get("results") or []) if isinstance(r, dict)
    ] if isinstance(data, dict) else []
    status = (data or {}).get("status") or "unknown"
    _log_post_failures(request_id, status, results)
    return {"status": status, "results": results}


# request_ids whose failure is already in the log: the dashboard polls every
# 5 s, so the same failed post would otherwise be logged a dozen times.
_logged_post_failures: set = set()


def _log_post_failures(request_id, status, results):
    """One greppable line per failed platform of a post ("[social-post-failed]").

    The dashboard shows the reason to the user, but nothing kept it server-side:
    12 failures in a day (mostly TikTok, 25-oct-2026) left no trace of why.
    Platform, Upload-Post status and its message only: no user data.
    """
    failed = [r for r in results if r.get("success") is False]
    if status == "failed" and not failed:
        failed = [{"platform": "all", "message": "status failed without per-platform results"}]
    if not failed or request_id in _logged_post_failures:
        return
    if len(_logged_post_failures) > 5000:
        _logged_post_failures.clear()
    _logged_post_failures.add(request_id)
    for r in failed:
        msg = " ".join(str(r.get("message") or "").split())[:300]
        print(f"[social-post-failed] request={request_id} platform={r.get('platform')} "
              f"status={status} message={msg!r}")

SOCIAL_PLATFORMS = ("tiktok", "instagram", "youtube")


async def _managed_social_user(request, api_key, profile):
    """The caller's own profile and what it has connected, fetched alone (the
    account-wide list holds every user's profile). With no profile yet there is
    nothing to fetch: the name it will get is returned with nothing connected,
    and the connect page creates it."""
    if not profile:
        user = await core._user_from_request(request)
        name = core.cloud.social_profiles.profile_username_for(user.id)
        return {"profiles": [{"username": name, "connected": []}]}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(f"https://api.upload-post.com/api/uploadposts/users/{profile}",
                                headers={"Authorization": f"Apikey {api_key}"})
    if resp.status_code == 404:
        return {"profiles": [{"username": profile, "connected": []}]}
    if resp.status_code != 200:
        print(f"❌ Upload-Post profile fetch error: {resp.status_code}")
        raise HTTPException(status_code=resp.status_code, detail="Failed to fetch user profile")
    socials = ((resp.json() or {}).get("profile") or {}).get("social_accounts") or {}
    connected = [p for p in SOCIAL_PLATFORMS if isinstance(socials.get(p), dict)]
    return {"profiles": [{"username": profile, "connected": connected}]}


@router.get("/api/social/user")
async def get_social_user(request: Request):
    """Proxy to fetch user profiles from Upload-Post.

    BYOK: uses the caller's key and returns all profiles on that account.
    Managed: uses the server key but returns ONLY the caller's own profile.
    """
    api_key, forced_profile = await core.resolve_upload_post(request, None)
    if not api_key:
         raise HTTPException(status_code=400, detail="Missing X-Upload-Post-Key header")

    if core.BILLING_ENABLED:
        return await _managed_social_user(request, api_key, forced_profile)

    url = "https://api.upload-post.com/api/uploadposts/users"
    print(f"🔍 Fetching User ID from: {url}")
    headers = {"Authorization": f"Apikey {api_key}"}
    
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                print(f"❌ Upload-Post User Fetch Error: {resp.text}")
                raise HTTPException(status_code=resp.status_code, detail=f"Failed to fetch user: {resp.text}")
            
            data = resp.json()
            # Never log the body: on the managed key it lists every profile
            # on the account (usernames, redirect URLs), ~2 MB per call.
            _n = len(data.get('profiles') or []) if isinstance(data, dict) else 0
            print(f"🔍 Upload-Post users: {_n} profiles")
            
            user_id = None
            # The structure is {'success': True, 'profiles': [{'username': '...'}, ...]}
            profiles_list = []
            if isinstance(data, dict):
                 raw_profiles = data.get('profiles', [])
                 if isinstance(raw_profiles, list):
                     for p in raw_profiles:
                         username = p.get('username')
                         if username:
                             # Determine connected platforms
                             socials = p.get('social_accounts', {})
                             connected = []
                             # Check typical platforms
                             for platform in ['tiktok', 'instagram', 'youtube']:
                                 account_info = socials.get(platform)
                                 # If it's a dict and typically has data, or just not empty string
                                 if isinstance(account_info, dict):
                                     connected.append(platform)
                             
                             profiles_list.append({
                                 "username": username,
                                 "connected": connected
                             })
            
            # Managed users must only ever see their own profile.
            if forced_profile is not None:
                profiles_list = [p for p in profiles_list if p.get("username") == forced_profile]

            if not profiles_list:
                # Fallback if no profiles found
                return {"profiles": [], "error": "No profiles found"}

            return {"profiles": profiles_list}
            
            
        except Exception as e:
             raise HTTPException(status_code=500, detail=str(e))
