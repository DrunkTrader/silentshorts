"""Social analytics and scheduled-post routes (thin proxies over Upload-Post), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import httpx
import time
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Request
from typing import Optional

from silentshorts.api import app as core

router = APIRouter()


# Read-only mirrors of the posting flow (/api/social/post in app.py): managed users are locked to their
# own profile (the body/query profile is ignored), BYOK callers bring their own
# key and pick the profile with ?user=.

# Separate bucket from _probe_times: analytics polling must not eat into the
# metering-probe allowance, and vice versa. Protects the managed Upload-Post
# key's vendor rate limits from a runaway polling loop.
_analytics_times: dict = {}  # user_id -> [monotonic timestamps]
ANALYTICS_PER_HOUR = 60


def _check_analytics_rate(user_id):
    now = time.monotonic()
    times = _analytics_times.setdefault(str(user_id), [])
    times[:] = [t for t in times if now - t < 3600]
    if len(times) >= ANALYTICS_PER_HOUR:
        raise HTTPException(status_code=429,
                            detail="Too many analytics requests this hour. Please slow down.")
    times.append(now)


async def _social_analytics_auth(request: Request, byok_profile: Optional[str]):
    api_key, forced_profile = await core.resolve_upload_post(request, None)
    if not api_key:
        if core.BILLING_ENABLED:
            # Signed-in free user (or no auth at all): social posting is
            # paid-only in cloud, so there are no posts to measure either.
            raise core.payment_required("no_plan", "Social analytics needs an active SilentShorts plan.")
        raise HTTPException(status_code=400, detail="Missing X-Upload-Post-Key header")
    if forced_profile:
        user = await core._user_from_request(request)
        if user:
            _check_analytics_rate(user.id)
    return api_key, core.resolve_post_profile(forced_profile, byok_profile)


async def _upload_post_get(api_key: str, url: str, params: dict):
    headers = {"Authorization": f"Apikey {api_key}"}
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.get(url, headers=headers, params=params)
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=f"Vendor API Error: {resp.text}")
    return resp.json()


@router.get("/api/social/analytics")
async def social_profile_analytics(
    request: Request,
    platforms: str = "tiktok,instagram,youtube",
    user: Optional[str] = None,
):
    """Aggregated profile analytics: followers, views, engagement per platform."""
    api_key, profile = await _social_analytics_auth(request, user)
    return await _upload_post_get(
        api_key,
        f"https://api.upload-post.com/api/analytics/{profile}",
        {"platforms": platforms},
    )


@router.get("/api/social/analytics/posts")
async def social_post_analytics(
    request: Request,
    platform: Optional[str] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    user: Optional[str] = None,
):
    """Per-post metrics for the profile's published posts (Upload-Post cache)."""
    api_key, profile = await _social_analytics_auth(request, user)
    params = {"user": profile}
    for key, value in (("platform", platform), ("limit", limit),
                       ("cursor", cursor), ("since", since), ("until", until)):
        if value is not None:
            params[key] = value
    return await _upload_post_get(
        api_key,
        "https://api.upload-post.com/api/uploadposts/post-analytics/cached",
        params,
    )


_PERIOD_DAYS = {"last_day": 1, "last_week": 7, "last_month": 30,
                "last_3months": 90, "last_year": 365}


@router.get("/api/social/analytics/impressions")
async def social_total_impressions(
    request: Request,
    period: Optional[str] = None,     # last_day | last_week | last_month | last_3months | last_year
    start_date: Optional[str] = None,  # YYYY-MM-DD
    end_date: Optional[str] = None,
    platform: Optional[str] = None,
    breakdown: Optional[bool] = None,
    user: Optional[str] = None,
):
    """Views of the posts published through SilentShorts in a window.

    Computed by aggregating the profile-scoped post cache instead of proxying
    Upload-Post's /total-impressions: that endpoint echoes the requested
    profile but returns account-wide numbers (observed 2026-08-21 — a profile
    with zero posts got 85K Instagram impressions), which for managed users
    would leak other tenants' aggregates. The cache endpoint IS scoped by
    ?user=, but its ``since`` is the snapshot date and it carries the creator's
    native posts too: social_metrics.summarise keeps only our posts published
    in the window, latest snapshot each.
    """
    from silentshorts.integrations import social_metrics

    days = _PERIOD_DAYS.get(period or "", 30)
    window_start = (datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc)
                    if start_date else datetime.now(timezone.utc) - timedelta(days=days))

    try:
        api_key, profile = await _social_analytics_auth(request, user)
    except HTTPException as exc:
        # Cloud user who never connected a social account: the profile is
        # only created on "connect socials", so there is nothing published
        # to measure. Answer the empty card instead of a 409.
        if exc.status_code != 409:
            raise
        return {"profile_username": None, **social_metrics.summarise([], window_start),
                "refreshing": False}
    # A post published in the window can only have been captured after it.
    params = {"user": profile, "since": window_start.strftime("%Y-%m-%d"), "limit": 200}
    if end_date:
        params["until"] = end_date
    if platform:
        params["platform"] = platform

    rows = []
    for _page in range(5):  # 1000 rows is far beyond any real profile window
        data = await _upload_post_get(
            api_key,
            "https://api.upload-post.com/api/uploadposts/post-analytics/cached",
            params,
        )
        rows.extend(data.get("posts") or data.get("data") or data.get("items") or [])
        cursor = data.get("next_cursor")
        if not cursor or not data.get("has_more"):
            break
        params["cursor"] = cursor

    summary = social_metrics.summarise(rows, window_start)
    refreshing = False
    if core.BILLING_ENABLED and social_metrics.refresh_due(summary["updated_at"]):
        refreshing = _start_post_metrics_refresh(api_key, profile, window_start)
    return {"profile_username": profile, **summary, "refreshing": refreshing}


