"""Loud-voice moments ("shouts") as evidence for window scoring.

Mirrors ``heatmap_signals``: pure functions over the windows, blended into the
LLM score with a small weight, never ranking on its own. A shout is the
speaker getting much louder than their own recent talking level, held for
whole seconds. Who is talking comes from the ASR word timings, not a dB gate,
so game sound, music or an explosion with nobody speaking never fires.
"""
import math
import os
import statistics
from typing import Dict, List

BASELINE_SECONDS = 180   # the speaker's own level over the last 3 minutes
MIN_BASELINE_SECONDS = 10  # fewer speech seconds than this is no baseline yet
MIN_RUN_SECONDS = 2      # whole seconds above the bar, never a single spike
SILENCE_DB = -100.0
FULL_SCORE_DB = 26.0     # a shout this far over the baseline scores 1


def rms_db_per_second(wav_path) -> List[float]:
    """RMS level (dBFS) of each whole second of a PCM WAV, channels averaged.

    Streams one second at a time, so a multi-hour source never sits in memory.
    """
    import wave

    import numpy as np
    levels = []
    with wave.open(str(wav_path), "rb") as w:
        rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        dtype, offset, scale = {1: (np.uint8, 128.0, 128.0), 2: (np.int16, 0.0, 32768.0),
                                4: (np.int32, 0.0, 2147483648.0)}[width]
        while True:
            raw = w.readframes(rate)
            if len(raw) < rate * channels * width:
                break  # a partial last second would read as a level of its own
            x = (np.frombuffer(raw, dtype=dtype).astype(np.float64) - offset) / scale
            x = x.reshape(-1, channels).mean(axis=1)
            rms = math.sqrt(float(np.mean(x * x)))
            levels.append(max(SILENCE_DB, 20 * math.log10(rms)) if rms > 0 else SILENCE_DB)
    return levels


def shout_db_over() -> float:
    """``SHOUT_DB_OVER`` (default 13): dB over the speech baseline a second must reach."""
    try:
        return float(os.environ.get("SHOUT_DB_OVER", "13"))
    except ValueError:
        return 13.0


def speech_seconds(words, n_seconds: int) -> List[bool]:
    """``mask[s]`` is True when a word overlaps ``[s, s+1)``."""
    mask = [False] * n_seconds
    for wd in words or []:
        try:
            s, e = float(wd["start"]), float(wd["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(s) and math.isfinite(e)) or e < s:
            continue
        for sec in range(max(0, int(s)), min(n_seconds, math.ceil(e) if e > s else int(s) + 1)):
            mask[sec] = True
    return mask


def detect_shouts(levels: List[float], words, db_over=None) -> List[dict]:
    """``[{"start", "end", "over_db"}]``: runs of at least ``MIN_RUN_SECONDS``
    speech seconds whose level is ``db_over`` above the median of the speech
    seconds in the previous ``BASELINE_SECONDS``. ``over_db`` is the run's peak."""
    bar = shout_db_over() if db_over is None else float(db_over)
    speech = speech_seconds(words, len(levels))
    over = [None] * len(levels)
    for t, level in enumerate(levels):
        if not speech[t]:
            continue
        history = [levels[s] for s in range(max(0, t - BASELINE_SECONDS), t) if speech[s]]
        if len(history) < MIN_BASELINE_SECONDS:
            continue
        diff = level - statistics.median(history)
        if diff >= bar:
            over[t] = diff
    shouts, t = [], 0
    while t < len(over):
        if over[t] is None:
            t += 1
            continue
        end = t
        while end < len(over) and over[end] is not None:
            end += 1
        if end - t >= MIN_RUN_SECONDS:
            shouts.append({"start": float(t), "end": float(end),
                           "over_db": round(max(over[t:end]), 2)})
        t = end
    return shouts


def window_scores(windows: List[dict], shouts: List[dict]) -> Dict[str, float]:
    """``{window_id: 0..1}`` for windows holding a shout's midpoint; the
    loudest such shout decides. Windows without one are absent (no evidence)."""
    out: Dict[str, float] = {}
    for sh in shouts or []:
        mid = (sh["start"] + sh["end"]) / 2
        score = min(1.0, max(0.0, sh["over_db"] / FULL_SCORE_DB))
        for w in windows or []:
            if w["start"] <= mid < w["end"]:
                out[w["id"]] = max(out.get(w["id"], 0.0), score)
    return out


def shout_weight() -> float:
    """``SHOUT_WEIGHT`` (default 0.1, clamped 0-1); 0 disables the blend.

    Add it, ``score/100 + w * shout``: the score is sparse (most windows have
    none), so ``heatmap_signals.blend``'s centring on 0.5 would push every
    window without a shout down."""
    try:
        return min(1.0, max(0.0, float(os.environ.get("SHOUT_WEIGHT", "0.1"))))
    except ValueError:
        return 0.1
