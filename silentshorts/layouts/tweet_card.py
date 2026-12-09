"""Tweet Card template: a dark "tweet" card over the blurred clip, the clip
playing in a 16:9 window inside it.

The card chrome is drawn by the Remotion ``TweetCard`` composition from the
props below; this module composites the clip behind its window.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, fields
from typing import Optional

from silentshorts.layouts import layout_ranges
from silentshorts.paths import PROJECT_ROOT
from silentshorts.render.ffmpeg_utils import METADATA_SCRUB, blurred_backdrop, video_encode_args

FRAME_W, FRAME_H = 1080, 1920
CARD = {"x": 48, "y": 380, "w": 984, "h": 1130}
WINDOW = {"x": 72, "y": 696, "w": 936, "h": 526}
LAYOUT_NAME = "tweet_card"
HEADLINE_MAX = 90
SKULL = "\U0001F480"
AVATAR_MAX_BYTES = 2_000_000
AVATAR_TYPES = ("image/png", "image/jpeg", "image/webp")
CAPTION_INSET_PX = 28
CAPTION_FONT_SCALE = 0.55
ASS_PLAY_RES_Y = 288


def enabled() -> bool:
    return os.environ.get("TWEET_CARD", "").strip() == "1"


@dataclass(frozen=True)
class TweetCardConfig:
    profile_name: str = "Your Channel"
    handle: str = "@yourchannel"
    avatar_path: Optional[str] = None
    show_badge: bool = False
    show_stats: bool = False
    headline: str = ""
    date_line: str = ""
    retweets: int = 0
    quote_tweets: int = 0
    likes: int = 0

    @classmethod
    def from_env(cls, headline: str = "") -> "TweetCardConfig":
        """``TWEET_CARD_CONFIG`` is a JSON object of the fields above; unknown
        keys and bad values are ignored so a typo never costs the clip."""
        raw = os.environ.get("TWEET_CARD_CONFIG", "").strip()
        try:
            given = json.loads(raw) if raw else {}
        except ValueError:
            given = {}
        if not isinstance(given, dict):
            given = {}
        types = {f.name: f.type for f in fields(cls)}
        values = {}
        for name, value in given.items():
            kind = types.get(name)
            if kind is None or name == "headline":
                continue
            if kind == "bool" and isinstance(value, bool):
                values[name] = value
            elif kind == "int" and isinstance(value, int) and not isinstance(value, bool):
                values[name] = max(0, value)
            elif kind in ("str", "Optional[str]") and isinstance(value, str):
                values[name] = value.strip()[:80]
        return cls(headline=headline, **values)

    def avatar_data_uri(self) -> Optional[str]:
        path = self.avatar_path
        if not path or not os.path.isfile(path):
            return None
        mime = mimetypes.guess_type(path)[0]
        if mime not in AVATAR_TYPES or os.path.getsize(path) > AVATAR_MAX_BYTES:
            return None
        with open(path, "rb") as f:
            return f"data:{mime};base64,{base64.b64encode(f.read()).decode()}"

    def props(self) -> dict:
        return {
            "profileName": self.profile_name,
            "handle": self.handle,
            "avatar": self.avatar_data_uri(),
            "showBadge": self.show_badge,
            "showStats": self.show_stats,
            "headline": self.headline,
            "dateLine": self.date_line,
            "retweets": self.retweets,
            "quoteTweets": self.quote_tweets,
            "likes": self.likes,
            "card": CARD,
            "window": WINDOW,
        }


HEADLINE_PROMPT = """Write the headline of a viral short-form video, in the style of a tweet:
one plain sentence of at most {limit} characters that says what happens and
sets up a payoff, like "He couldn't stand after the duel but his rival let him live".
Use only what the transcript and summary below support; never invent names,
numbers or events, and never claim anything about a real person that is not in
the transcript. Write it in the transcript's language ({language}). No hashtags,
no quotation marks, no emoji (one is added afterwards).

Summary: {summary}
Transcript: {transcript}

