"""Feature registry: one table of what can be switched off.

The main workflow (ingest, transcribe, select, cut, reframe) is ``CORE`` and is
never switchable. Everything else is optional: a disabled or failing optional
feature is skipped and the job carries on without it.

Switch features with the environment:
  DISABLED_FEATURES=shout_signal,chat_signal   comma list, turns these off
  ENABLED_FEATURES=live_obs                    turns on features that default off
  FEATURE_<NAME>=0|1                           one feature, wins over the lists

Pre-existing switches (DISABLE_YOUTUBE_URL, AUTOPILOT_DISABLED,
LIFECYCLE_EMAILS_DISABLED) keep working and are folded in below.

Call sites use ``run(name, fn, *args, default=...)`` so a feature that is off or
raises logs one line and yields ``default``; they never need their own try/except.
"""
import os
import sys

CORE = ("ingest", "transcribe", "select", "cut", "reframe")

# name -> (default_on, legacy env var that disables it when truthy, or None)
OPTIONAL = {
    "heatmap_signal":   (True,  None),   # YouTube "most replayed" score blend
    "twitch_signal":    (True,  None),   # Twitch viewer-clip score blend
    "shout_signal":     (True,  None),   # loud-voice moments as a score signal
    "chat_signal":      (True,  None),   # chat-replay spikes as a score signal
    "channel_scoring":  (False, None),   # score against the channel's own Shorts
    "profanity_mask":   (False, None),   # star swear words in captions
    "game_pin":         (True,  None),   # keep a user-given game name in titles
    "speaker_filter":   (False, None),   # drop game-character lines from captions
    "hinglish":         (True,  None),   # Roman-letter Hindi captions
    "upload_gate":      (True,  None),   # score floor + daily cap on auto upload
    "youtube_upload":   (True,  None),
    "dubbing":          (True,  None),
    "s3_backup":        (True,  None),
    "social_post":      (True,  None),
    "hook_overlay":     (True,  None),
    "thumbnails":       (True,  None),
    "telegram":         (True,  None),
    "autopilot":        (True,  "AUTOPILOT_DISABLED"),
    "lifecycle_emails": (True,  "LIFECYCLE_EMAILS_DISABLED"),
    "youtube_url":      (True,  "DISABLE_YOUTUBE_URL"),
    "live_obs":         (False, None),   # live OBS replay-buffer watcher
    "byok_web":         (False, None),   # per-request user keys in Cloud mode
}

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _names(var):
    return {n.strip().lower() for n in os.environ.get(var, "").split(",") if n.strip()}


def enabled(name):
    """True when the feature should run. Core features are always on."""
    if name in CORE:
        return True
    if name not in OPTIONAL:
        raise KeyError(f"unknown feature {name!r}")
    default_on, legacy = OPTIONAL[name]
    one = os.environ.get("FEATURE_" + name.upper(), "").strip().lower()
    if one in _TRUE:
        return True
    if one in _FALSE:
        return False
    if name in _names("DISABLED_FEATURES"):
        return False
    if legacy and os.environ.get(legacy, "").strip().lower() in _TRUE:
        return False
    return default_on or name in _names("ENABLED_FEATURES")


def run(name, fn, *args, default=None, **kwargs):
    """Run ``fn`` if ``name`` is enabled; on any error log one line and return ``default``."""
    if not enabled(name):
        return default
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # an optional feature must never fail the job
        print(f"⚠️ [feature:{name}] skipped: {type(e).__name__}: {e}", file=sys.stderr)
        return default


def status():
    """{name: bool} for every optional feature, for the doctor and the API."""
    return {n: enabled(n) for n in OPTIONAL}
