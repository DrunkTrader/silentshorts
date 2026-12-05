"""Glue for the optional shout and chat signals: compute them, then add them to the ranking.

Both signals are best effort and switchable (``features``): a failure or a
disabled feature yields no moments and the ranking is exactly what it was.
The blend is additive on top of the heatmap blend (``score/100 + w * signal``),
so a window with no signal keeps its own score and is never pushed down.
"""
import concurrent.futures
import os
import subprocess
import tempfile

from silentshorts import features
from silentshorts.selection import chat_signal, heatmap_signals, shout_signal

_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-fetch")


def start_chat_fetch(url, workdir):
    """Begin the slow chat-replay download in the background; ``None`` when off."""
    if not url or not features.enabled("chat_signal"):
        return None
    return _pool.submit(chat_signal.fetch_live_chat, url, workdir)


def chat_moments(future, start_seconds=0.0, wait=None):
    """Moments from the background fetch, on the local timeline; ``[]`` on timeout or failure."""
    if future is None:
        return []
    wait = float(os.environ.get("CHAT_WAIT_SECONDS", "90")) if wait is None else wait
    try:
        messages = future.result(timeout=wait)
    except Exception:  # timeout or a fetch error: the signal is simply absent
        return []
    shifted = [{**m, "t_seconds": m["t_seconds"] - start_seconds} for m in messages
               if m["t_seconds"] >= start_seconds]
    return chat_signal.detect_chat_moments(shifted)


def shouts_from_media(media_path, words):
    """Loud-voice moments from the job's audio and ASR words; ``[]`` when off or on any failure."""
    def _go():
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "mono.wav")
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", media_path, "-vn", "-ac", "1",
                            "-ar", "16000", "-c:a", "pcm_s16le", wav], check=True, timeout=600)
            levels = shout_signal.rms_db_per_second(wav)
        return shout_signal.detect_shouts(levels, words)
    return features.run("shout_signal", _go, default=[])


def window_extra(windows, shouts=(), chat=()):
    """``{window_id: boost}``: the weighted shout and chat scores per window."""
    out = {}
    for scores, weight in ((shout_signal.window_scores(windows, shouts) if shouts else {},
                            shout_signal.shout_weight()),
                           (chat_signal.window_scores(windows, chat) if chat else {},
                            chat_signal.chat_weight())):
        for wid, s in scores.items():
            out[wid] = out.get(wid, 0.0) + weight * s
    return out


def rank(scored, replay, n_windows, extra):
    """``scored`` best first: the heatmap order, plus the additive boost when there is one."""
    if not extra:
        return heatmap_signals.rank_scored(scored, replay, n_windows)
    w = heatmap_signals.heat_weight()
    use_heat = w > 0 and n_windows and len(replay) * 2 >= n_windows
    return sorted(scored, reverse=True, key=lambda s: heatmap_signals.blend(
        s.get("score", 0), (replay.get(s.get("id")) or {}).get("heat_pct") if use_heat else None, w)
        + extra.get(s.get("id"), 0.0))
