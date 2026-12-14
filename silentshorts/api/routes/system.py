"""Health and config routes, split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from silentshorts.api import app as core

router = APIRouter()


@router.get("/health")
async def health():
    """Lightweight liveness probe for uptime monitoring."""
    return {"status": "ok"}


@router.get("/health/ready")
async def health_ready():
    """Readiness probe for the Docker HEALTHCHECK (Dockerfile). Traefik's docker
    provider drops a container from the load balancer as soon as it turns
    unhealthy, so answering 503 from the moment SIGTERM arrives pulls this
    instance out of rotation while it can still serve, instead of after its
    socket is gone. Only SIGTERM flips it: a drain triggered by the instance
    marker starts while the new container is still booting, and going
    unready then would leave nobody routable."""
    if core._stopping:
        return JSONResponse({"status": "stopping"}, status_code=503)
    return {"status": "ready"}

@router.get("/api/config")
async def get_config():
    return {
        "youtubeUrlEnabled": not core.DISABLE_YOUTUBE_URL,
        "billingEnabled": core.BILLING_ENABLED,
        "googleAuthEnabled": bool(core.BILLING_ENABLED and core.cloud.settings.google_auth_enabled),
        "jobRetentionSeconds": core.JOB_RETENTION_SECONDS,
        # Self-host only: tells the dashboard the Gemini key is optional
        # because the moment picker runs on an OpenAI-compatible server.
        "localLlm": None if core.BILLING_ENABLED else core.llm_backend.describe(),
        # Cloud: an entitled user may run jobs on their own Gemini key and
        # Twitch app (minutes are still counted).
        "byokWeb": bool(core.BILLING_ENABLED and core.features.enabled("byok_web")),
    }
