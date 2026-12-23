"""The Google accounts the app itself is signed in to: YouTube channels and Drive.

Each connection is one owner-only token file (``youtube_<channel>.json`` or
``drive_<account>.json``) in ``folder()``, outside the repository, in the format
``youtube_upload`` already reads and rotates. ``accounts.json`` next to them holds
what is not secret: the default channel, the active Drive account and its folders.
Sign-in is the OAuth web flow with PKCE: the dashboard's Settings page starts it and
Google sends the browser back to ``/api/google/callback``. Setup: docs/google.md.

Nothing here is ever returned to the browser except names, ids and folder ids.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from typing import Optional
from urllib.parse import urlencode

import httpx

from silentshorts.integrations import youtube_upload as yt

log = logging.getLogger(__name__)

CALLBACK = "/api/google/callback"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
DRIVE_API = "https://www.googleapis.com/drive/v3"
SCOPES = {
    # readonly: to know which channel was connected.
    "youtube": "https://www.googleapis.com/auth/youtube.upload "
               "https://www.googleapis.com/auth/youtube.readonly",
    # The full scope: drive.file does not see the files a person drops in a folder.
    "drive": "https://www.googleapis.com/auth/drive",
}
FOLDERS = ("input", "processing", "done", "failed")
SIGN_IN_SECONDS = 900
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_LINK_RE = re.compile(r"(?:/folders/|[?&]id=)([A-Za-z0-9_-]{10,80})")

_pending: dict = {}      # state -> the sign-in it belongs to
_bearers: dict = {}      # token file -> (access token, when it expires)


class GoogleError(Exception):
    """A reason that is safe and useful to show."""


class Gone(GoogleError):
    """The file or folder is not there any more."""


class SignInLost(GoogleError):
    """The account must be connected again; retrying does not help."""


# --- files ------------------------------------------------------------------------
def folder() -> str:
    return os.environ.get("GOOGLE_ACCOUNTS_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(yt.token_path())), "google")


def _path(kind: str, ident: str) -> str:
    if not _ID_RE.match(ident or ""):
        raise GoogleError("unknown account")
    return os.path.join(folder(), f"{kind}_{ident}.json")


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _settings() -> dict:
    return _read(os.path.join(folder(), "accounts.json"))


def _save_settings(**changes) -> dict:
    data = {**_settings(), **changes}
    yt.save_token(data, os.path.join(folder(), "accounts.json"))
    return data


def _connections(kind: str) -> list:
    try:
        names = sorted(os.listdir(folder()))
    except OSError:
        return []
    found = [_read(os.path.join(folder(), n)) for n in names
             if n.startswith(kind + "_") and n.endswith(".json")]
    return [c for c in found if c.get("refresh_token") and c.get("id")]


# --- YouTube channels -------------------------------------------------------------
def channels() -> list:
    """``[{"id", "title"}]`` of the connected channels, by name."""
    return sorted(({"id": c["id"], "title": c.get("title") or c["id"]} for c in _connections("youtube")),
                  key=lambda c: c["title"].lower())


def default_channel() -> Optional[str]:
    ids = [c["id"] for c in channels()]
    saved = _settings().get("default_channel")
    return saved if saved in ids else (ids[0] if ids else None)


def channel_title(ident: Optional[str]) -> Optional[str]:
    return next((c["title"] for c in channels() if c["id"] == ident), None)


def connected() -> bool:
    return bool(channels() or drive())


def set_default_channel(ident: str) -> None:
    if channel_title(ident) is None:
        raise GoogleError("that channel is not connected")
    _save_settings(default_channel=ident)


def channel_token(ident: Optional[str]) -> str:
    """The token file of a connected channel. Never another channel's."""
    if not ident or channel_title(ident) is None:
        raise GoogleError("the YouTube channel of this clip is not connected any more: pick another "
                          "channel for it, or connect it again in Settings")
    return _path("youtube", ident)


def remove(kind: str, ident: str) -> None:
    """Forget a connection here. Not revoked at Google: that would also end the
    other sign-ins made with the same client and account."""
    path = _path(kind, ident)
    if not os.path.exists(path):
        raise GoogleError("that account is not connected")
    os.unlink(path)
    _bearers.pop(path, None)
    if kind == "drive" and _settings().get("drive", {}).get("id") == ident:
        _save_settings(drive={})


