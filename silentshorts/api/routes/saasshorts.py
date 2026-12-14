"""SaaSShorts routes (AI UGC videos for SaaS products), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import hashlib
import hmac
import os
import uuid
from fastapi import APIRouter, Depends, File, HTTPException, Header, Request, UploadFile
from pydantic import BaseModel
from typing import List, Optional

from silentshorts.api import app as core

router = APIRouter()


# ═══════════════════════════════════════════════════════════════════════
# SaaSShorts: AI UGC Video Generator for SaaS Products
# ═══════════════════════════════════════════════════════════════════════

from silentshorts.integrations.saasshorts import (
    scrape_website,
    research_saas_online,
    analyze_saas,
    generate_scripts,
    generate_full_video,
    generate_actor_images,
    get_elevenlabs_voices,
    DEFAULT_VOICES,
)


class SaaSAnalyzeRequest(BaseModel):
    url: Optional[str] = None
    description: Optional[str] = None  # Manual product/business description
    num_scripts: int = 3
    style: str = "ugc"
    language: str = "en"
    actor_gender: str = "female"


@router.post("/api/saasshorts/analyze")
async def saasshorts_analyze(
    req: SaaSAnalyzeRequest,
    request: Request,
):
    """Analyze a URL or manual description and generate video scripts."""
    gemini_key = await core.resolve_gemini(request)
    if not gemini_key:
        raise core.gemini_missing_error()

    if not req.url and not req.description:
        raise HTTPException(status_code=400, detail="Provide a URL or a product description")
    max_scripts = core._cloud_cfg().SAAS_MAX_SCRIPTS
    if not 1 <= int(req.num_scripts) <= max_scripts:
        raise HTTPException(status_code=400,
                            detail=f"num_scripts must be between 1 and {max_scripts}.")
    core._check_text_length(req.description, core._cloud_cfg().SAAS_DESCRIPTION_MAX_CHARS, "description")

    # Meter the managed Gemini research/analysis (no-op for self-host).
    saas_minutes = core._cloud_config.MANAGED_ANALYSIS_MINUTES if core.BILLING_ENABLED else 0
    reservation_id = await core.reserve_managed_action(request, saas_minutes, "saasshorts", "saasshorts_analyze")

    try:
        loop = asyncio.get_event_loop()

        def run_analysis():
            web_research = None

            if req.url and req.url.strip():
                # URL provided: full scrape + research pipeline
                scraped = scrape_website(req.url)
                web_research = research_saas_online(req.url, gemini_key)
                analysis = analyze_saas(scraped, gemini_key, web_research=web_research)
            else:
                # Manual description: build analysis from description
                analysis = {
                    "product_name": req.description.split(",")[0].strip()[:60] if req.description else "Product",
                    "description": req.description,
                    "value_proposition": req.description,
                    "target_audience": "general audience",
                    "key_features": [req.description],
                    "pain_points": [],
                    "tone": "casual and authentic",
                }

            scripts = generate_scripts(analysis, gemini_key, req.num_scripts, req.style, req.language, req.actor_gender)
            return {
                "analysis": analysis,
                "scripts": scripts,
                "web_research": web_research,
            }

        result = await loop.run_in_executor(None, run_analysis)
        if reservation_id:
            await core._metering.commit_reservation(reservation_id)
        return result

    except Exception as e:
        if reservation_id:
            await core._metering.release_reservation(reservation_id)
        raise HTTPException(status_code=500, detail=str(e))


class SaaSActorRequest(BaseModel):
    actor_description: str
    num_options: int = 3
    product_description: Optional[str] = None


@router.post("/api/saasshorts/actor-upload")
async def saasshorts_actor_upload(request: Request, file: UploadFile = File(...)):
    """Upload a custom actor image (stored locally only, not S3)."""
    # SaaSShorts is part of the paid product — require entitlement in cloud mode
    # (no-op for self-host) so anonymous callers can't drive server work.
    await core.require_managed_entitlement(request)
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="File must be an image")

    try:
        # Bounded read: an actor image has no business being large. Cap it so an
        # anonymous caller can't stream a multi-GB body into RAM (OOM DoS).
        ACTOR_IMAGE_MAX_BYTES = 25 * 1024 * 1024  # 25 MB
        content = await file.read(ACTOR_IMAGE_MAX_BYTES + 1)
        if len(content) > ACTOR_IMAGE_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Image too large (max 25 MB)")

        # Validate minimum size
        if len(content) < 1000:
            raise HTTPException(status_code=400, detail="File too small to be a valid image")

        upload_id = uuid.uuid4().hex[:8]
        # Its own directory with an owner marker, like generated actors: a
        # shared "actor_uploads" folder had no owner for /videos to check.
        dir_name = f"saas_actors_{uuid.uuid4()}"
        upload_dir = os.path.join(core.OUTPUT_DIR, dir_name)
        os.makedirs(upload_dir, exist_ok=True)
        core._write_owner_marker(upload_dir, await core._owner_id(request))
        filename = f"custom_{upload_id}.png"
        file_path = os.path.join(upload_dir, filename)

        with open(file_path, "wb") as f:
            f.write(content)

        return {"url": f"/videos/{dir_name}/{filename}"}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/saasshorts/actor-options")
async def saasshorts_actor_options(
    req: SaaSActorRequest,
    request: Request,
    x_fal_key: Optional[str] = Header(None, alias="X-Fal-Key"),
):
    """Generate multiple actor image options for the user to choose from."""
    await core.require_managed_entitlement(request)
    fal_key = x_fal_key
    if not fal_key:
        raise HTTPException(status_code=400, detail="Missing fal.ai API Key")

    try:
        job_id = str(uuid.uuid4())
        out_dir = os.path.join(core.OUTPUT_DIR, f"saas_actors_{job_id}")
        os.makedirs(out_dir, exist_ok=True)
        core._write_owner_marker(out_dir, await core._owner_id(request))

        loop = asyncio.get_running_loop()
        import functools
        paths = await loop.run_in_executor(
            None,
            functools.partial(
                generate_actor_images,
                req.actor_description, fal_key, out_dir, "actor", req.num_options,
                product_description=req.product_description,
            ),
        )

        # Upload each actor image to public S3 with description
        desc = req.actor_description
        if req.product_description:
            desc += f" (holding {req.product_description})"
        urls = []
        owner_tag = _actor_owner_tag(await core._owner_id(request))
        for p in paths:
            s3_url = core.upload_actor_to_s3(p, description=desc, owner_tag=owner_tag)
            if s3_url:
                urls.append(s3_url)
            else:
                # Fallback to local URL if S3 fails
                urls.append(f"/videos/saas_actors_{job_id}/{os.path.basename(p)}")

        return {"images": urls}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/saasshorts/gallery")
async def saasshorts_video_gallery(limit: int = 50):
    """List all UGC videos from the public gallery."""
    try:
        loop = asyncio.get_running_loop()
        videos = await loop.run_in_executor(None, core.list_video_gallery, limit)
        return {"videos": videos, "total": len(videos)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class SaaSPostRequest(BaseModel):
    job_id: str
    api_key: Optional[str] = None  # BYOK; ignored for managed users
    user_id: Optional[str] = None  # BYOK profile; ignored for managed users
    platforms: List[str]
    title: Optional[str] = None
    description: Optional[str] = None
    scheduled_date: Optional[str] = None
    timezone: Optional[str] = "UTC"


@router.post("/api/saasshorts/post")
async def saasshorts_post_to_socials(req: SaaSPostRequest, request: Request):
    """Post an AI Shorts video to social media via Upload-Post."""
    if req.job_id not in core.saas_jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    upload_key, forced_profile = await core.resolve_upload_post(request, req.api_key)
    if not upload_key:
        raise HTTPException(status_code=400, detail="Missing Upload-Post API key")
    post_user = core.resolve_post_profile(forced_profile, req.user_id)

    job = core.saas_jobs[req.job_id]
    await core._assert_job_owner(request, job)
    await core._check_social_post_rate(request)
    result = job.get("result")
    if not result or not result.get("video_url"):
        raise HTTPException(status_code=400, detail="No video available for this job")

    try:
        # Resolve video file path
        video_url = result["video_url"]  # e.g. /videos/saas_xxx/slug_final.mp4
        rel_path = video_url.replace("/videos/", "")
        file_path = os.path.join(core.OUTPUT_DIR, rel_path)

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail=f"Video file not found")

        script = result.get("script", {})
        final_title = req.title or script.get("title", "AI Short")
        final_description = req.description or script.get("caption", "")
        if not final_description:
            final_description = script.get("full_narration", "Check this out!")

        url = "https://api.upload-post.com/api/upload"
        headers = {"Authorization": f"Apikey {upload_key}"}

        data_payload = {
            "user": post_user,
            "title": final_title,
            "platform[]": req.platforms,
            "async_upload": "true",
        }

        if req.scheduled_date:
            data_payload["scheduled_date"] = req.scheduled_date
            if req.timezone:
                data_payload["timezone"] = req.timezone

        if "tiktok" in req.platforms:
            data_payload["tiktok_title"] = final_description
            data_payload["post_mode"] = core.TIKTOK_POST_MODE
        if "instagram" in req.platforms:
            data_payload["instagram_title"] = final_description
            data_payload["media_type"] = "REELS"
        if "youtube" in req.platforms:
            data_payload["youtube_title"] = core.youtube_title(final_title)
            data_payload["youtube_description"] = final_description
            data_payload["privacyStatus"] = "public"

        filename = os.path.basename(file_path)
        print(f"📡 [AI Shorts] Sending to Upload-Post: {req.platforms}")
        response = await asyncio.to_thread(
            core._post_video_blocking, url, headers, data_payload, file_path, filename, 120.0
        )

        if response.status_code not in [200, 201, 202]:
            raise HTTPException(status_code=response.status_code, detail=f"Upload-Post Error: {response.text}")

        return response.json()

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ [AI Shorts] Post Exception: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _actor_owner_tag(user_id) -> Optional[str]:
    """Opaque per-user folder name for private actor images (no user id in
    the bucket). None off cloud, where actors stay in the shared gallery."""
    secret = core._media_secret()
    if not secret or user_id is None:
        return None
    return hmac.new(secret.encode(), f"actor:{user_id}".encode(),
                    hashlib.sha256).hexdigest()[:24]


@router.get("/api/saasshorts/actor-gallery")
async def saasshorts_actor_gallery(request: Request):
    """The shared actor gallery, plus the signed-in caller's own actors."""
    try:
        owner_tag = _actor_owner_tag(await core._owner_id(request))
        loop = asyncio.get_running_loop()
        images = await loop.run_in_executor(None, core.list_actor_gallery, owner_tag)
        return {"images": images}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class SaaSGenerateRequest(BaseModel):
    script: dict
    voice_id: Optional[str] = None
    actor_description: Optional[str] = None
    selected_actor_url: Optional[str] = None  # Pre-selected actor image URL
    retry_job_id: Optional[str] = None
    video_mode: str = "lowcost"  # "lowcost" or "premium"
    # Publishing to the public /gallery is opt-in: generated videos carry the
    # user's product name, URL and full script.
    share_to_gallery: bool = False