Answer with JSON: {{"headline": "..."}}"""


def headline_prompt(transcript_words: str, summary: str, language: str) -> str:
    return HEADLINE_PROMPT.format(
        limit=HEADLINE_MAX - 10, language=language or "unknown",
        summary=(summary or "(none)")[:300],
        transcript=(transcript_words or "(no speech)")[:3000])


def headline_schema():
    from pydantic import BaseModel

    class CardHeadline(BaseModel):
        headline: str

    return CardHeadline


def clamp_headline(text: str) -> str:
    """One line of at most HEADLINE_MAX characters ending in the skull."""
    text = " ".join(str(text or "").replace(SKULL, "").split()).strip(" .!?,;:-")
    room = HEADLINE_MAX - len(SKULL) - 1
    if len(text) > room:
        text = text[:room].rsplit(" ", 1)[0].rstrip(" .,;:-") or text[:room]
    return f"{text} {SKULL}" if text else ""


def margin_for(ranges) -> Optional[int]:
    """The caption margin for a clip whose layout ranges say it carries the
    card, else None (captions keep their usual place)."""
    if any(r["layout"] == LAYOUT_NAME for r in layout_ranges.normalise(ranges)):
        return caption_margin_v()
    return None


def caption_margin_v() -> int:
    """Bottom margin, in ASS PlayRes units, that keeps captions inside the
    clip window just above its lower edge."""
    px = FRAME_H - (WINDOW["y"] + WINDOW["h"]) + CAPTION_INSET_PX
    return round(px * ASS_PLAY_RES_Y / FRAME_H)


BACKDROP_SIGMA = 60
STILL_TIMEOUT_SECONDS = 240
ENCODE_TIMEOUT_SECONDS = 1800
_still_lock = threading.Lock()


def render_card_png(cfg: TweetCardConfig, out_png: str) -> None:
    """One transparent 1080x1920 PNG of the card via ``remotion still``. The
    bundle is cached between calls, but concurrent calls would each re-bundle,
    so they are serialised."""
    remotion_dir = os.path.join(PROJECT_ROOT, "remotion")
    npx = shutil.which("npx")
    if not npx or not os.path.isdir(os.path.join(remotion_dir, "node_modules")):
        raise RuntimeError("remotion dependencies are not installed")
    with tempfile.TemporaryDirectory() as tmp:
        props_path = os.path.join(tmp, "props.json")
        with open(props_path, "w", encoding="utf-8") as f:
            json.dump(cfg.props(), f)
        cmd = [npx, "remotion", "still", "src/index.ts", "TweetCard", out_png,
               "--image-format=png", f"--props={props_path}"]
        browser = os.environ.get("REMOTION_BROWSER_EXECUTABLE", "").strip()
        if browser:
            cmd.append(f"--browser-executable={browser}")
        with _still_lock:
            subprocess.run(cmd, cwd=remotion_dir, check=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=STILL_TIMEOUT_SECONDS)
    if not os.path.isfile(out_png):
        raise RuntimeError("remotion produced no card image")


def _duration(path: str) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path], timeout=60)
    return float(out.decode().strip())


def filtergraph() -> str:
    w = WINDOW
    return (
        f"[0:v]split=2[bgsrc][fgsrc];"
        f"[bgsrc]{blurred_backdrop(FRAME_W, FRAME_H, BACKDROP_SIGMA)}[bg];"
        f"[fgsrc]scale={w['w']}:{w['h']}:force_original_aspect_ratio=increase,"
        f"crop={w['w']}:{w['h']}[fg];"
        f"[bg][fg]overlay={w['x']}:{w['y']}[mid];"
        f"[mid][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
    )


def render(input_video: str, output_video: str, cfg: TweetCardConfig) -> bool:
    """Blurred cover-fill background, the clip in the 16:9 window, the card on
    top, in one ffmpeg pass. Raises on failure; the caller falls back."""
    fd, card_png = tempfile.mkstemp(suffix=".png", prefix="tweetcard_")
    os.close(fd)
    try:
        render_card_png(cfg, card_png)
        if os.path.exists(output_video):
            os.remove(output_video)
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", input_video, "-i", card_png,
               "-filter_complex", filtergraph(), "-map", "[v]", "-map", "0:a?",
               *video_encode_args(), "-c:a", "copy", *METADATA_SCRUB,
               "-movflags", "+faststart", output_video]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=ENCODE_TIMEOUT_SECONDS)
        layout_ranges.write(output_video, [(0.0, _duration(output_video), LAYOUT_NAME)])
    finally:
        if os.path.exists(card_png):
            os.remove(card_png)
    return True
