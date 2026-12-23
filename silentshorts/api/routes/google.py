"""Google accounts routes: what Settings needs to connect YouTube channels and Drive.

The app has no login, so these routes only answer pages of the app itself: a request
must be addressed to this computer (or to PUBLIC_API_URL) and, when a browser names
the page it comes from, that page must be there too.
"""
import html
import os
from typing import Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from silentshorts.api import app as core
from silentshorts.integrations import google_accounts as ga

LOCAL = ("localhost", "127.0.0.1", "::1")
SETTINGS = "/#app?tab=settings"


def client_factory():
    return httpx.AsyncClient(timeout=30)


def _own_page(request: Request) -> None:
    ours = {*LOCAL, urlsplit(os.environ.get("PUBLIC_API_URL", "")).hostname}
    origin = request.headers.get("origin")
    if request.url.hostname not in ours or (origin and urlsplit(origin).hostname not in ours):
        raise HTTPException(status_code=403,
                            detail="Open SilentShorts at http://localhost to change accounts and sign-ins.")


router = APIRouter(dependencies=[Depends(_own_page)])


def _refuse(e: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e)[:1].upper() + str(e)[1:])


def _view() -> dict:
    return {"channels": ga.channels(), "default_channel": ga.default_channel(), "drive": ga.drive(),
            "clients": ga.saved_clients(), "callback": ga.CALLBACK,
            "n8n_uploads": bool(os.environ.get("N8N_UPLOAD_WEBHOOK_URL"))}


@router.get("/api/google")
async def google_accounts():
    return _view()


class ConnectRequest(BaseModel):
    kind: str
    origin: str                 # the address of the page, where Google sends the browser back
    client_id: str = ""
    client_secret: str = ""
    reuse: str = ""             # a "ref" of ``clients``: the same Google app again


@router.post("/api/google/connect")
async def google_connect(req: ConnectRequest):
    page = urlsplit(req.origin)
    if page.scheme != "https" and not (page.scheme == "http" and page.hostname in LOCAL):
        raise HTTPException(status_code=400, detail="Google only allows http for localhost: open "
                                                    "SilentShorts at http://localhost:<port>.")
    try:
        return {"url": ga.begin(req.kind, f"{page.scheme}://{page.netloc}{ga.CALLBACK}",
                                req.client_id, req.client_secret, req.reuse)}
    except ga.GoogleError as e:
        raise _refuse(e) from None


@router.get("/api/google/callback")
async def google_callback(state: str = "", code: str = "", error: str = ""):
    """Where Google sends the browser after the sign-in: on to Settings, or why not."""
    if error or not code:
        return _problem("Access was not allowed." if error == "access_denied" else
                        f"Google answered: {error[:60] or 'nothing'}.")
    try:
        async with client_factory() as client:
            await ga.finish(client, state, code)
    except ga.GoogleError as e:
        return _problem(str(e)[:1].upper() + str(e)[1:] + ".")
    core.start_queue()   # the publish queue may have been waiting for a first channel
    return RedirectResponse(SETTINGS, status_code=303)


def _problem(text: str) -> HTMLResponse:
    return HTMLResponse(status_code=400, content=(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>Not connected</title><body style='font:16px system-ui;max-width:34rem;margin:15vh auto;padding:0 1rem'>"
        f"<h1 style='font-size:1.4rem'>Not connected</h1><p>{html.escape(text)}</p>"
        f"<p><a href='{SETTINGS}'>Back to Settings</a></p></body>"),
        headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


class ChannelRequest(BaseModel):
    channel: str


@router.put("/api/google/default-channel")
async def google_default_channel(req: ChannelRequest):
    try:
        ga.set_default_channel(req.channel)
    except ga.GoogleError as e:
        raise _refuse(e) from None
    return _view()


@router.delete("/api/google/{kind}/{ident}")
async def google_remove(kind: str, ident: str):
    if kind not in ga.SCOPES:
        raise HTTPException(status_code=404)
    try:
        ga.remove(kind, ident)
    except ga.GoogleError as e:
        raise _refuse(e) from None
    return _view()


class DriveRequest(BaseModel):
    folders: Optional[dict] = None   # {input, processing, done, failed}: links or ids
    enabled: Optional[bool] = None


@router.put("/api/google/drive")
async def google_drive(req: DriveRequest):
    """Save the folders (each is opened first) and turn the watcher on or off."""
    account = ga.drive()
    try:
        if account and req.folders is not None:
            async with client_factory() as client:
                drive = ga.Drive(client, account["id"])
                for name in ga.FOLDERS:
                    ident = ga.folder_id(req.folders.get(name))
                    if ident:
                        try:
                            await drive.check_folder(ident)
                        except ga.GoogleError as e:
                            raise ga.GoogleError(f"{name} folder: {e}") from None
        ga.set_drive(req.folders, req.enabled)
    except ga.GoogleError as e:
        raise _refuse(e) from None
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Google Drive did not answer. Try again.") from None
    core.start_queue()
    return _view()


@router.post("/api/google/drive/folders")
async def google_drive_folders():
    """Make a SilentShorts folder with the four folders in it."""
    account = ga.drive()
    if not account:
        raise HTTPException(status_code=400, detail="Connect Google Drive first.")
    try:
        async with client_factory() as client:
            drive = ga.Drive(client, account["id"])
            root = await drive.create_folder("SilentShorts")
            ga.set_drive({name: await drive.create_folder(name, root) for name in ga.FOLDERS})
    except ga.GoogleError as e:
        raise _refuse(e) from None
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Google Drive did not answer. Try again.") from None
    return _view()
