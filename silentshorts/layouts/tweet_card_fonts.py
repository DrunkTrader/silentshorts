"""Font roles: each text role of the card has a bundled default, and a config
Font can swap it for a system family name or a font file."""
from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass
from typing import Optional

from silentshorts.layouts.tweet_card_config import Font

ROLES = ("headline", "caption", "ui", "footer")


@dataclass(frozen=True)
class Bundled:
    family: str
    file: str
    weight: str


BUNDLED = {
    "headline": Bundled("Archivo Black", "ArchivoBlack-Regular.ttf", "400"),
    "caption": Bundled("Archivo Black", "ArchivoBlack-Regular.ttf", "400"),
    "ui": Bundled("Figtree", "Figtree-Variable.ttf", "300 900"),
    "footer": Bundled("Liberation Serif", "LiberationSerif-Regular.ttf", "400"),
}
BY_FAMILY = {b.family.lower(): b for b in BUNDLED.values()}
FAMILIES = tuple(dict.fromkeys(b.family for b in BUNDLED.values()))
# The config section each font belongs to -> the role whose bundled font it falls back to.
SECTION_ROLE = {"profile": "ui", "headline": "headline", "stats": "ui", "date": "ui",
                "footer": "footer", "captions": "caption"}


def default_family(section: str) -> str:
    return BUNDLED[SECTION_ROLE[section]].family
FONT_MIME = {".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff", ".woff2": "font/woff2"}


@dataclass(frozen=True)
class ResolvedFont:
    family: str
    src: Optional[str]
    weight: str
    ass_family: str
    file: Optional[str] = None


def _file_family(path: str) -> str:
    from PIL import ImageFont
    return ImageFont.truetype(path, 12).getname()[0]


def resolve(role: str, font: Font) -> ResolvedFont:
    if font.font_path:
        with open(font.font_path, "rb") as f:
            raw = f.read()
        mime = FONT_MIME[os.path.splitext(font.font_path)[1].lower()]
        family = f"TCFont-{role}-{hashlib.sha256(raw).hexdigest()[:8]}"
        src = f"data:{mime};base64,{base64.b64encode(raw).decode()}"
        return ResolvedFont(family, src, "100 900", _file_family(font.font_path), font.font_path)
    bundled = BY_FAMILY.get((font.family or "").lower()) or (None if font.family else BUNDLED[role])
    if bundled:
        return ResolvedFont(bundled.family, f"fonts/{bundled.file}", bundled.weight, bundled.family)
    return ResolvedFont(font.family, None, "400", font.family)
