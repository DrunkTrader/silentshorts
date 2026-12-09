"""The Tweet Card configuration: one typed structure, validated at the
boundary, layered per-job > saved profile > TWEET_CARD_CONFIG > defaults."""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import random
import re
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import (BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints,
                      StrictBool, ValidationError, model_validator)

ENV_BASE = "TWEET_CARD_CONFIG"
ENV_PROFILE_FILE = "TWEET_CARD_PROFILE_FILE"
ENV_JOB = "TWEET_CARD_JOB_CONFIG"
ENV_AVATAR_DIR = "TWEET_CARD_AVATAR_DIR"

SKULL = "\U0001F480"
DEFAULT_DATE_LINE = "10:03 AM · Apr 16, 2025 · Twitter for iPhone"
DEFAULT_FOOTER = "Like & Subscribe Please \U0001F60A"
AVATAR_ID_RE = re.compile(r"^[0-9a-f]{32}$")
FONT_EXTENSIONS = (".ttf", ".otf", ".woff", ".woff2")
FONT_MAX_BYTES = 5_000_000
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

Color = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
Short = Annotated[str, StringConstraints(max_length=80)]
Count = Annotated[str, StringConstraints(min_length=1, max_length=12)]


class ConfigError(ValueError):
    """A configuration the user can fix; the message names the key."""


def _is_font_file(value: str) -> bool:
    return "/" in value or "\\" in value or value.lower().endswith(FONT_EXTENSIONS)


def _font_shorthand(value: Any) -> Any:
    if isinstance(value, str):
        return {"font_path": value} if _is_font_file(value) else {"family": value}
    return value


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Font(Section):
    family: Optional[Annotated[str, StringConstraints(max_length=60)]] = None
    font_path: Optional[Annotated[str, StringConstraints(max_length=500)]] = None

    @model_validator(mode="after")
    def _file_is_usable(self):
        path = self.font_path
        if path is not None and not (path.lower().endswith(FONT_EXTENSIONS) and os.path.isfile(path)
                                     and os.path.getsize(path) <= FONT_MAX_BYTES):
            raise ValueError("font_path must be an existing .ttf, .otf, .woff or .woff2 file up to 5 MB")
        return self


FontField = Annotated[Font, BeforeValidator(_font_shorthand)]


class Profile(Section):
    name: Annotated[str, StringConstraints(min_length=1, max_length=60)] = "Your Channel"
    handle: Annotated[str, StringConstraints(max_length=40)] = "@yourchannel"
    avatar: Optional[Annotated[str, StringConstraints(max_length=500)]] = None
    show_badge: StrictBool = False
    badge_color: Color = "#1d9bf0"
    show_menu_dots: StrictBool = True
    font: FontField = Font()


class Headline(Section):
    text: Annotated[str, StringConstraints(min_length=1, max_length=200)] = "auto"
    highlight: Literal["auto", "marker", "none"] = "auto"
    highlight_ratio: float = Field(0.5, ge=0.0, le=1.0)
    highlight_color: Color = "#FFD400"
    text_color: Color = "#FFFFFF"
    emoji: Annotated[str, StringConstraints(max_length=8)] = SKULL
    font: FontField = Font()
    size: Optional[int] = Field(None, ge=20, le=120)


class Window(Section):
    x: Optional[int] = Field(None, ge=0, le=1080)
    y: Optional[int] = Field(None, ge=0, le=1920)
    width: Optional[int] = Field(None, ge=200, le=1080)
    height: Optional[int] = Field(None, ge=120, le=1500)
    corner_radius: int = Field(0, ge=0, le=80)
    watermark: StrictBool = True
    watermark_text: Optional[Short] = None
    watermark_position: Literal["top-left", "top-right", "bottom-left", "bottom-right"] = "bottom-right"
    watermark_opacity: float = Field(0.6, ge=0.0, le=1.0)


class Footer(Section):
    enabled: StrictBool = True
    text: Annotated[str, StringConstraints(max_length=80)] = DEFAULT_FOOTER
    font: FontField = Font()
    size: int = Field(30, ge=12, le=80)
    color: Optional[Color] = None


class DateLine(Section):
    enabled: StrictBool = False
    text: Annotated[str, StringConstraints(min_length=1, max_length=80)] = DEFAULT_DATE_LINE
    font: FontField = Font()


