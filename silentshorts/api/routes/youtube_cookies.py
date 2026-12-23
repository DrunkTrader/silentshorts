"""YouTube cookies routes: what Settings needs to add, replace and remove them.
Only pages of the app itself are answered (see ``google._own_page``), and no answer
carries a cookie."""
import json

from fastapi import APIRouter, Depends, HTTPException, Request

from silentshorts.api.routes.google import _own_page
from silentshorts.integrations import youtube_cookies as cookies

MAX_TEXT_BYTES = 1_000_000
# JSON escapes tabs and newlines, so the body is somewhat larger than its text.
MAX_BODY_BYTES = 2 * MAX_TEXT_BYTES

router = APIRouter(dependencies=[Depends(_own_page)])


def _too_large() -> HTTPException:
    return HTTPException(status_code=413, detail="That file is larger than 1 MB. Export only the "
                                                 "youtube.com cookies.")


async def _text(request: Request) -> str:
    """The ``text`` of the body, read by hand: FastAPI's validation errors repeat
    what was sent, which here is the cookies."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise _too_large()
    try:
        text = json.loads(bytes(body))["text"]
    except (ValueError, TypeError, KeyError, RecursionError):
        text = None
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="Send the cookies.txt content as text.")
    if len(text.encode("utf-8", "replace")) > MAX_TEXT_BYTES:
        raise _too_large()
    return text


@router.get("/api/youtube-cookies")
async def youtube_cookies():
    return cookies.status()


@router.put("/api/youtube-cookies")
async def youtube_cookies_save(request: Request):
    text = await _text(request)
    try:
        cookies.save(text)
    except UnicodeError:
        raise HTTPException(status_code=400, detail="This file is not plain text.") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    except OSError:
        raise HTTPException(status_code=500, detail="The server could not write the file.") from None
    return cookies.status()


@router.delete("/api/youtube-cookies")
async def youtube_cookies_remove():
    try:
        cookies.forget()
    except OSError:
        raise HTTPException(status_code=500, detail="The server could not delete the file.") from None
    return cookies.status()