@router.post("/api/saasshorts/generate")
async def saasshorts_generate(
    req: SaaSGenerateRequest,
    request: Request,
    x_fal_key: Optional[str] = Header(None, alias="X-Fal-Key"),
    x_elevenlabs_key: Optional[str] = Header(None, alias="X-ElevenLabs-Key"),
):
    """Generate a SaaS UGC video from a script. Returns a job_id for polling."""
    await core.require_managed_entitlement(request)
    fal_key = x_fal_key
    elevenlabs_key = x_elevenlabs_key

    if not fal_key:
        raise HTTPException(status_code=400, detail="Missing fal.ai API Key (X-Fal-Key header)")
    if not elevenlabs_key:
        raise HTTPException(status_code=400, detail="Missing ElevenLabs API Key (X-ElevenLabs-Key header)")

    # Support retry: reuse output_dir so cached assets (image, voice, head, broll) are kept
    reused = False
    if req.retry_job_id:
        # Retry ids are the uuid4 this endpoint minted. Anything else ("x/../thumbnails")
        # would resolve to a shared folder with no .owner and hand it to the caller.
        if not core._is_uuid_id(req.retry_job_id):
            raise HTTPException(status_code=400, detail="Invalid retry_job_id")
        # Check memory first, then disk. _safe_under() blocks a crafted
        # retry_job_id like "../../tmp/x" from escaping OUTPUT_DIR (the listdir
        # below deletes files and the pipeline writes here). A known in-memory
        # job keeps its trusted stored path.
        if req.retry_job_id in core.saas_jobs:
            await core._assert_job_owner(request, core.saas_jobs[req.retry_job_id])
            old_dir = core.saas_jobs[req.retry_job_id]["output_dir"]
        else:
            old_dir = core._safe_under(core.OUTPUT_DIR, f"saas_{req.retry_job_id}")
            # After a restart only the marker remembers whose directory it is.
            disk_owner = core._read_owner_marker(old_dir) if old_dir else None
            if core.BILLING_ENABLED and disk_owner is not None:
                caller = await core._owner_id(request)
                if caller is None or str(caller) != disk_owner:
                    raise HTTPException(status_code=404, detail="Not found")

        if old_dir and os.path.isdir(old_dir):
            job_id = req.retry_job_id
            job_output_dir = old_dir
            reused = True
            # Clear the 0-byte final video so pipeline re-generates it
            for f in os.listdir(old_dir):
                fp = os.path.join(old_dir, f)
                if f.endswith("_final.mp4") and os.path.getsize(fp) == 0:
                    os.remove(fp)
            core.saas_jobs[job_id] = {
                "user_id": await core._owner_id(request),
                "status": "processing",
                "logs": core._TimedLog([f"Retrying job {job_id[:8]}... reusing cached assets from disk."]),
                "result": None,
                "output_dir": job_output_dir,
            }
            core._write_owner_marker(job_output_dir, core.saas_jobs[job_id]["user_id"])

    if not reused:
        job_id = str(uuid.uuid4())
        job_output_dir = os.path.join(core.OUTPUT_DIR, f"saas_{job_id}")
        os.makedirs(job_output_dir, exist_ok=True)
        core.saas_jobs[job_id] = {
            "user_id": await core._owner_id(request),
            "status": "processing",
            "logs": core._TimedLog(["SaaSShorts job started."]),
            "result": None,
            "output_dir": job_output_dir,
        }
        core._write_owner_marker(job_output_dir, core.saas_jobs[job_id]["user_id"])

    # If user selected a pre-generated actor, resolve it to a local path
    selected_actor_path = None
    if req.selected_actor_url:
        if req.selected_actor_url.startswith("http"):
            # Download from S3 public URL to job output dir
            import httpx
            from silentshorts.api.security_utils import assert_public_url
            actor_local = os.path.join(job_output_dir, "selected_actor.png")

            def _fetch_actor():
                # SSRF guard: block private / metadata hosts before fetching.
                from silentshorts.pipeline import ssrf_guard
                safe_actor_url = assert_public_url(req.selected_actor_url)
                with ssrf_guard.guarded(), httpx.Client(timeout=30.0) as client:
                    resp = client.get(safe_actor_url)
                if resp.status_code != 200:
                    return None
                with open(actor_local, "wb") as f:
                    f.write(resp.content)
                return actor_local

            try:
                # Off the event loop: DNS check + a download of up to 30 s.
                selected_actor_path = await asyncio.to_thread(_fetch_actor)
            except Exception:
                pass
        else:
            # Sanitize against traversal — the client controls selected_actor_url.
            rel_actor = req.selected_actor_url.split("?", 1)[0].replace("/videos/", "").lstrip("/")
            src = core._safe_under(core.OUTPUT_DIR, rel_actor)
            if src and core.BILLING_ENABLED:
                # Only the caller's own files. The shared pre-marker folder of
                # custom uploads has no owner to check and is let through.
                segment = rel_actor.split("/", 1)[0]
                owner = await core._media_owner("videos", segment)
                caller = core.saas_jobs.get(job_id, {}).get("user_id")
                if owner is None:
                    if segment != "actor_uploads":
                        src = None
                elif caller is None or str(caller) != owner:
                    src = None
            if src and os.path.exists(src):
                selected_actor_path = src

    config = {
        "fal_key": fal_key,
        "elevenlabs_key": elevenlabs_key,
        "voice_id": req.voice_id or "21m00Tcm4TlvDq8ikWAM",
        "actor_description": req.actor_description,
        "selected_actor_path": selected_actor_path,
        "video_mode": req.video_mode,
    }

    async def run_generation():
        await core.concurrency_semaphore.acquire()
        try:
            loop = asyncio.get_running_loop()

            def log_msg(msg):
                print(f"[SaaSShorts Job {job_id[:8]}] {msg}")
                if job_id in core.saas_jobs:
                    core.saas_jobs[job_id]["logs"].append(msg)

            def run():
                return generate_full_video(req.script, config, job_output_dir, log_msg)

            result = await loop.run_in_executor(None, run)

            if job_id in core.saas_jobs:
                video_filename = result["video_filename"]
                core.saas_jobs[job_id]["status"] = "completed"
                core.saas_jobs[job_id]["result"] = {
                    "video_url": f"/videos/saas_{job_id}/{video_filename}",
                    "video_filename": video_filename,
                    "duration": result.get("duration", 0),
                    "cost_estimate": result.get("cost_estimate", {}),
                    "script": req.script,
                }
                core.saas_jobs[job_id]["logs"].append("Video generation completed!")

                # Upload to public gallery — opt-in only: the metadata carries
                # the user's product name, URL and full script.
                if req.share_to_gallery:
                    try:
                        gallery_meta = {
                            "title": req.script.get("title", "Untitled"),
                            "hook_text": req.script.get("hook_text", ""),
                            "caption": req.script.get("caption", ""),
                            "hashtags": req.script.get("hashtags", []),
                            "full_narration": req.script.get("full_narration", ""),
                            "actor_description": req.script.get("actor_description", ""),
                            "style": req.script.get("style", "ugc"),
                            "language": req.script.get("language", "en"),
                            "duration": result.get("duration", 0),
                            "video_mode": req.video_mode,
                            "product_name": req.script.get("_product_name", ""),
                            "product_url": req.script.get("_product_url", ""),
                            "segments": req.script.get("segments", []),
                            "cost_estimate": result.get("cost_estimate", {}),
                        }
                        gallery_result = core.upload_video_to_gallery(
                            video_path=result["video_path"],
                            actor_image_path=result.get("actor_image", ""),
                            metadata=gallery_meta,
                            video_id=job_id[:8],
                        )
                        if gallery_result:
                            core.saas_jobs[job_id]["result"]["gallery_video_id"] = gallery_result["video_id"]
                            log_msg("📤 Uploaded to public gallery.")
                    except Exception as gallery_err:
                        log_msg(f"⚠️ Gallery upload skipped: {gallery_err}")

        except Exception as e:
            print(f"[SaaSShorts] ❌ Job {job_id} failed: {e}")
            if job_id in core.saas_jobs:
                core.saas_jobs[job_id]["status"] = "failed"
                core.saas_jobs[job_id]["logs"].append(f"Error: {str(e)}")
        finally:
            core.concurrency_semaphore.release()

    asyncio.create_task(run_generation())

    return {"job_id": job_id, "status": "processing"}


@router.get("/api/saasshorts/status/{job_id}", dependencies=[Depends(core.valid_job_id)])
async def saasshorts_status(job_id: str, request: Request):
    """Poll SaaSShorts job status."""
    if job_id not in core.saas_jobs:
        raise HTTPException(status_code=404, detail="SaaSShorts job not found")

    job = core.saas_jobs[job_id]
    await core._assert_job_owner(request, job)
    return {
        "status": job["status"],
        "logs": job["logs"],
        "result": job.get("result"),
    }


@router.get("/api/saasshorts/voices")
async def saasshorts_voices(
    x_elevenlabs_key: Optional[str] = Header(None, alias="X-ElevenLabs-Key"),
):
    """List available ElevenLabs voices."""
    if x_elevenlabs_key:
        try:
            loop = asyncio.get_event_loop()
            voices = await loop.run_in_executor(
                None, get_elevenlabs_voices, x_elevenlabs_key
            )
            if voices:
                return {"voices": voices, "source": "elevenlabs"}
        except Exception:
            pass

    # Fallback to default voices
    return {
        "voices": [
            {"voice_id": vid, "name": name, "category": "default"}
            for name, vid in DEFAULT_VOICES.items()
        ],
        "source": "defaults",
    }
