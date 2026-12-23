"""Tweet Card template: a black "tweet" card over the blurred clip, the clip
playing in a window inside it.
Every position comes from ``boxes``; the Remotion ``TweetCard`` composition
draws the card chrome from them and this module composites the clip behind the
window.
"""
from __future__ import annotations
import base64
import contextlib
import io
import json
import math
import mimetypes
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from dataclasses import asdict, dataclass
from typing import Callable, Iterator, Optional
from silentshorts.layouts import layout_ranges
from silentshorts.layouts import tweet_card_config as cfgmod
from silentshorts.layouts import tweet_card_fonts as fonts
from silentshorts.layouts.tweet_card_config import SKULL, ConfigError, TweetCardConfig
from silentshorts.paths import PROJECT_ROOT
from silentshorts.render.ffmpeg_utils import METADATA_SCRUB, blurred_backdrop, video_encode_args
FRAME_W, FRAME_H = 1080, 1920
LAYOUT_NAME = "tweet_card"
HEADLINE_MAX = 90
AVATAR_MAX_BYTES = 2_000_000
AVATAR_TYPES = ("image/png", "image/jpeg", "image/webp")
AVATAR_UPLOAD_MAX_BYTES = 5_000_000
AVATAR_UPLOAD_MAX_PX = 2048
AVATAR_OUT_PX = 400
ASS_PLAY_RES_Y = 288
ASS_PLAY_RES_X = 162
CAPTION_BASE_UNITS = 7
ASS_SIZE_FACTOR = 0.85
CAPTION_FLOOR = 3
CAPTION_INSET_PX = 16
HEADER_H = 112
HEADLINE_Y, HEADLINE_H, HEADLINE_INSET = 124, 112, 28
WINDOW_TOP, WINDOW_INSET, WINDOW_H = 242, 14, 570
ROW_INSET = 22
ROW_HEIGHTS = {"footer_line": 42, "date_line": 56, "stats_row": 92, "icon_row": 104}
DIVIDER_H = 2
BARE_PAD = 20
AVATAR_SIZE, AVATAR_X, AVATAR_Y = 88, 22, 12
NAME_ROW_Y, NAME_ROW_H, HANDLE_Y, HANDLE_H, NAME_GAP = 24, 40, 64, 38, 22
MENU_W, MENU_H, MENU_Y = 36, 12, 32
WATERMARK_H, WATERMARK_EDGE, WATERMARK_TOP, WATERMARK_BOTTOM = 36, 22, 0.04, 0.22
WATERMARK_CHAR_PX = 15
def enabled() -> bool:
    return os.environ.get("TWEET_CARD", "").strip() == "1"
@dataclass(frozen=True)
class Box:
    x: int
    y: int
    w: int
    h: int
    @property
    def right(self) -> int:
        return self.x + self.w
    @property
    def bottom(self) -> int:
        return self.y + self.h
def caption_units(cfg: TweetCardConfig) -> int:
    return max(CAPTION_FLOOR, round(CAPTION_BASE_UNITS * cfg.captions.size_scale))
def _tail_rows(cfg: TweetCardConfig) -> list[list[str]]:
    groups = [
        [n for n, on in (("footer_line", cfg.footer.enabled), ("date_line", cfg.date.enabled)) if on],
        ["stats_row"] if cfg.stats.enabled else [],
        ["icon_row"] if cfg.icons.enabled else [],
    ]
    return [g for g in groups if g]
