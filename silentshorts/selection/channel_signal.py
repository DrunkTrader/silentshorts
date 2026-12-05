"""What already works on the creator's own channel, as a hint for clip scoring.

A stream-clipper guide scores a clip by "will it work on YouTube today",
looking at the channel's own Shorts. ``fetch_channel_context`` lists the
channel's latest Shorts with yt-dlp (flat: the tab only, no video pages) and
``build_context`` turns them into a few lines; ``prompt_rule`` wraps those for
the scoring prompt. Best effort: any failure gives "" and the job goes on.
"""
import os
import random
import re
import statistics
from collections import Counter
from urllib.parse import unquote, urlsplit

_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com")
# Allowlist: a handle or a channel id, optionally followed by one of its tabs.
_CHANNEL_PATH = re.compile(r"/(@[\w.-]{1,100}|channel/UC[A-Za-z0-9_-]{22})"
                           r"(?:/(?:shorts|videos|featured|streams))?/?")
_WORD = re.compile(r"\w{3,}")
_STOP = {"the", "and", "for", "with", "this", "that", "you", "your", "are", "was", "his",
         "her", "she", "they", "what", "how", "when", "who", "not", "but", "just", "all",
         "from", "our", "out", "its", "shorts", "short"}
TITLE_CHARS = 80


def channel_shorts_url(url):
    """The Shorts tab of a YouTube channel or @handle URL, rebuilt from its parts; None otherwise."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in _HOSTS:
        return None
    m = _CHANNEL_PATH.fullmatch(unquote(parts.path))
    return f"https://www.youtube.com/{m.group(1)}/shorts" if m else None


def _list_shorts(url: str, limit: int) -> list:
    import yt_dlp
    from silentshorts.pipeline import ssrf_guard

    statics = [p.strip() for p in os.environ.get("STATIC_PROXY_URLS", "").split(",") if p.strip()]
    random.shuffle(statics)
    # Direct, then statics. Never the paid per-GB proxy for a prompt hint, and the
    # pipeline child may not import cloud/ (server secrets).
    routes = ([None] if os.environ.get("DIRECT_FIRST", "").strip() == "1" or not statics else []) + statics
    err = None
    for proxy in routes:
        opts = {"extract_flat": True, "playlistend": limit, "skip_download": True,
                "quiet": True, "no_warnings": True, "socket_timeout": 15}
        if proxy:
            opts["proxy"] = proxy
        try:
            with ssrf_guard.guarded(), yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False) or {}
        except Exception as e:
            err = e
            continue
        return [{"title": entry.get("title"), "view_count": entry.get("view_count"),
                 "upload_date": entry.get("upload_date")}
                for entry in (info.get("entries") or []) if isinstance(entry, dict)][:limit]
    raise err or RuntimeError("no route")


def fetch_channel_context(channel_url, limit=15) -> str:
    """``build_context`` of the channel's latest Shorts, or "" on any failure."""
    url = channel_shorts_url(channel_url)
    if not url:
        return ""
    try:
        return build_context(_list_shorts(url, max(1, min(int(limit), 50))))
    except Exception as e:  # best effort: never fail a job over a hint
        print(f"   ℹ️ Channel Shorts unavailable ({type(e).__name__}); no channel signal.")
        return ""


def build_context(items, top=5) -> str:
    """Top titles by views, median views and common title words, as a few lines."""
    rows = []
    for item in items or []:
        title = " ".join(str((item or {}).get("title") or "").split())[:TITLE_CHARS]
        views = (item or {}).get("view_count")
        if title:
            rows.append((views if isinstance(views, (int, float)) else None, title))
    if not rows:
        return ""
    known = [v for v, _ in rows if v is not None]
    lines = [f"Latest {len(rows)} Shorts on the channel"
             + (f", median {int(statistics.median(known)):,} views." if known else ".")]
    lines.append("Most viewed:")
    for views, title in sorted(rows, key=lambda r: r[0] or 0, reverse=True)[:top]:
        lines.append(f'- "{title}"' + (f" ({int(views):,} views)" if views is not None else ""))
    words = Counter(w for _, t in rows for w in set(_WORD.findall(t.lower())) if w not in _STOP)
    common = [w for w, n in words.most_common(8) if n > 1]
    if common:
        lines.append("Common title words: " + ", ".join(common) + ".")
    return "\n".join(lines)


def prompt_rule(context: str) -> str:
    """Lines for the clip-scoring prompt, or "" without a context."""
    if not context:
        return ""
    return ("WHAT ALREADY WORKS ON THIS CHANNEL (its own recent Shorts):\n" + context + "\n"
            "Score each moment partly for how well it fits what already works on this channel. "
            "Do not copy these titles.")