# --- Google Drive -----------------------------------------------------------------
def drive() -> Optional[dict]:
    """``{"id", "title", "folders", "enabled"}`` of the active Drive account, or None."""
    active = _settings().get("drive") or {}
    token = _read(_path("drive", active["id"])) if active.get("id") else {}
    if not token.get("refresh_token"):
        return None
    return {"id": active["id"], "title": token.get("title") or active["id"],
            "folders": {k: (active.get("folders") or {}).get(k) for k in FOLDERS},
            "enabled": bool(active.get("enabled"))}


def set_drive(folders: Optional[dict] = None, enabled: Optional[bool] = None) -> dict:
    now = drive()
    if now is None:
        raise GoogleError("connect Google Drive first")
    folders = now["folders"] if folders is None else {k: folder_id(folders.get(k)) for k in FOLDERS}
    filled = [f for f in folders.values() if f]
    if len(set(filled)) != len(filled):
        raise GoogleError("the four folders must be different")
    enabled = now["enabled"] if enabled is None else bool(enabled)
    if enabled and len(filled) < len(FOLDERS):
        raise GoogleError("set all four folders first")
    _save_settings(drive={"id": now["id"], "folders": folders, "enabled": enabled})
    return drive()


def folder_id(raw) -> Optional[str]:
    """The id in a Drive folder link (or a bare id)."""
    text = str(raw or "").strip()
    if not text:
        return None
    found = _LINK_RE.search(text)
    ident = found.group(1) if found else text
    if not _ID_RE.match(ident) or len(ident) < 10:
        raise GoogleError(f"{text[:60]} is not a Google Drive folder link")
    return ident


def forget_unused_drives(in_use) -> None:
    """Drop the tokens of earlier Drive accounts once no waiting video needs them."""
    active = (_settings().get("drive") or {}).get("id")
    for c in _connections("drive"):
        if c["id"] != active and c["id"] not in in_use:
            remove("drive", c["id"])


# --- sign-in ----------------------------------------------------------------------
def saved_clients() -> list:
    """The Google apps already used, to connect another channel without typing the
    secret again: ``[{"ref", "label"}]``."""
    seen: dict = {}
    for kind in ("youtube", "drive"):
        for c in _connections(kind):
            seen.setdefault(c["client_id"], {"ref": f"{kind}:{c['id']}",
                                             "label": f"the Google app of {c.get('title') or c['id']}"})
    return list(seen.values())


def begin(kind: str, redirect_uri: str, client_id: str = "", client_secret: str = "", reuse: str = "") -> str:
    """The Google address to send the browser to."""
    if kind not in SCOPES:
        raise GoogleError("kind must be youtube or drive")
    if reuse:
        k, _, ident = reuse.partition(":")
        saved = _read(_path(k, ident)) if k in SCOPES else {}
        client_id, client_secret = saved.get("client_id", ""), saved.get("client_secret", "")
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not re.fullmatch(r"[A-Za-z0-9-]+\.apps\.googleusercontent\.com", client_id):
        raise GoogleError("the client ID must end in .apps.googleusercontent.com")
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", client_secret):
        raise GoogleError("the client secret is missing or not valid")
    now = time.monotonic()
    for old in [s for s, p in _pending.items() if p["until"] < now]:
        del _pending[old]
    verifier, challenge = yt.pkce_pair()
    state = secrets.token_urlsafe(24)
    _pending[state] = {"kind": kind, "client_id": client_id, "client_secret": client_secret,
                       "verifier": verifier, "redirect_uri": redirect_uri, "until": now + SIGN_IN_SECONDS}
    return yt.AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": SCOPES[kind], "access_type": "offline", "prompt": "consent select_account",
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state})


