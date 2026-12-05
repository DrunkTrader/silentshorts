"""YouTube live-chat replay spikes as evidence for window scoring.

Mirrors ``heatmap_signals``: pure functions over the windows, blended into the
LLM score with a small weight, never ranking on its own. A past stream keeps
its chat; when viewers flood it (or fill it with "clip it" / "lol"), something
just happened on stream. Chat reacts late, so the moment is placed
``CHAT_DELAY_SECONDS`` before the spike.

``fetch_live_chat`` is best effort: any failure, or a video that was never a
stream, returns ``[]`` and the job carries on without the signal.
"""
import glob
import json
import os
import re
import statistics
from typing import Dict, List

BUCKET_SECONDS = 10
BASELINE_SECONDS = 180
IGNORE_FIRST_SECONDS = 300   # stream openings are "hi" spam, not moments
SPIKE_RATIO = 2.5
MIN_SPIKE_MESSAGES = 5
MIN_HYPE_MESSAGES = 4
MERGE_SECONDS = 40

_HYPE = re.compile(r"\b(?:clip\w*|l+o+l+(?:o+l+)*|omg+)\b|[\U0001F602\U0001F923]", re.IGNORECASE)


def chat_delay_seconds() -> float:
    """``CHAT_DELAY_SECONDS`` (default 12): how far chat lags what it reacts to."""
    try:
        return float(os.environ.get("CHAT_DELAY_SECONDS", "12"))
    except ValueError:
        return 12.0


