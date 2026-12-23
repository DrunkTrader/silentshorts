"""yt-dlp client selection for YouTube, shared by the download (``main.py``)
and the chat-replay fetch (``chat_signal.py``) so the two cannot drift.

Why the client list is explicit. With account cookies yt-dlp's defaults are
``tv_downgraded`` + ``web``, and for a share of videos both come back
UNPLAYABLE / SABR-only, which surfaces as "Video unavailable" with no
formats. That looked like an IP ban (it also happened on every static ISP IP)
and for a week sent ~26 downloads a week to the per-GB proxy, which then
downloaded 360p through the same dead client list. Measured on 6-sep-2026
inside the prod container, same static proxy, same video:

    cookies + default clients            -> Video unavailable
    cookies + mweb (+ PO token)          -> 1080p
    no cookies + default clients         -> 1080p
    cookies + default,mweb (+ PO token)  -> 1080p (also on a video that worked)

``mweb`` needs a GVS PO token for its https formats, which the bgutil
provider mints as long as the webpage is NOT skipped (``player_skip:
webpage`` drops the account's Data Sync ID and the token request fails).
The old fallback list (``tv_embed``, ``android``) is gone from yt-dlp: the
first is "unsupported", the second is skipped whenever cookies are present.
"""

import functools
import os
import subprocess
import tempfile

HD_CLIENTS = ["default", "mweb"]