class Stats(Section):
    enabled: StrictBool = True
    retweets: Count = "random"
    quote_tweets: Count = "random"
    likes: Count = "random"
    bookmarks: Optional[Count] = None
    likes_range: tuple[int, int] = (5_000, 500_000)
    seed: Optional[Union[int, Annotated[str, StringConstraints(max_length=80)]]] = None
    retweets_label: Annotated[str, StringConstraints(max_length=24)] = "Retweets"
    quote_tweets_label: Annotated[str, StringConstraints(max_length=24)] = "Quote Tweets"
    likes_label: Annotated[str, StringConstraints(max_length=24)] = "Likes"
    bookmarks_label: Annotated[str, StringConstraints(max_length=24)] = "Bookmarks"
    font: FontField = Font()

    @model_validator(mode="after")
    def _range_is_ordered(self):
        lo, hi = self.likes_range
        if not 1 <= lo <= hi <= 2_000_000_000:
            raise ValueError("likes_range must be [low, high] with 1 <= low <= high <= 2000000000")
        return self


class Icons(Section):
    enabled: StrictBool = True


class Colors(Section):
    background: Color = "#000000"
    text: Color = "#FFFFFF"
    secondary: Color = "#9AA0A6"
    divider: Color = "#333639"


class Captions(Section):
    font: FontField = Font()
    size_scale: float = Field(1.0, ge=0.4, le=3.0)
    uppercase: StrictBool = True
    words_per_chunk: int = Field(3, ge=1, le=8)
    outline_width: int = Field(4, ge=0, le=10)
    fill_color: Color = "#FFFFFF"
    outline_color: Color = "#000000"
    position: float = Field(0.06, ge=0.0, le=0.9)


class CardGeometry(Section):
    margin: int = Field(30, ge=0, le=200)
    y_offset: int = Field(0, ge=-600, le=600)


class TweetCardConfig(Section):
    profile: Profile = Profile()
    headline: Headline = Headline()
    window: Window = Window()
    footer: Footer = Footer()
    date: DateLine = DateLine()
    stats: Stats = Stats()
    icons: Icons = Icons()
    colors: Colors = Colors()
    captions: Captions = Captions()
    card: CardGeometry = CardGeometry()


def parse(data: Any) -> TweetCardConfig:
    if not isinstance(data, dict):
        raise ConfigError("the card config must be a JSON object")
    try:
        return TweetCardConfig.model_validate(data)
    except ValidationError as e:
        problems = []
        for err in e.errors():
            where = ".".join(str(p) for p in err["loc"])
            if err["type"] == "extra_forbidden":
                problems.append(f"{where}: unknown key")
            else:
                problems.append(f"{where}: {err['msg']}")
        raise ConfigError("; ".join(problems)) from None


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def reject_server_paths(data: dict) -> None:
    """Layers that arrive over the API may name an uploaded avatar by id and a
    font by family only: a path there would read an arbitrary server file."""
    def walk(node: dict, trail: str) -> None:
        for key, value in node.items():
            here = f"{trail}.{key}" if trail else key
            if (key == "font_path" and value is not None) or (
                    key == "font" and isinstance(value, str) and _is_font_file(value)):
                raise ConfigError(f"{here}: font files cannot be set over the API; use a family name")
            if isinstance(value, dict):
                walk(value, here)
    walk(data, "")
    profile = data.get("profile")
    avatar = profile.get("avatar") if isinstance(profile, dict) else None
    if avatar is not None and not (isinstance(avatar, str) and AVATAR_ID_RE.match(avatar)):
        raise ConfigError("profile.avatar: must be the id returned by the avatar upload")


def validate_untrusted(data: Any) -> dict:
    """The API boundary: the dict if it is a valid (partial) config, else ConfigError."""
    if not isinstance(data, dict):
        raise ConfigError("the card config must be a JSON object")
    reject_server_paths(data)
    parse(data)
    return data


def _json_layer(raw: str, label: str) -> Optional[dict]:
    try:
        data = json.loads(raw)
    except ValueError:
        print(f"[tweet-card] {label} is not valid JSON; ignored")
        return None
    if not isinstance(data, dict):
        print(f"[tweet-card] {label} is not a JSON object; ignored")
        return None
    return data


def read_profile_file(path: Optional[str]) -> Optional[dict]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return validate_untrusted(json.load(f))
    except (OSError, ValueError) as e:
        print(f"[tweet-card] saved profile ignored: {e}")
        return None


def load(env=None) -> TweetCardConfig:
    """The effective config: defaults < TWEET_CARD_CONFIG < saved profile <
    per-job JSON, merged section by section. A layer that does not validate is
    dropped with a log line, so a typo never costs a clip."""
    env = os.environ if env is None else env
    layers = []
    for label, var in (("TWEET_CARD_CONFIG", ENV_BASE), ("TWEET_CARD_JOB_CONFIG", ENV_JOB)):
        raw = (env.get(var) or "").strip()
        layers.append((label, _json_layer(raw, label) if raw else None))
    base, job = layers
    profile = read_profile_file((env.get(ENV_PROFILE_FILE) or "").strip() or None)
    merged: dict = {}
    for label, layer in (base, ("saved profile", profile), job):
        if not layer:
            continue
        candidate = deep_merge(merged, layer)
        try:
            parse(candidate)
        except ConfigError as e:
            print(f"[tweet-card] {label} ignored: {e}")
            continue
        merged = candidate
    return parse(merged)


