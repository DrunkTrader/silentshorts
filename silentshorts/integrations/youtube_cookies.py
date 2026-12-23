"""The YouTube cookies added in the web app's Settings.

One owner-only file, ``youtube_cookies.txt``, in the state folder next to the Google
sign-ins. While it exists it wins over ``YOUTUBE_COOKIES`` from ``.env``: the app puts
its content in that variable, which is where the pipeline reads it. Nothing here
returns or logs a cookie name, value or pasted text.
"""
from __future__ import annotations

import contextlib
import logging
import os
from typing import Optional

from silentshorts.integrations import google_accounts as ga
from silentshorts.integrations import youtube_upload as yt

log = logging.getLogger(__name__)

VAR = "YOUTUBE_COOKIES"
HEADER = "# Netscape HTTP Cookie File\n"
HTTP_ONLY = "#HttpOnly_"
SITES = ("youtube.com", "google.com")
SIGN_IN = frozenset({"SID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"})
# The cookies travel to jobs in one environment variable, which the system limits:
# 128 KB on Linux, 32767 characters on Windows.
MAX_BYTES = 30_000 if os.name == "nt" else 120_000

_UNSET = object()
_from_dotenv = _UNSET    # what VAR held before this module first touched it


def path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(ga.folder())), "youtube_cookies.txt")


def _on(domain: str, site: str) -> bool:
    host = domain.lower().lstrip(".")
    return host == site or host.endswith("." + site)


def _rows(text: str) -> list:
    """The well-formed cookie rows: ``(http_only, [the 7 fields])``."""
    rows = []
    for line in text.lstrip("\ufeff").split("\n"):
        line = line.rstrip("\r")        # not strip(): an empty value ends in a tab
        http_only = line.startswith(HTTP_ONLY)
        if http_only:
            line = line[len(HTTP_ONLY):]
        elif line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7 or not all(f.isprintable() for f in fields):
            continue
        domain, _, cookie_path, secure, expiry, name, value = fields
        if not domain.strip(".") or not cookie_path.startswith("/"):
            continue
        try:
            expires = max(0, int(float(expiry or 0)))
        except (ValueError, OverflowError):
            continue
        rows.append((http_only, [
            domain, "TRUE" if domain.startswith(".") else "FALSE", cookie_path,
            "TRUE" if secure.upper() == "TRUE" else "FALSE", str(expires), name, value]))
    return rows


def _ours(rows: list) -> list:
    return [r for r in rows if any(_on(r[1][0], site) for site in SITES)]


def _sign_ins(rows: list) -> list:
    return [f for _, f in rows if f[5] in SIGN_IN and _on(f[0], "youtube.com")]


def clean(text: str) -> str:
    """A cookies.txt export reduced to YouTube's and Google's cookies.

    Raises ValueError with a sentence to show; it never quotes the input."""
    rows = _rows(text)
    if not rows:
        raise ValueError("This is not a cookies.txt file. Export the cookies in Netscape format "
                         "(not JSON) and choose that file.")
    rows = _ours(rows)
    if not any(_on(f[0], "youtube.com") for _, f in rows):
        raise ValueError("There are no YouTube cookies in this file. Open youtube.com and export "
                         "the cookies from that tab.")
    if not _sign_ins(rows):
        raise ValueError("These cookies are not signed in. Sign in to YouTube first, then export "
                         "the cookies again.")
    cleaned = HEADER + "".join((HTTP_ONLY if http_only else "") + "\t".join(f) + "\n"
                               for http_only, f in rows)
    if len(cleaned.encode("utf-8")) > MAX_BYTES:
        raise ValueError("There are too many cookies to use. Export only the youtube.com cookies "
                         "from a private window.")
    return cleaned


def _remember() -> None:
    global _from_dotenv
    if _from_dotenv is _UNSET:
        _from_dotenv = os.environ.get(VAR)


def _saved() -> Optional[str]:
    try:
        with open(path(), encoding="utf-8") as f:
            return f.read()
    except (OSError, ValueError):
        return None


def load() -> None:
    """At startup, after .env is loaded: the saved file, if any, wins."""
    _remember()
    if not os.path.exists(path()):
        return
    try:
        os.environ[VAR] = clean(_saved() or "")
    except ValueError:
        log.warning("the saved YouTube cookies are unreadable: add them again in Settings")


def save(text: str) -> None:
    cleaned = clean(text)
    _remember()
    yt.write_private(cleaned, path())
    os.environ[VAR] = cleaned


def forget() -> None:
    """Delete the saved file and go back to the value from .env, or none."""
    _remember()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path())
    if _from_dotenv is None:
        os.environ.pop(VAR, None)
    else:
        os.environ[VAR] = _from_dotenv


def refresh(env: dict) -> None:
    """Give a job that is about to start the cookies of now, not of when it was queued."""
    if VAR in os.environ:
        env[VAR] = os.environ[VAR]
    else:
        env.pop(VAR, None)


def status() -> dict:
    """What is in use, without any cookie name or value."""
    current = os.environ.get(VAR)
    from_app = bool(current) and _saved() == current
    rows = _ours(_rows(current or ""))
    sign_ins = _sign_ins(rows)
    saved_at = None
    if from_app:
        with contextlib.suppress(OSError):
            saved_at = int(os.path.getmtime(path()))
    return {"source": "app" if from_app else "env" if current else None,
            "count": len(rows),
            "signed_in": bool(sign_ins),
            "expires_at": min((int(f[4]) for f in sign_ins if int(f[4])), default=None),
            "saved_at": saved_at}
