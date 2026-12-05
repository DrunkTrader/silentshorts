"""Pin the game name a user gave ("GTA 6") in the generated copy.

``prompt_rule`` tells the model the name; ``fix_title`` repairs a title where it
still guessed a sibling entry of the same franchise from the picture ("GTA V"
in a GTA 6 stream). Games outside ``FRANCHISES`` rely on the prompt rule alone.
"""
import re

_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9}
# Lone I and X are left out: "Playing GTA I found..." and "GTA x Minecraft" are not entries.
_SMALL = "[1-9]|" + "|".join(_ROMAN)

# (franchise aliases, entry numbers); numbers are bounded so "GTA 2024" or "GTA 4K" is no entry.
FRANCHISES = (
    (r"gta|grand\s+theft\s+auto", _SMALL),
    (r"rdr|red\s+dead(?:\s+redemption)?", _SMALL),
    (r"fifa|ea\s+(?:sports\s+)?fc", r"\d{2}"),
)
_PATTERNS = [re.compile(rf"\b(?:{names})\s*({nums})\b", re.I) for names, nums in FRANCHISES]


def _clean(game):
    return " ".join(str(game or "").split())[:80]


def _num(text):
    return _ROMAN.get(text.lower()) or int(text)


def _entry(game):
    """(franchise index, entry number) when ``game`` is a numbered entry we know."""
    for i, pattern in enumerate(_PATTERNS):
        m = pattern.fullmatch(game)
        if m:
            return i, _num(m.group(1))
    return None


def prompt_rule(game):
    """One prompt line pinning the game name; "" when no game was given."""
    game = _clean(game)
    if not game:
        return ""
    return (f'The game in this video is "{game}". Whenever a title, hook or description names the game, '
            f'write exactly "{game}". Never guess the game or its number from the picture.')


def fix_title(title, game):
    """``title`` with every entry of the pinned game's franchise written as ``game``
    ("GTA V" -> "GTA 6"). Titles naming no entry of that franchise come back as they were."""
    game = _clean(game)
    pinned = _entry(game) if game and isinstance(title, str) else None
    if not pinned:
        return title
    pattern = _PATTERNS[pinned[0]]
    nums = {_num(m.group(1)) for m in pattern.finditer(title)}
    if len(nums) > 1:
        return title  # two different entries: a deliberate comparison, not a guess
    return pattern.sub(lambda m: game, title)
