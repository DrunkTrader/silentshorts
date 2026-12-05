"""Swear words starred per caption word: whole-word matches only, and the word
timings never move (per-word ASS/SPLIT captions depend on them)."""
import pytest

from silentshorts.render.profanity import mask_words


def _w(*texts):
    return [{"word": t, "start": i * 0.5, "end": i * 0.5 + 0.4} for i, t in enumerate(texts)]


def _text(words):
    return [w["word"] for w in words]


def test_masks_keep_first_letter_case_and_punctuation():
    out = mask_words(_w(" FUCK,", " shit", " fuckin'", " Chutiya!", " bhenchod", "(ass)"))
    assert _text(out) == [" F***,", " s***", " f*****'", " C******!", " b*******", "(a**)"]


def test_timings_kept_and_input_untouched():
    words = _w(" what", " the", " fucking", " hell")
    out = mask_words(words)
    assert _text(out) == [" what", " the", " f******", " hell"]
    assert [(w["start"], w["end"]) for w in out] == [(w["start"], w["end"]) for w in words]
    assert words[2]["word"] == " fucking"


@pytest.mark.parametrize("word", [
    "assistant", "class", "passed", " Scunthorpe", "grandiose", "Lundgren", "fagioli",
    "hello", "cocktail", "MC", "saala",
])
def test_no_substring_or_ambiguous_matches(word):
    assert _text(mask_words(_w(word))) == [word]


def test_odd_input_never_raises():
    assert mask_words(None) == [] and mask_words([]) == []
    odd = [{"word": None, "start": 0, "end": 1}, {"word": "", "start": 1, "end": 2},
           {"word": "...", "start": 2, "end": 3}, {"start": 3, "end": 4}, "stray"]
    assert mask_words(odd) == odd


def test_extra_words_and_env(monkeypatch):
    monkeypatch.delenv("PROFANITY_EXTRA", raising=False)
    assert _text(mask_words(_w("noob", "frick"), extra=("Frick ",))) == ["noob", "f****"]
    monkeypatch.setenv("PROFANITY_EXTRA", " Noob , ,camper")
    assert _text(mask_words(_w("NOOB!", "camper", "noobs"))) == ["N***!", "c*****", "noobs"]