async def finish(client: httpx.AsyncClient, state: str, code: str) -> dict:
    """Exchange the code Google sent back and save the connection: {"kind", "title"}."""
    p = _pending.pop(state, None)   # one use
    if p is None or p["until"] < time.monotonic():
        raise GoogleError("this sign-in has expired: start it again from Settings")
    try:
        r = await client.post(yt.TOKEN_URL, data={
            "grant_type": "authorization_code", "code": code, "client_id": p["client_id"],
            "client_secret": p["client_secret"], "code_verifier": p["verifier"],
            "redirect_uri": p["redirect_uri"]})
    except httpx.HTTPError:
        raise GoogleError("Google did not answer: try again") from None
    if r.status_code != 200:
        why = yt._reason(r)
        raise GoogleError("Google does not accept the client secret" if why == "invalid_client"
                          else f"Google refused the sign-in ({why or r.status_code})")
    body = r.json()
    granted = set(str(body.get("scope") or SCOPES[p["kind"]]).split())
    if not set(SCOPES[p["kind"]].split()) <= granted:
        raise GoogleError("some access was not allowed: sign in again and tick every box Google shows")
    if not body.get("refresh_token"):
        raise GoogleError("Google sent no lasting sign-in: try again")
    who = await _identity(client, p["kind"], body["access_token"])
    path = _path(p["kind"], who["id"])
    yt.save_token({"client_id": p["client_id"], "client_secret": p["client_secret"],
                   "refresh_token": body["refresh_token"], "kind": p["kind"], **who}, path)
    _bearers.pop(path, None)
    if p["kind"] == "youtube":
        if _settings().get("default_channel") not in [c["id"] for c in channels()]:
            _save_settings(default_channel=who["id"])
    elif (_settings().get("drive") or {}).get("id") != who["id"]:   # another account has other folders
        _save_settings(drive={"id": who["id"], "folders": {}, "enabled": False})
    return {"kind": p["kind"], "title": who["title"]}


async def _identity(client, kind: str, token: str) -> dict:
    auth = {"Authorization": f"Bearer {token}"}
    if kind == "youtube":
        r = await client.get(CHANNELS_URL, params={"part": "snippet", "mine": "true"}, headers=auth)
        items = (r.json().get("items") or []) if r.status_code == 200 else None
        if items is None:
            raise GoogleError(_api_off(r, "YouTube Data API v3"))
        if not items:
            raise GoogleError("this Google account has no YouTube channel")
        return {"id": items[0]["id"], "title": str((items[0].get("snippet") or {}).get("title") or "")[:100]
                or items[0]["id"]}
    r = await client.get(f"{DRIVE_API}/about", params={"fields": "user(permissionId,emailAddress)"}, headers=auth)
    user = (r.json().get("user") or {}) if r.status_code == 200 else {}
    if not user.get("permissionId"):
        raise GoogleError(_api_off(r, "Google Drive API"))
    return {"id": user["permissionId"], "title": user.get("emailAddress") or user["permissionId"]}


def _api_off(r, name: str) -> str:
    return (f"{name} is not enabled in your Google project: enable it and sign in again"
            if r.status_code == 403 else f"Google answered HTTP {r.status_code}: try again")


# --- calls ------------------------------------------------------------------------
async def bearer(client: httpx.AsyncClient, path: str) -> str:
    """A valid access token for a connection."""
    token, until = _bearers.get(path, ("", 0))
    if until > time.monotonic():
        return token
    saved = _read(path)
    if not saved.get("refresh_token"):
        raise SignInLost("the Google account is not connected any more: connect it again in Settings")
    try:
        token = await yt.access_token(client, saved, path)
    except yt.UploadError as e:
        if str(e) == yt.REAUTH:
            raise SignInLost(f"Google ended the sign-in of {saved.get('title')}: connect it again in "
                             "Settings") from None
        raise GoogleError(str(e)) from None
    _bearers[path] = (token, time.monotonic() + 3000)   # Google gives them an hour
    return token


