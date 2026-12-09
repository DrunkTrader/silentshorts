"""Tweet Card template: a dark "tweet" card over the blurred clip, the clip
playing in a 16:9 window inside it.

The card chrome is drawn by the Remotion ``TweetCard`` composition from the
props below; the render module composites the clip behind its window.
"""
from __future__ import annotations

import base64
import mimetypes
import os
from dataclasses import dataclass, fields
from typing import Optional

FRAME_W, FRAME_H = 1080, 1920
CARD = {"x": 48, "y": 380, "w": 984, "h": 1130}
WINDOW = {"x": 72, "y": 696, "w": 936, "h": 526}
HEADLINE_MAX = 90
SKULL = "\U0001F480"
AVATAR_MAX_BYTES = 2_000_000
AVATAR_TYPES = ("image/png", "image/jpeg", "image/webp")
CAPTION_INSET_PX = 28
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
        import json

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


def caption_margin_v() -> int:
    """Bottom margin, in ASS PlayRes units, that keeps captions inside the
    clip window just above its lower edge."""
    px = FRAME_H - (WINDOW["y"] + WINDOW["h"]) + CAPTION_INSET_PX
    return round(px * ASS_PLAY_RES_Y / FRAME_H)
