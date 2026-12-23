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


@router.get("/api/config")
async def get_config():
    return {
        "youtubeUrlEnabled": not core.DISABLE_YOUTUBE_URL,
        "jobRetentionSeconds": core.JOB_RETENTION_SECONDS,
        # Tells the dashboard the Gemini key is optional
        # because the moment picker runs on an OpenAI-compatible server.
        "localLlm": core.llm_backend.describe(),
    }