def _triggers(messages) -> List[float]:
    """Start times of the buckets that fire, once per trigger (a bucket that
    spikes AND is full of hype words counts twice)."""
    buckets: Dict[int, List[str]] = {}
    for m in messages or []:
        try:
            t = float(m["t_seconds"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= t < float("inf"):
            buckets.setdefault(int(t // BUCKET_SECONDS), []).append(str(m.get("text") or ""))
    if not buckets:
        return []
    counts = [len(buckets.get(i, ())) for i in range(max(buckets) + 1)]
    back = BASELINE_SECONDS // BUCKET_SECONDS
    out = []
    for i in range(IGNORE_FIRST_SECONDS // BUCKET_SECONDS, len(counts)):
        n = counts[i]
        if n >= MIN_SPIKE_MESSAGES and n >= SPIKE_RATIO * statistics.median(counts[i - back:i]):
            out.append(float(i * BUCKET_SECONDS))
        hype = sum(1 for text in buckets.get(i, ()) if _HYPE.search(text))
        if hype >= MIN_HYPE_MESSAGES and hype * 3 >= n:
            out.append(float(i * BUCKET_SECONDS))
    return out


def detect_chat_moments(messages, delay=None) -> List[dict]:
    """``[{"start", "end", "score", "triggers"}]`` in video seconds.

    Triggers within ``MERGE_SECONDS`` of the previous one join its moment, and
    each one added raises the score (1 trigger 0.5, 2 -> 0.75, 3 -> 0.875).
    """
    lag = chat_delay_seconds() if delay is None else float(delay)
    moments: List[dict] = []
    last = None
    for t in _triggers(messages):
        if last is not None and t - last <= MERGE_SECONDS:
            m = moments[-1]
            m["triggers"] += 1
        else:
            m = {"first": t, "triggers": 1}
            moments.append(m)
        m["last"] = last = t
    return [{"start": max(0.0, m["first"] - lag),
             "end": max(0.0, m["last"] + BUCKET_SECONDS - lag),
             "score": 1 - 0.5 ** m["triggers"], "triggers": m["triggers"]} for m in moments]


def window_scores(windows: List[dict], moments: List[dict]) -> Dict[str, float]:
    """``{window_id: 0..1}`` for windows holding a moment's midpoint; the
    strongest such moment decides. Windows without one are absent (no evidence)."""
    out: Dict[str, float] = {}
    for m in moments or []:
        mid = (m["start"] + m["end"]) / 2
        for w in windows or []:
            if w["start"] <= mid < w["end"]:
                out[w["id"]] = max(out.get(w["id"], 0.0), m["score"])
    return out


def chat_weight() -> float:
    """``CHAT_WEIGHT`` (default 0.1, clamped 0-1); 0 disables the blend.

    Add it, ``score/100 + w * chat``: the score is sparse, so
    ``heatmap_signals.blend``'s centring on 0.5 would push every window
    without a chat moment down."""
    try:
        return min(1.0, max(0.0, float(os.environ.get("CHAT_WEIGHT", "0.1"))))
    except ValueError:
        return 0.1


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
def parse_live_chat(path) -> List[dict]:
    """``[{"t_seconds", "text"}]`` from yt-dlp's ``.live_chat.json`` (JSON lines).

    Emoji runs keep their character (a custom channel emoji its shortcut), so
    a laughing emoji reaches the hype match. Malformed lines are skipped.
    """
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                out.extend(_line_messages(json.loads(line)["replayChatItemAction"]))
            except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                continue
    return out


def _line_messages(replay) -> List[dict]:
    t = int(replay["videoOffsetTimeMsec"]) / 1000.0
    if t < 0:
        return []
    out = []
    for action in replay.get("actions") or []:
        for renderer in ((action.get("addChatItemAction") or {}).get("item") or {}).values():
            runs = (renderer.get("message") or {}).get("runs")
            if not runs:
                continue  # membership / system events carry no message
            parts = []
            for run in runs:
                emoji = run.get("emoji") or {}
                parts.append(run.get("text") or (
                    (emoji.get("shortcuts") or [""])[0] if emoji.get("isCustomEmoji")
                    else emoji.get("emojiId") or ""))
            out.append({"t_seconds": t, "text": "".join(parts)})
    return out


def fetch_live_chat(url, workdir, allow_paid=False) -> List[dict]:
    """The chat replay of a past YouTube stream, ``[{"t_seconds", "text"}]``.

    Same routes as the metering probe (``plan_probe_proxies``): direct when
    allowed, the static pool, and the per-GB proxy only with ``allow_paid``
    and only after a free route failed for a reason another IP can fix. Off
    by default: a long replay is thousands of requests whose bytes nothing
    records in the proxy ledger. Each route tries the account cookies first,
    then anonymous. ``[]`` on any failure. The replay (~1.4 MB a stream
    minute) lands in a fresh folder under ``workdir`` that is removed after.
    """
    ck_path = out_dir = None
    try:
        import random
        import shutil
        import tempfile

        import yt_dlp

        from silentshorts.api.security_utils import assert_public_url
        from silentshorts.cloud.metering import (is_youtube_url, plan_probe_proxies,
                                                 static_failure_warrants_paid)
        from silentshorts.pipeline import ssrf_guard
        from silentshorts.pipeline.yt_clients import (fallback_extractor_args, hd_extractor_args,
                                                      js_runtimes, youtube_non_video_reason)
        assert_public_url(url)
        if not is_youtube_url(url) or youtube_non_video_reason(url):
            return []
        os.makedirs(workdir, exist_ok=True)
        out_dir = tempfile.mkdtemp(prefix="chat_", dir=workdir)

        bgutil_http = os.environ.get("BGUTIL_BASE_URL", "").strip()
        bgutil_script = os.environ.get("BGUTIL_SCRIPT_PATH", "").strip()
        hd_args = hd_extractor_args(bgutil_http, bgutil_script)
        strategies = ([(hd_args, True)] if hd_args else []) + [
            (fallback_extractor_args(bgutil_http, bgutil_script), not hd_args)]
        statics = [p.strip() for p in os.environ.get("STATIC_PROXY_URLS", "").split(",") if p.strip()]
        if statics:
            k = random.randrange(len(statics))
            statics = statics[k:] + statics[:k]
        paid = os.environ.get("PROXY_URL", "").strip() if allow_paid else ""
        proxies = plan_probe_proxies(os.environ.get("DIRECT_FIRST", "").strip() == "1", statics, paid)

        if os.environ.get("YOUTUBE_COOKIES"):
            # The system temp dir, like the metering probe: never a job dir that gets served.
            fd, ck_path = tempfile.mkstemp(prefix="chat_ck_", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(os.environ["YOUTUBE_COOKIES"])

        class _QuietLogger:
            def debug(self, msg): pass
            def info(self, msg): pass
            def warning(self, msg): pass
            def error(self, msg): pass

        js = js_runtimes()
        free_errors = []
        for proxy in proxies:
            if paid and proxy == paid and not any(static_failure_warrants_paid(e) for e in free_errors):
                break
            for extractor_args, use_cookies in strategies:
                opts = {"skip_download": True, "writesubtitles": True, "subtitleslangs": ["live_chat"],
                        "noplaylist": True, "cachedir": False,
                        "quiet": True, "no_warnings": True, "logger": _QuietLogger(),
                        "socket_timeout": 20, "retries": 2, "extractor_args": extractor_args,
                        "outtmpl": os.path.join(out_dir, "chat.%(ext)s"),
                        **({"cookiefile": ck_path} if ck_path and use_cookies else {}),
                        **({"proxy": proxy} if proxy else {}),
                        **({"js_runtimes": js} if js else {})}
                try:
                    with ssrf_guard.guarded(), yt_dlp.YoutubeDL(opts) as ydl:
                        ydl.extract_info(url, download=True)
                except Exception as e:
                    free_errors.append(str(e)[:300])
                    continue
                # Extraction worked: no file means the video was never a stream.
                files = glob.glob(os.path.join(glob.escape(out_dir), "*.live_chat.json"))
                messages = parse_live_chat(files[0]) if files else []
                print(f"   💬 Live chat replay: {len(messages)} message(s).")
                return messages
        print(f"   ℹ️ Live chat replay unavailable ({(free_errors or ['no route'])[-1][:200]}).")
    except Exception as e:  # best effort: never fail a job over a hint
        print(f"   ℹ️ Live chat replay unavailable ({type(e).__name__}: {e}).")
    finally:
        if ck_path:
            try:
                os.remove(ck_path)
            except OSError:
                pass
        if out_dir:
            shutil.rmtree(out_dir, ignore_errors=True)
    return []