def boxes(cfg: TweetCardConfig) -> dict[str, Box]:
    """The box model: every named box of the card, in frame pixels, computed
    from the config. Renderer, caption margin and ffmpeg overlay read this."""
    margin = cfg.card.margin
    card_w = FRAME_W - 2 * margin
    win_w = (cfg.window.width or card_w - 2 * WINDOW_INSET) // 2 * 2
    win_h = (cfg.window.height or WINDOW_H) // 2 * 2
    if win_w > card_w - 2 * 4:
        raise ConfigError("window.width: wider than the card")
    groups = _tail_rows(cfg)
    flat = [n for g in groups for n in g]
    tail = sum(ROW_HEIGHTS[n] for n in flat) + DIVIDER_H * max(len(groups) - 1, 0)
    tail += 0 if cfg.icons.enabled else (BARE_PAD if flat else WINDOW_INSET)
    card_h = WINDOW_TOP + win_h + tail
    card_h += -card_h % 4
    card_x, card_y = margin, (FRAME_H - card_h) // 2 + cfg.card.y_offset
    out: dict[str, Box] = {"card": Box(card_x, card_y, card_w, card_h)}
    win_x = (cfg.window.x if cfg.window.x is not None else card_x + (card_w - win_w) // 2) // 2 * 2
    win_y = (cfg.window.y if cfg.window.y is not None else card_y + WINDOW_TOP) // 2 * 2
    win = out["window"] = Box(win_x, win_y, win_w, win_h)
    out["header"] = Box(card_x, card_y, card_w, HEADER_H)
    out["avatar"] = Box(card_x + AVATAR_X, card_y + AVATAR_Y, AVATAR_SIZE, AVATAR_SIZE)
    text_x = out["avatar"].right + NAME_GAP
    text_right = card_x + card_w - AVATAR_X
    if cfg.profile.show_menu_dots:
        out["menu_dots"] = Box(text_right - MENU_W, card_y + MENU_Y, MENU_W, MENU_H)
        text_right = out["menu_dots"].x - 12
    out["name_row"] = Box(text_x, card_y + NAME_ROW_Y, text_right - text_x, NAME_ROW_H)
    out["handle"] = Box(text_x, card_y + HANDLE_Y, text_right - text_x, HANDLE_H)
    out["headline"] = Box(card_x + HEADLINE_INSET, card_y + HEADLINE_Y, card_w - 2 * HEADLINE_INSET, HEADLINE_H)
    y = win.bottom
    for gi, group in enumerate(groups):
        for name in group:
            out[name] = Box(card_x + ROW_INSET, y, card_w - 2 * ROW_INSET, ROW_HEIGHTS[name])
            y += ROW_HEIGHTS[name]
        if gi < len(groups) - 1:
            out[f"divider{gi + 1}"] = Box(card_x + ROW_INSET, y, card_w - 2 * ROW_INSET, DIVIDER_H)
            y += DIVIDER_H
    cell = round(caption_units(cfg) * FRAME_H / ASS_PLAY_RES_Y)
    cap_bottom = win.bottom - round(cfg.captions.position * win_h)
    out["captions_area"] = Box(win.x + CAPTION_INSET_PX, cap_bottom - cell, win_w - 2 * CAPTION_INSET_PX, cell)
    out["watermark"] = _watermark_box(cfg, win, out["captions_area"])
    _check(out)
    return out
def _watermark_box(cfg: TweetCardConfig, win: Box, captions: Box) -> Box:
    text = cfg.window.watermark_text if cfg.window.watermark_text is not None else cfg.profile.handle
    w = min(max(len(text), 1) * WATERMARK_CHAR_PX, win.w - 2 * WATERMARK_EDGE)
    pos = cfg.window.watermark_position
    x = win.x + WATERMARK_EDGE if pos.endswith("left") else win.right - WATERMARK_EDGE - w
    if pos.startswith("top"):
        y = win.y + round(WATERMARK_TOP * win.h)
    else:
        y = min(win.bottom - round(WATERMARK_BOTTOM * win.h), captions.y - 8) - WATERMARK_H
    return Box(x, y, w, WATERMARK_H)
def _overlap(a: Box, b: Box) -> bool:
    return a.x < b.right and b.x < a.right and a.y < b.bottom and b.y < a.bottom
def _inside(inner: Box, outer: Box) -> bool:
    return inner.x >= outer.x and inner.y >= outer.y and inner.right <= outer.right and inner.bottom <= outer.bottom
HEADER_CHILDREN = ("avatar", "name_row", "handle", "menu_dots")
WINDOW_CHILDREN = ("watermark", "captions_area")
def _check(out: dict[str, Box]) -> None:
    card, win = out["card"], out["window"]
    if card.y < 0 or card.bottom > FRAME_H:
        raise ConfigError("card: does not fit the 1080x1920 frame")
    nested = set(HEADER_CHILDREN) | set(WINDOW_CHILDREN)
    top = [n for n in out if n != "card" and n not in nested]
    for i, a in enumerate(top):
        if not _inside(out[a], card):
            raise ConfigError(f"layout: the {a} box leaves the card")
        for b in top[i + 1:]:
            if _overlap(out[a], out[b]):
                raise ConfigError(f"layout: the {a} and {b} boxes overlap")
    for group, parent in ((HEADER_CHILDREN, out["header"]), (WINDOW_CHILDREN, win)):
        present = [n for n in group if n in out]
        for i, a in enumerate(present):
            if not _inside(out[a], parent):
                raise ConfigError(f"layout: the {a} box leaves its container")
            for b in present[i + 1:]:
                if _overlap(out[a], out[b]):
                    raise ConfigError(f"layout: the {a} and {b} boxes overlap")
def caption_margin_v(cfg: Optional[TweetCardConfig] = None) -> int:
    """Bottom margin, in ASS PlayRes units, that seats the captions in the
    card's captions area."""
    area = boxes(cfg or TweetCardConfig())["captions_area"]
    return round((FRAME_H - area.bottom) * ASS_PLAY_RES_Y / FRAME_H)
def caption_kwargs(cfg: TweetCardConfig) -> dict:
    """generate_ass arguments for a card clip's captions."""
    units = caption_units(cfg)
    cap = cfg.captions
    return {
        "fontsize": math.ceil(units / ASS_SIZE_FACTOR), "font_floor": CAPTION_FLOOR,
        "font_color": cap.fill_color, "highlight_color": cap.fill_color, "effect": "none",
        "border_color": cap.outline_color, "border_width": cap.outline_width,
        "uppercase": cap.uppercase, "max_words": cap.words_per_chunk, "max_chars": 200,
        "margin_v": caption_margin_v(cfg), "bold": False, "play_res_x": ASS_PLAY_RES_X,
    }
@contextlib.contextmanager
def caption_fonts(cfg: TweetCardConfig) -> Iterator[tuple[str, Optional[str]]]:
    """(font name for libass, fontsdir override or None). A font file is
    staged in a temp dir beside the bundled fonts for the duration."""
    font = fonts.resolve("caption", cfg.captions.font)
    if not font.file:
        yield font.ass_family, None
        return
    tmp = tempfile.mkdtemp(prefix="tcfonts_")
    try:
        bundled = os.path.join(PROJECT_ROOT, "fonts")
        for name in os.listdir(bundled):
            if name.lower().endswith((".ttf", ".otf")):
                shutil.copy(os.path.join(bundled, name), tmp)
        shutil.copy(font.file, os.path.join(tmp, "custom" + os.path.splitext(font.file)[1].lower()))
        yield font.ass_family, tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
def config_for(ranges) -> Optional[TweetCardConfig]:
    """The card config for a clip whose layout ranges say it carries the card,
    else None (its captions keep their usual look and place)."""
    if not is_card(ranges):
        return None
    card = recorded_card(ranges)
    return card.config if card else load_config()


def is_card(ranges) -> bool:
    return any(r["layout"] == LAYOUT_NAME for r in layout_ranges.normalise(ranges))


def recorded_card(ranges, avatar_dir: Optional[str] = None) -> Optional[Card]:
    """The card a clip was rendered with, from its layout ranges, or None (no
    card, or a clip from before cards were recorded)."""
    for r in layout_ranges.normalise(ranges):
        if r["layout"] == LAYOUT_NAME and "card" in r:
            try:
                config = cfgmod.parse(r["card"].get("config"))
                boxes(config)
            except ConfigError as e:
                print(f"[tweet-card] recorded card ignored: {e}")
                return None
            return build_card(config, lambda: "", str(r["card"].get("seed") or ""), avatar_dir)
    return None
def margin_for(ranges) -> Optional[int]:
    config = config_for(ranges)
    return None if config is None else caption_margin_v(config)
def load_config() -> TweetCardConfig:
    config = cfgmod.load()
    boxes(config)
    return config
@dataclass(frozen=True)
class Card:
    """One clip's card: the config, the headline text and the seed that makes
    its random numbers repeatable."""
    config: TweetCardConfig
    headline: str
    seed: str
    avatar_dir: Optional[str] = None
    def boxes(self) -> dict[str, Box]:
        return boxes(self.config)

    def record(self, today=None) -> dict:
        """What draws this same card again: the settings with the written
        headline and date filled in, and the seed of its random numbers."""
        config = self.config.model_dump(mode="json", exclude_defaults=True)
        if self.headline:
            config.setdefault("headline", {})["text"] = self.headline
        if self.config.date.enabled:
            config["date"]["text"] = cfgmod.resolve_date(self.config.date, self.seed, today)
        return {"config": config, "seed": self.seed}
    def avatar_file(self) -> Optional[str]:
        avatar = self.config.profile.avatar
        if avatar and cfgmod.AVATAR_ID_RE.match(avatar):
            return os.path.join(self.avatar_dir, f"{avatar}.png") if self.avatar_dir else None
        return avatar
    def avatar_data_uri(self) -> Optional[str]:
        path = self.avatar_file()
        if not path or not os.path.isfile(path):
            return None
        mime = mimetypes.guess_type(path)[0]
        if mime not in AVATAR_TYPES or os.path.getsize(path) > AVATAR_MAX_BYTES:
            return None
        with open(path, "rb") as f:
            return f"data:{mime};base64,{base64.b64encode(f.read()).decode()}"
    def props(self, today=None) -> dict:
        cfg = self.config
        resolved = {
            "profile": fonts.resolve("ui", cfg.profile.font), "headline": fonts.resolve("headline", cfg.headline.font),
            "footer": fonts.resolve("footer", cfg.footer.font), "date": fonts.resolve("ui", cfg.date.font),
            "stats": fonts.resolve("ui", cfg.stats.font),
        }
        faces = {f.family: {"family": f.family, "src": f.src, "weight": f.weight}
                 for f in resolved.values() if f.src}
        stats = cfgmod.resolve_stats(cfg.stats, self.seed)
        items = [(stats[k], getattr(cfg.stats, f"{k}_label")) for k in ("retweets", "quote_tweets", "likes")]
        if stats["bookmarks"] is not None:
            items.append((stats["bookmarks"], cfg.stats.bookmarks_label))
        text = cfg.headline.text if cfg.headline.text.lower() != "auto" else self.headline
        words = cfgmod.headline_words(cfg.headline, text)
        watermark = cfg.window.watermark_text if cfg.window.watermark_text is not None else cfg.profile.handle
        c = cfg.colors
        return {
            "boxes": {name: asdict(box) for name, box in self.boxes().items()},
            "fontFaces": list(faces.values()),
            "colors": {"background": c.background, "text": c.text, "secondary": c.secondary, "divider": c.divider},
            "windowRadius": cfg.window.corner_radius,
            "profile": {"name": cfg.profile.name, "handle": cfg.profile.handle, "avatar": self.avatar_data_uri(),
                        "showBadge": cfg.profile.show_badge, "badgeColor": cfg.profile.badge_color,
                        "font": resolved["profile"].family},
            "headline": {"words": words, "firstColor": cfg.headline.highlight_color,
                         "restColor": cfg.headline.text_color, "font": resolved["headline"].family,
                         "size": cfg.headline.size},
            "footer": {"text": cfg.footer.text, "font": resolved["footer"].family, "size": cfg.footer.size,
                       "color": cfg.footer.color or c.text},
            "date": {"text": cfgmod.resolve_date(cfg.date, self.seed, today), "font": resolved["date"].family},
            "stats": {"items": [{"value": v, "label": l} for v, l in items], "font": resolved["stats"].family},
            "watermark": {"enabled": cfg.window.watermark and bool(watermark), "text": watermark,
                          "position": cfg.window.watermark_position, "opacity": cfg.window.watermark_opacity,
                          "font": resolved["profile"].family},
        }
def build_card(config: TweetCardConfig, auto_headline: Callable[[], str], seed: str,
               avatar_dir: Optional[str] = None) -> Card:
    """The headline is only asked of the LLM when the config says "auto"."""
    text = auto_headline() if config.headline.text.strip().lower() == "auto" else config.headline.text
    return Card(config, text, seed, avatar_dir or os.environ.get(cfgmod.ENV_AVATAR_DIR) or None)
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


def clamp_headline(text: str, emoji: str = SKULL) -> str:
    """One line of at most HEADLINE_MAX characters ending in ``emoji``."""
    text = " ".join(str(text or "").replace(emoji or SKULL, "").split()).strip(" .!?,;:-")
    room = HEADLINE_MAX - len(emoji) - (1 if emoji else 0)
    if len(text) > room:
        text = text[:room].rsplit(" ", 1)[0].rstrip(" .,;:-") or text[:room]
    if not text:
        return ""
    return f"{text} {emoji}" if emoji else text


BACKDROP_SIGMA = 60
STILL_TIMEOUT_SECONDS = 240
ENCODE_TIMEOUT_SECONDS = 1800
_still_lock = threading.Lock()
class RemotionUnavailable(RuntimeError):
    """Remotion, its node modules or Chrome are not usable on this host."""
class RenderBusy(RuntimeError):
    """Another still is being rendered."""
def render_card_png(props: dict, out_png: str, wait: bool = True, timeout: int = STILL_TIMEOUT_SECONDS) -> None:
    """One transparent 1080x1920 PNG of the card via ``remotion still``. The
    bundle is cached between calls, but concurrent calls would each re-bundle,
    so they are serialised (``wait=False`` raises RenderBusy instead of
    queueing). A timed-out render takes its whole process group with it."""
    remotion_dir = os.path.join(PROJECT_ROOT, "remotion")
    if not _still_lock.acquire(blocking=wait):
        raise RenderBusy("a card render is already running")
    try:
        npx = shutil.which("npx")
        if not npx or not os.path.isdir(os.path.join(remotion_dir, "node_modules")):
            raise RemotionUnavailable("remotion dependencies are not installed")
        with tempfile.TemporaryDirectory() as tmp:
            props_path = os.path.join(tmp, "props.json")
            with open(props_path, "w", encoding="utf-8") as f:
                json.dump(props, f)
            cmd = [npx, "remotion", "still", "src/index.ts", "TweetCard", out_png,
                   "--image-format=png", f"--props={props_path}"]
            browser = os.environ.get("REMOTION_BROWSER_EXECUTABLE", "").strip()
            if browser:
                cmd.append(f"--browser-executable={browser}")
            proc = subprocess.Popen(cmd, cwd=remotion_dir, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)
            try:
                _out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                raise
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, cmd, stderr=err)
    finally:
        _still_lock.release()
    if not os.path.isfile(out_png):
        raise RuntimeError("remotion produced no card image")
