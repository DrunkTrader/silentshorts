"""Japanese text: written without spaces, in characters twice as wide as Latin ones."""
import re

FONT = "Noto Sans JP"   # fonts/NotoSansJP-Bold.otf, SIL OFL
_KANA = "\u3040-\u30ff"
_WIDE = _KANA + "\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef"
_HAS = re.compile(f"[{_KANA}\u4e00-\u9fff]")
_WIDE_RE = re.compile(f"[{_WIDE}]")
_HIRAGANA_END = re.compile("[\u3040-\u309f]$")
_NEW_PHRASE = re.compile("[^\u3040-\u309fー]")
_MARK_END = re.compile("[、。？！,.?!」』）]$")
_MARK = re.compile("[、。？！,.?!」』）]")
PHRASE_CHARS = 7


def has(text):
    return bool(_HAS.search(text or ""))


def width(text):
    """Length in Latin characters."""
    return len(text) + len(_WIDE_RE.findall(text))


def starts_with_mark(text):
    """Closing punctuation, which must not start a line."""
    return bool(_MARK.match(text))


def gap(before, after):
    """What goes between two caption words: nothing between two Japanese ones."""
    return "" if _WIDE_RE.match(before[-1:]) and _WIDE_RE.match(after[:1]) else " "


def join(texts):
    out = ""
    for t in texts:
        out += (gap(out, t) if out else "") + t
    return out


def phrases(units):
    """Characters timed one by one (``word``, ``start``, ``end``) as short phrases with a leading space each, the word
    unit of captions and cuts. A phrase ends at a pause, at punctuation and where hiragana (an ending or a particle)
    meets the next kanji, katakana or Latin word."""
    out = []
    for u in units:
        text = u["word"].strip()
        if not text:
            continue
        last = out[-1] if out else None
        limit = PHRASE_CHARS + (1 if _HIRAGANA_END.search(text) else 0)   # rather long than an ending on its own
        goes_on = (last and u["start"] - last["end"] < 0.3 and len(last["word"]) + len(text) <= limit + 1
                   and not _MARK_END.search(last["word"]) and not u["word"].startswith(" ")
                   and not (_HIRAGANA_END.search(last["word"]) and _NEW_PHRASE.match(text)))
        if goes_on or last and starts_with_mark(text):
            last["word"] += text
            last["end"] = u["end"]
        else:
            out.append({"word": " " + text, "start": u["start"], "end": u["end"]})
    return out
