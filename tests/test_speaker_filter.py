"""Game-character lines are dropped from captions by the model's speaker
stretches; the model's answer is cleaned first and never raises."""
import pytest

from silentshorts.selection.speaker_filter import SPEAKERS, drop_speakers, parse_segments, prompt_rule


def _words():
    # A cutscene line (2.0-4.0 s) between the streamer's words; "what" at 5 s has no segment.
    rows = [(" let's", 0.0, 0.4), (" go", 0.4, 0.8), (" You", 2.1, 2.4), (" fool", 2.4, 2.9),
            (" bro", 4.2, 4.5), (" what", 5.0, 5.3)]
    return [{"word": t, "start": s, "end": e} for t, s, e in rows]


SEGMENTS = [{"start": 0.0, "end": 2.0, "speaker": "me"},
            {"start": 2.0, "end": 4.0, "speaker": "game_character"},
            {"start": 4.0, "end": 4.8, "speaker": "friend"}]


def test_drops_words_inside_game_character_stretches():
    words = _words()
    out = drop_speakers(words, SEGMENTS)
    assert [id(w) for w in out] == [id(words[i]) for i in (0, 1, 4, 5)]  # same dicts, uncovered kept
    assert words == _words()


def test_word_belongs_where_its_midpoint_is():
    words = [{"word": "a", "start": 3.6, "end": 4.2}, {"word": "b", "start": 3.8, "end": 4.4}]
    assert [w["word"] for w in drop_speakers(words, SEGMENTS)] == ["b"]


def test_any_dropped_stretch_wins_over_an_overlapping_kept_one():
    segments = [{"start": 1.0, "end": 5.0, "speaker": "me"},
                {"start": 2.0, "end": 3.0, "speaker": "game_character"}]
    words = [{"word": "x", "start": 2.2, "end": 2.6}, {"word": "y", "start": 4.0, "end": 4.4}]
    assert [w["word"] for w in drop_speakers(words, segments)] == ["y"]


def test_drop_list_is_normalised_and_untimed_words_kept():
    words = _words() + [{"word": " ?"}]
    out = drop_speakers(words, SEGMENTS, drop=("Friend", "Game Character"))
    assert [w["word"] for w in out] == [" let's", " go", " what", " ?"]
    assert drop_speakers(words, SEGMENTS, drop=()) == words


def test_parse_segments_cleans_the_model_answer():
    raw = [
        {"start": "4", "end": 6.5, "speaker": " Game Character "},
        {"start": -1, "end": 2, "speaker": "ME"},
        {"start": 8, "end": 20, "speaker": "friend"},
        {"start": 3, "end": 3, "speaker": "me"},
        {"start": 5, "end": 2, "speaker": "me"},
        {"start": float("nan"), "end": 2, "speaker": "me"},
        {"start": 1, "end": float("inf"), "speaker": "me"},
        {"start": True, "end": 2, "speaker": "me"},
        {"start": None, "end": 2, "speaker": "me"},
        {"start": "1:05", "end": 70, "speaker": "me"},
        {"start": 1, "end": 2},
        "junk", None, 7,
    ]
    assert parse_segments(raw, duration=10) == [
        {"start": 0.0, "end": 2.0, "speaker": "me"},
        {"start": 4.0, "end": 6.5, "speaker": "game_character"},
        {"start": 8.0, "end": 10.0, "speaker": "friend"},
    ]
    assert parse_segments(raw)[-1] == {"start": 8.0, "end": 20.0, "speaker": "friend"}


@pytest.mark.parametrize("raw", [None, "[]", {"segments": []}, 42, []])
def test_parse_segments_without_a_list_is_empty(raw):
    assert parse_segments(raw) == []


def test_parsed_model_answer_drives_the_filter():
    raw = [{"start": 2, "end": 4, "speaker": "Game-Character"}, {"start": 0, "end": 2, "speaker": "me"}]
    assert [w["word"] for w in drop_speakers(_words(), parse_segments(raw))] == [" let's", " go", " bro", " what"]


def test_prompt_rule_is_one_line_naming_every_label():
    rule = prompt_rule()
    assert "\n" not in rule and all(f'"{label}"' in rule for label in SPEAKERS)