def _duration(path: str) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path], timeout=60)
    return float(out.decode().strip())
def filtergraph(window: Optional[Box] = None) -> str:
    w = window or boxes(TweetCardConfig())["window"]
    return (
        f"[0:v]split=2[bgsrc][fgsrc];"
        f"[bgsrc]{blurred_backdrop(FRAME_W, FRAME_H, BACKDROP_SIGMA)}[bg];"
        f"[fgsrc]scale={w.w}:{w.h}:force_original_aspect_ratio=increase,"
        f"crop={w.w}:{w.h}[fg];"
        f"[bg][fg]overlay={w.x}:{w.y}[mid];"
        f"[mid][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
    )
def render(input_video: str, output_video: str, card: Card) -> bool:
    """Blurred cover-fill background, the clip in the window (scaled to cover,
    centre-cropped), the card on top, in one ffmpeg pass. Raises on failure;
    the caller falls back."""
    fd, card_png = tempfile.mkstemp(suffix=".png", prefix="tweetcard_")
    os.close(fd)
    try:
        render_card_png(card.props(), card_png)
        if os.path.exists(output_video):
            os.remove(output_video)
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", input_video, "-i", card_png,
               "-filter_complex", filtergraph(card.boxes()["window"]), "-map", "[v]", "-map", "0:a?",
               *video_encode_args(), "-c:a", "copy", *METADATA_SCRUB,
               "-movflags", "+faststart", output_video]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=ENCODE_TIMEOUT_SECONDS)
        layout_ranges.write(output_video, [
            (0.0, _duration(output_video), LAYOUT_NAME, None, None, card.record())])
    finally:
        if os.path.exists(card_png):
            os.remove(card_png)
    return True