class Drive:
    """The few Drive calls the watcher needs, for one connected account."""

    def __init__(self, client: httpx.AsyncClient, account: str):
        self.client, self.path = client, _path("drive", account)

    async def _call(self, method: str, url: str, ok=(200,), **kw) -> httpx.Response:
        extra = kw.pop("headers", {})
        for attempt in (0, 1):
            headers = {**extra, "Authorization": f"Bearer {await bearer(self.client, self.path)}"}
            r = await self.client.request(method, url, headers=headers, **kw)
            if r.status_code != 401 or attempt:
                break
            _bearers.pop(self.path, None)   # revoked early: ask for a new one once
        if r.status_code == 404 and 404 not in ok:
            raise Gone("the file or its folder is gone from Google Drive")
        if r.status_code not in ok:
            raise GoogleError(f"Google Drive answered HTTP {r.status_code}"
                              + (f" ({yt._reason(r)})" if yt._reason(r) else ""))
        return r

    async def files(self, parent: str, videos: bool = False) -> list:
        """The files directly in a folder, oldest first."""
        q = f"'{parent}' in parents and trashed = false" + (" and mimeType contains 'video/'" if videos else "")
        r = await self._call("GET", f"{DRIVE_API}/files", params={
            "q": q, "orderBy": "createdTime", "pageSize": 100, "fields": "files(id,name,size)",
            "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})
        return r.json().get("files") or []

    async def check_folder(self, ident: str) -> str:
        """The folder's name, or GoogleError when it cannot be used."""
        r = await self._call("GET", f"{DRIVE_API}/files/{ident}", ok=(200, 404), params={
            "fields": "name,mimeType,trashed,capabilities(canAddChildren)", "supportsAllDrives": "true"})
        f = r.json() if r.status_code == 200 else {}
        if not f or f.get("trashed"):
            raise GoogleError("this Google account cannot open that folder")
        if f.get("mimeType") != "application/vnd.google-apps.folder":
            raise GoogleError(f"{f.get('name')} is not a folder")
        if not (f.get("capabilities") or {}).get("canAddChildren"):
            raise GoogleError(f"this account cannot add files to {f.get('name')}")
        return f["name"]

    async def create_folder(self, name: str, parent: Optional[str] = None) -> str:
        r = await self._call("POST", f"{DRIVE_API}/files", params={"fields": "id", "supportsAllDrives": "true"},
                             json={"name": name, "mimeType": "application/vnd.google-apps.folder",
                                   **({"parents": [parent]} if parent else {})})
        return r.json()["id"]

    async def move(self, ident: str, to: str) -> None:
        r = await self._call("GET", f"{DRIVE_API}/files/{ident}",
                             params={"fields": "parents", "supportsAllDrives": "true"})
        old = [p for p in r.json().get("parents") or [] if p != to]
        await self._call("PATCH", f"{DRIVE_API}/files/{ident}", json={}, params={
            "addParents": to, "supportsAllDrives": "true", **({"removeParents": ",".join(old)} if old else {})})

    async def trash(self, ident: str) -> None:
        """Move to the trash (not delete). A folder that is gone already is fine."""
        await self._call("PATCH", f"{DRIVE_API}/files/{ident}", ok=(200, 404), json={"trashed": True},
                         params={"supportsAllDrives": "true"})

    async def download(self, ident: str):
        """Yields the file's bytes; never holds more than a chunk."""
        headers = {"Authorization": f"Bearer {await bearer(self.client, self.path)}"}
        async with self.client.stream("GET", f"{DRIVE_API}/files/{ident}", headers=headers,
                                      params={"alt": "media", "supportsAllDrives": "true"}) as r:
            if r.status_code == 404:
                raise Gone("the file is gone from Google Drive")
            if r.status_code != 200:
                raise GoogleError(f"Google Drive answered HTTP {r.status_code} for the download")
            async for chunk in r.aiter_bytes(1024 * 1024):
                yield chunk

    async def upload(self, data: bytes, name: str, parent: str) -> str:
        r = await self._call("POST", DRIVE_API.replace("/drive/v3", "/upload/drive/v3") + "/files",
                             params={"uploadType": "resumable", "fields": "id", "supportsAllDrives": "true"},
                             json={"name": name, "parents": [parent]},
                             headers={"X-Upload-Content-Type": "video/mp4",
                                      "X-Upload-Content-Length": str(len(data))})
        r = await self._call("PUT", r.headers["location"], ok=(200, 201), content=data,
                             timeout=httpx.Timeout(60.0, write=600.0))
        return r.json()["id"]
