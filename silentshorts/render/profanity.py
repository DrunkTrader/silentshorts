"""Star swear words in caption words: ``fuck,`` -> ``f***,``.

Per word, like ``hinglish.hinglish_words``: only the ``word`` text changes, never
``start``/``end``, so per-word ASS/SPLIT timing survives. A word is masked only
when the whole word, stripped of surrounding punctuation, is on the list
(case-insensitive), so "assistant" or "class" are never touched.
``PROFANITY_EXTRA=word,word`` adds words without a code change.

Romanised only: run it after ``hinglish.for_captions``; Devanagari is not matched.
"""
import os
import re

# Exact forms only, no stemming or substring match (the Scunthorpe problem).
# Left out on purpose: bc/mc ("MC" is everyday talk), saala/kutta (literal meanings), dick (a name).
WORDS = (
    # English
    "fuck", "fucks", "fucking", "fuckin", "fucked", "fucker", "fuckers",
    "motherfucker", "motherfuckers", "motherfucking", "shit", "shits", "shitty", "bullshit",
    "bitch", "bitches", "ass", "asshole", "assholes", "cunt", "cunts", "bastard", "bastards",
    "pussy", "whore", "slut", "dickhead", "nigger", "nigga", "niggas", "faggot", "fag", "retard",
    # Hindi / Hinglish, romanised
    "chutiya", "chutiye", "chutiyapa", "madarchod", "maderchod", "behenchod", "bhenchod",
    "bhanchod", "bhosdike", "bhosadike", "bhosdi", "bhosda", "bsdk", "gaandu", "gandu", "gaand",
    "lauda", "laude", "lavda", "lavde", "lund", "randi", "harami", "haramkhor",
)

_SPLIT = re.compile(r"^(\W*)(.*?)(\W*)$", re.S)


def _blocked(extra):
    env = os.environ.get("PROFANITY_EXTRA", "").split(",")  # read per call, so config needs no restart
    return {w.strip().lower() for w in (*WORDS, *extra, *env) if w.strip()}


def _mask(text, blocked):
    if not isinstance(text, str):
        return text
    lead, core, tail = _SPLIT.match(text).groups()
    if core.lower() not in blocked:
        return text
    return f"{lead}{core[0]}{'*' * (len(core) - 1)}{tail}"


def mask_words(words, extra=()):
    """Copy of a word list ({word, start, end}) with swear words starred (first
    letter kept) and every timing untouched. Entries without a word pass through."""
    blocked = _blocked(extra)
    return [{**w, "word": _mask(w["word"], blocked)} if isinstance(w, dict) and "word" in w else w
            for w in words or ()]


def mask_transcript(transcript):
    """The transcript with swear words starred in the words and the segment text (timings untouched)."""
    segments = []
    for seg in transcript.get("segments") or []:
        words = mask_words(seg.get("words") or [])
        text = " ".join((w.get("word") or "").strip() for w in words) if words else seg.get("text")
        segments.append({**seg, "words": words, "text": text})
    return {**transcript, "segments": segments}