PREVIEW_TIMEOUT_SECONDS = 90
def _placeholder(width: int, height: int):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(height - 1, 1)
        draw.line([(0, y), (width, y)], fill=(round(40 + 110 * t), round(70 + 40 * t), round(150 - 40 * t)))
    draw.ellipse([width * 0.55, height * 0.12, width * 0.9, height * 0.62], fill=(250, 200, 90))
    draw.polygon([(0, height), (width * 0.35, height * 0.55), (width * 0.7, height)], fill=(30, 50, 90))
    return img
def render_preview(card: Card, out_png: str, timeout: int = PREVIEW_TIMEOUT_SECONDS) -> None:
    """The card over a placeholder frame, as one PNG, without waiting for the
    renderer (RenderBusy when it is in use)."""
    from PIL import Image, ImageFilter
    win = card.boxes()["window"]
    fd, card_png = tempfile.mkstemp(suffix=".png", prefix="tweetcard_")
    os.close(fd)
    try:
        render_card_png(card.props(), card_png, wait=False, timeout=timeout)
        scene = _placeholder(win.w, win.h)
        backdrop = scene.resize((FRAME_W, FRAME_H)).filter(ImageFilter.GaussianBlur(40))
        backdrop.paste(scene, (win.x, win.y))
        with Image.open(card_png) as overlay:
            backdrop.paste(overlay.convert("RGBA"), (0, 0), overlay.convert("RGBA"))
        backdrop.save(out_png, "PNG")
    finally:
        if os.path.exists(card_png):
            os.remove(card_png)
class AvatarRejected(ValueError):
    """The uploaded avatar is not an acceptable image; the message says why."""
def normalise_avatar(data: bytes) -> bytes:
    """A square-cropped PNG of an uploaded avatar. The format comes from the
    image itself, not from the name or content type, and the pixel size is
    checked before any pixel is decoded."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    if len(data) > AVATAR_UPLOAD_MAX_BYTES:
        raise AvatarRejected("The image is larger than 5 MB.")
    try:
        img = Image.open(io.BytesIO(data))
        if img.format not in ("PNG", "JPEG", "WEBP"):
            raise AvatarRejected("Upload a PNG, JPEG or WebP image.")
        if max(img.size) > AVATAR_UPLOAD_MAX_PX:
            raise AvatarRejected("The image is larger than 2048 px.")
        img.load()
    except AvatarRejected:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError, ValueError):
        raise AvatarRejected("That file is not a readable image.") from None
    img = ImageOps.exif_transpose(img).convert("RGBA")
    side = min(img.size)
    left, top = (img.width - side) // 2, (img.height - side) // 2
    img = img.crop((left, top, left + side, top + side)).resize((AVATAR_OUT_PX, AVATAR_OUT_PX), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()