# Live re-reads of a profile's recent posts, so the snapshot cache the card sums
# moves forward (social_metrics.REFRESH_AFTER explains why it otherwise froze).
# One refresh at a time across the process: every live read spends the managed
# account's shared rate budget. Per profile, at most one attempt per window.
_metrics_refresh_lock = asyncio.Lock()
_metrics_refresh_tried: dict = {}
_METRICS_REFRESH_RETRY_SECONDS = 6 * 3600


def _start_post_metrics_refresh(api_key, profile, since) -> bool:
    now = time.monotonic()
    last = _metrics_refresh_tried.get(profile)
    if last is not None and now - last < _METRICS_REFRESH_RETRY_SECONDS:
        return False
    _metrics_refresh_tried[profile] = now
    asyncio.create_task(_refresh_post_metrics(api_key, profile, since))
    return True


async def _refresh_post_metrics(api_key, profile, since):
    from silentshorts.integrations import social_metrics
    from silentshorts.cloud.social_profiles import profile_token
    async with _metrics_refresh_lock:
        try:
            token = await profile_token(profile)
            if not token:
                return
            history = []
            async with httpx.AsyncClient(timeout=60.0) as client:
                for page in range(1, 6):
                    resp = await client.get(
                        "https://api.upload-post.com/api/uploadposts/history",
                        headers={"Authorization": f"Bearer {token}"},
                        params={"page": page, "limit": 100})
                    if resp.status_code != 200:
                        break
                    rows = resp.json().get("history") or []
                    history.extend(rows)
                    oldest = rows[-1].get("upload_timestamp") if rows else None
                    if len(rows) < 100 or (oldest and str(oldest) < since.isoformat()):
                        break
                ids = social_metrics.request_ids_to_refresh(history, since)
                done = 0
                for rid in ids:
                    resp = await client.get(
                        f"https://api.upload-post.com/api/uploadposts/post-analytics/{rid}",
                        headers={"Authorization": f"Apikey {api_key}"}, timeout=90.0)
                    if resp.status_code == 429:
                        break  # shared budget spent: the next window carries on
                    done += 1
                    await asyncio.sleep(0.5)
            print(f"[social-metrics] {profile}: refreshed {done}/{len(ids)} post(s)")
        except Exception as e:
            print(f"[social-metrics] {profile}: refresh failed ({e})")


async def _scheduled_posts_for(api_key: str, profile: str) -> list:
    """The caller's pending scheduled posts.

    Upload-Post's GET /uploadposts/schedule takes no profile filter and returns
    everything the *account* has pending — with the managed key that is every
    SilentShorts user's queue, so the filter below is what keeps one tenant from
    seeing (or cancelling) another's. Same class of bug as the impressions
    endpoint; do not "simplify" it away.
    """
    data = await _upload_post_get(
        api_key, "https://api.upload-post.com/api/uploadposts/schedule", {})
    rows = data.get("scheduled_posts") or data.get("data") or []
    return [r for r in rows
            if isinstance(r, dict) and r.get("profile_username") == profile]


@router.get("/api/social/scheduled")
async def social_scheduled(request: Request, user: Optional[str] = None):
    """Pending scheduled posts for the caller's profile, soonest first."""
    api_key, profile = await _social_analytics_auth(request, user)
    rows = await _scheduled_posts_for(api_key, profile)
    rows.sort(key=lambda r: r.get("scheduled_date") or "")
    return {"profile_username": profile, "scheduled_posts": rows}


@router.delete("/api/social/scheduled/{job_id}")
async def social_cancel_scheduled(job_id: str, request: Request, user: Optional[str] = None):
    """Cancel one pending scheduled post, if it belongs to the caller."""
    api_key, profile = await _social_analytics_auth(request, user)
    rows = await _scheduled_posts_for(api_key, profile)
    if not any(r.get("job_id") == job_id for r in rows):
        # 404 rather than 403: never confirm that someone else's job exists.
        raise HTTPException(status_code=404, detail="Scheduled post not found")
    headers = {"Authorization": f"Apikey {api_key}"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.delete(
            f"https://api.upload-post.com/api/uploadposts/schedule/{job_id}",
            headers=headers)
    if resp.status_code not in (200, 202, 204):
        raise HTTPException(status_code=resp.status_code,
                            detail=f"Vendor API Error: {resp.text}")
    return {"success": True, "job_id": job_id}