def effective(data: dict) -> dict:
    return parse(data).model_dump(mode="json")


def format_count(n: int) -> str:
    n = int(n)
    if n < 1000:
        return str(max(n, 0))
    thousands = round(n / 1000, 1)
    if thousands < 1000:
        return f"{thousands:.1f}K"
    millions = round(n / 1_000_000, 1)
    if millions < 1000:
        return f"{millions:.1f}M"
    return f"{round(n / 1_000_000_000, 1):.1f}B"


_COUNT_RE = re.compile(r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kKmMbB]?)\s*$")


def parse_count(text: str) -> Optional[int]:
    m = _COUNT_RE.match(text or "")
    if not m:
        return None
    scale = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}[m.group(2).lower()]
    return int(float(m.group(1).replace(",", "")) * scale)


def rng_for(*parts: Any) -> random.Random:
    return random.Random(hashlib.sha256("|".join(str(p) for p in parts).encode()).digest())


def resolve_stats(stats: Stats, seed: Any) -> dict:
    """Display strings for each stat. "random" values come from one seeded
    chain (likes, then retweets, then quote tweets), so they stay plausible
    relative to each other and identical for the same seed; a hand-filled value
    anchors the values derived from it."""
    rng = rng_for("stats", stats.seed if stats.seed is not None else seed)
    lo, hi = stats.likes_range
    drawn_likes = int(math.exp(rng.uniform(math.log(lo), math.log(hi))))
    retweet_share = rng.uniform(0.03, 0.25)
    quote_share = rng.uniform(0.01, 0.15)
    bookmark_share = rng.uniform(0.02, 0.12)

    def given(value: Optional[str]) -> Optional[int]:
        return None if value in (None, "random") else parse_count(value)

    likes_n = given(stats.likes)
    if likes_n is None:
        likes_n = drawn_likes
    retweets_n = given(stats.retweets)
    if retweets_n is None:
        retweets_n = max(1, int(likes_n * retweet_share))
    quotes_n = given(stats.quote_tweets)
    if quotes_n is None:
        quotes_n = max(1, int(retweets_n * quote_share))
    out = {
        "retweets": stats.retweets if stats.retweets != "random" else format_count(retweets_n),
        "quote_tweets": stats.quote_tweets if stats.quote_tweets != "random" else format_count(quotes_n),
        "likes": stats.likes if stats.likes != "random" else format_count(likes_n),
        "bookmarks": None,
    }
    if stats.bookmarks is not None:
        out["bookmarks"] = (stats.bookmarks if stats.bookmarks != "random"
                            else format_count(max(1, int(likes_n * bookmark_share))))
    return out


def resolve_date(date: DateLine, seed: Any, today: Optional[datetime.date] = None) -> str:
    if date.text.strip().lower() != "auto":
        return date.text
    rng = rng_for("date", seed)
    day = today or datetime.date.today()
    hour, minute = rng.randint(1, 12), rng.randint(0, 59)
    meridiem = rng.choice(("AM", "PM"))
    return f"{hour}:{minute:02d} {meridiem} · {MONTHS[day.month - 1]} {day.day}, {day.year} · Twitter for iPhone"


_MARKER_RE = re.compile(r"\*\*(.+?)\*\*", re.S)


def headline_words(headline: Headline, text: str) -> list[dict]:
    """The headline as uppercase words, each tagged "first" (the highlighted
    part) or "rest", then the emoji suffix as its own glued word."""
    text = " ".join(str(text or "").split())
    marked = _MARKER_RE.search(text) is not None
    words: list[dict] = []
    if headline.highlight != "none" and marked:
        for i, chunk in enumerate(_MARKER_RE.split(text)):
            for word in chunk.split():
                words.append({"text": word.upper(), "part": "first" if i % 2 else "rest"})
    else:
        plain = text.replace("**", " ").split()
        count = len(plain)
        first = round(count * headline.highlight_ratio) if headline.highlight == "auto" else 0
        first = min(max(first, 1 if headline.highlight == "auto" and count > 1 else 0), count)
        words = [{"text": w.upper(), "part": "first" if i < first else "rest"} for i, w in enumerate(plain)]
    if headline.emoji and words:
        words.append({"text": headline.emoji, "part": "rest", "glue": True})
    return words