@functools.lru_cache(maxsize=1)
def js_runtimes() -> dict:
    """The JavaScript runtime yt-dlp solves YouTube's n challenge with.

    The yt-dlp Python API enables only ``deno`` and ignores the user's
    ``--js-runtimes`` config (the CLI reads it, the API does not). A native
    install with node but no deno then fails with "n challenge solving failed /
    No video formats found": enable what is on PATH, deno first. The Docker
    image ships deno, so this changes nothing there."""
    import shutil
    for name in ("deno", "node", "bun"):
        path = shutil.which(name)
        if path and os.access(path, os.X_OK):
            try:
                subprocess.run([path, "--version"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5, check=True)
            except (OSError, subprocess.SubprocessError):
                continue  # broken/stub on PATH: never hand it to yt-dlp
            return {name: {}}
    return {}


def cookies_path() -> str:
    """Where YOUTUBE_COOKIES is written and read back: COOKIES_FILE, else the
    image's /app when writable, else the temp dir (native Linux non-root, Windows)."""
    explicit = os.environ.get("COOKIES_FILE")
    if explicit:
        return explicit
    if os.path.isdir("/app") and os.access("/app", os.W_OK):
        return "/app/cookies.txt"
    return os.path.join(tempfile.gettempdir(), "silentshorts_cookies.txt")


class NotASingleVideo(ValueError):
    """The URL is a YouTube page that is not one video (search, playlist,
    channel). Raised before yt-dlp ever sees it, by the probe and the
    download alike."""


# Paths that carry one video id. Anything on youtube.com that is not one of
# these is refused: the list of pages that fan out is open-ended (channels,
# hashtags, the legacy /<vanity> channel URL) and each one costs a paginated
# browse before it fails, while a single-video shape we forgot costs the user
# one clear error message.
_SINGLE_VIDEO_PREFIXES = ("shorts", "live", "embed", "v", "e", "clip")

_NOT_ONE_VIDEO = {
    "results": "a search results page, not a video",
    "playlist": "a playlist, not a video; open one video in it and paste that link",
    "hashtag": "a hashtag page, not a video; open one video in it and paste that link",
    "channel": "a channel page, not a video",
    "c": "a channel page, not a video",
    "user": "a channel page, not a video",
    "feed": "a YouTube page with no video in it",
    "gaming": "a YouTube page with no video in it",
    "music": "a YouTube page with no video in it",
    "podcasts": "a YouTube page with no video in it",
    "playables": "a YouTube page with no video in it",
}


def youtube_non_video_reason(url):
    """Why this YouTube URL is not a single video, or None if it is one.

    A search page, a bare playlist, a channel or a hashtag is walked entry by
    entry by yt-dlp even with ``noplaylist`` (that option only strips the
    ``list=`` off a ``watch`` link). Measured in the prod container on
    17-sep-2026: a ``results?search_query=`` URL held the probe's executor
    thread for 2220 s and still failed on an entry that "premieres in 4 days",
    after the same URL had paid the per-GB proxy three times in a day. So the
    check is by path, up front and free: nothing that is not one video is
    worth a single request.

    It is an allowlist, not a list of bad paths. The first version named the
    pages it knew (search, playlist, channel, @handle) and let everything else
    through, and on 20-sep-2026 a URL whose browse yt-dlp titled "viralshorts"
    walked to page 23 on the static pool, escalated on the "Unable to download
    API page" errors that produced, and walked the same pages again through
    the per-GB proxy until YouTube rate-limited it.
    """
    from urllib.parse import urlparse, parse_qs
    try:
        parts = urlparse(url or "")
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host == "youtu.be":
        return None if parts.path.strip("/") else "youtu.be link without a video id"
    if not (host == "youtube.com" or host.endswith(".youtube.com")):
        return None
    path = parts.path.rstrip("/") or "/"
    segments = [seg for seg in path.split("/") if seg]
    if not segments:
        return "a YouTube page with no video in it"
    first = segments[0]
    if first in ("watch", "watch_popup"):
        return None if parse_qs(parts.query).get("v") else "a watch page without a video id"
    if first in _SINGLE_VIDEO_PREFIXES:
        return None if len(segments) > 1 else f"a /{first} link without a video id"
    if first.startswith("@") or first in _NOT_ONE_VIDEO:
        return _NOT_ONE_VIDEO.get(first, "a channel page, not a video")
    return ("a YouTube page that is not one video; open the video and paste "
            "the link of the video itself")


def pot_provider_args(bgutil_http, bgutil_script):
    """Extractor args selecting the PO token provider (bgutil http or script)."""
    if bgutil_http:
        return {"youtubepot-bgutilhttp": {"base_url": [bgutil_http]}}
    if bgutil_script:
        return {"youtubepot-bgutilscript": {"script_path": [bgutil_script]}}
    return {}


def hd_extractor_args(bgutil_http, bgutil_script):
    """Extractor args for the HD attempt, or None when no PO token provider
    is configured (the HD path needs one; the plan then skips it)."""
    provider = pot_provider_args(bgutil_http, bgutil_script)
    if not provider:
        return None
    return {**provider, "youtube": {"player_client": list(HD_CLIENTS)}}


def fallback_extractor_args(bgutil_http, bgutil_script):
    """Extractor args for the conservative attempt: same live client list,
    the provider when there is one, and never ``player_skip`` (see module
    docstring). Without a provider mweb still serves the progressive 360p
    format, which is enough for a probe and better than no download."""
    return {**pot_provider_args(bgutil_http, bgutil_script),
            "youtube": {"player_client": list(HD_CLIENTS)}}


_CONTENT_HINTS = (
    "private video", "has been removed", "members-only",
    "join this channel", "not available on this app", "is not a valid url",
    "unsupported url", "no video formats found", "premieres in", "will begin in",
    "this live event", "no duration in metadata", "requested format is not available",
    "account has been terminated", "video is age", "confirm your age",
    # An uploader's country block: the residential pool exits from the same
    # blocked countries, so the paid probe failed with the identical error in
    # 5 of the 6 cases between 3-sep and 5-sep-2026 (3.6 MB each, and the
    # Telegram alert claimed the paid proxy "answered").
    "available in your country", "in your country", "geo-restricted", "geoblock",
    "blocked it in your country",
)
# Errors on a free (static) route that a different IP could fix. Only these
# justify spending the per-GB proxy on the same URL; a private, removed or
# members-only video fails the same on every IP, and a live stream has no
# duration anywhere. Before this list every one of those went to the paid
# proxy twice (both extractors), ~1.7 MB a time — the "1.76 MB, 2 requests"
# rows that filled the DataImpulse panel on 31-aug-2026.
_IP_SPECIFIC_HINTS = (
    "sign in to confirm you", "not a bot", "http error 403", "http error 429",
    "http error 407", "http error 502", "http error 503", "proxyerror",
    "tunnel connection failed", "connection reset", "timed out", "timeout",
    "unable to download webpage", "unable to download api page",
    # "Video unavailable" looks like a content error but is NOT reliable on
    # the static pool: on 1-sep-2026 five videos "unavailable" on all three
    # Decodo IPs downloaded fine through the residential proxy (proxy_usage
    # rows 19:33-07:07). YouTube serves a fake unavailable to IPs it dislikes
    # — the same symptom as the 19-aug server-IP ban. A truly dead link costs
    # ~3 MB to re-check; a real video wrongly refused costs the job.
    "video unavailable",
    "remote end closed", "connection refused", "network is unreachable",
    "name or service not known", "eof occurred",
)


def static_failure_warrants_paid(err) -> bool:
    """Does this failure on a free route justify retrying through the paid proxy?"""
    e = str(err or "").lower()
    if any(h in e for h in _CONTENT_HINTS):
        return False
    return any(h in e for h in _IP_SPECIFIC_HINTS)
