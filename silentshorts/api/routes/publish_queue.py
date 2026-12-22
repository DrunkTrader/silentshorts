"""Publish queue routes (the dashboard's view of the bot's clip queue), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import contextlib
import os

from fastapi import APIRouter, HTTPException, Request

from silentshorts.api import app as core
from silentshorts.integrations import publish_queue as _pq


@contextlib.asynccontextmanager
async def _queue_without_telegram(_app):
    """The Telegram bot owns the queue (app.lifespan starts it). With no bot but
    an upload webhook, run the queue alone for as long as the API runs."""
    task = None
    if os.environ.get("N8N_UPLOAD_WEBHOOK_URL") and not core.BILLING_ENABLED:
        from silentshorts.integrations import telegram_bot
        if telegram_bot.queue_only(os.environ, core.BILLING_ENABLED):
            task = asyncio.create_task(telegram_bot.run_queue_only(lambda: not core._draining))
    yield
    if task:
        task.cancel()


router = APIRouter(lifespan=_queue_without_telegram)


# --- publish queue (self-host): the dashboard's view of the bot's clip queue ---


def _queue_guard() -> None:
    if core.BILLING_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")
    if not _pq.running():
        raise HTTPException(status_code=503, detail="bot not running")


async def _queue_body(request: Request):
    try:
        return await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON") from None


def _queue_error(e: "_pq.QueueError") -> HTTPException:
    return HTTPException(status_code=e.status, detail=str(e))


@router.get("/api/publish-queue")
async def publish_queue_list():
    _queue_guard()
    return _pq.view()


@router.put("/api/publish-queue/settings")
async def publish_queue_settings(request: Request):
    _queue_guard()
    body = await _queue_body(request)
    try:
        return _pq.set_settings(body)
    except _pq.QueueError as e:
        raise _queue_error(e) from None


@router.post("/api/publish-queue/enqueue")
async def publish_queue_enqueue(request: Request):
    _queue_guard()
    body = await _queue_body(request)
    job_id = body.get("job_id") if isinstance(body, dict) else None
    if not isinstance(job_id, str) or not core._is_uuid_id(job_id):
        raise HTTPException(status_code=400, detail="job_id is not valid")
    status = await core.get_status(job_id, request)
    clips = ((status.get("result") or {}).get("clips")) or []
    try:
        return await _pq.enqueue(job_id, body.get("source"), clips,
                                 auto_schedule=body.get("auto_schedule") is True)
    except _pq.QueueError as e:
        raise _queue_error(e) from None


@router.post("/api/publish-queue/drive-status")
async def publish_queue_drive_status(request: Request):
    _queue_guard()
    body = await _queue_body(request)
    try:
        return _pq.drive_status(body)
    except _pq.QueueError as e:
        raise _queue_error(e) from None


@router.patch("/api/publish-queue/{item_id}")
async def publish_queue_patch(item_id: str, request: Request):
    _queue_guard()
    body = await _queue_body(request)
    try:
        return await _pq.patch(item_id, body)
    except _pq.QueueError as e:
        raise _queue_error(e) from None
