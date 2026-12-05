"""Drop caption words spoken by game characters (cutscenes, NPC lines).

Gemini labels who speaks each stretch; ``parse_segments`` turns its answer into
clean rows and ``drop_speakers`` removes the words inside the dropped stretches.
Times are seconds on the video the model was shown: the caller puts words and
segments on the same timebase.
"""
import math

SPEAKERS = ("me", "friend", "game_character")


def _label(value):
    return "_".join(str(value or "").lower().replace("-", " ").split())


def _seconds(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def prompt_rule():
    """One prompt line asking the model for the labelled speaker stretches."""
    return ('Also return "speakers": a list of {"start": seconds, "end": seconds, "speaker": label} '
            "covering every stretch where someone talks, with times as numbers of seconds from the start "
            'of the video you are shown and label exactly one of "me" (the streamer), "friend" '
            '(another real person) or "game_character" (a voice from the game: cutscene, NPC, announcer).')


def parse_segments(raw, duration=None):
    """The model's speaker list as [{start, end, speaker}] sorted by time: malformed
    rows dropped, labels normalised, times clamped to [0, duration]. Never raises."""
    rows = []
    for row in raw if isinstance(raw, list) else ():
        if not isinstance(row, dict):
            continue
        start, end = _seconds(row.get("start")), _seconds(row.get("end"))
        speaker = _label(row.get("speaker"))
        if start is None or end is None or not speaker:
            continue
        start = max(0.0, start)
        if duration is not None:
            end = min(end, float(duration))
        if end > start:
            rows.append({"start": start, "end": end, "speaker": speaker})
    return sorted(rows, key=lambda r: (r["start"], r["end"]))


def _mid(word):
    start, end = _seconds(word.get("start")), _seconds(word.get("end"))
    return None if start is None or end is None else (start + end) / 2


def drop_speakers(words, segments, drop=("game_character",)):
    """The words (same dicts, untouched) whose midpoint lies in no segment of a
    dropped speaker. ``segments`` are ``parse_segments`` rows; uncovered or
    untimed words are kept."""
    drop = {_label(d) for d in drop}
    spans = [(s["start"], s["end"]) for s in segments if s["speaker"] in drop]
    return [w for w in words
            if (mid := _mid(w)) is None or not any(a <= mid < b for a, b in spans)]
