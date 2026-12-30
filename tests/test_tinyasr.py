"""TinyASR: cutting the audio, its transcript, and when whisper takes over."""
import json
import os
import stat

import pytest

np = pytest.importorskip("numpy")
from silentshorts import doctor
from silentshorts.pipeline import tinyasr
from silentshorts.pipeline import transcribe_backends as tb
from silentshorts.render.subtitles import merge_continuation_words
from silentshorts.selection import clip_selection

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _w(text, start, end):
    return {"word": text, "start": start, "end": end}


# --- cutting ----------------------------------------------------------------

def test_cuts_cover_everything_and_fall_in_the_pauses():
    rng, sound = np.random.default_rng(1), []
    for _ in range(12):   # 4 s of noise, 0.5 s of silence
        sound += [rng.integers(-9000, 9000, 4 * tinyasr.RATE), np.zeros(tinyasr.RATE // 2)]
    samples = np.concatenate(sound).astype(np.int16)
    pieces = tinyasr.cuts(tinyasr.levels(samples), 8.0)
    assert pieces[0][0] == 0 and pieces[-1][1] == len(samples) // tinyasr.FRAME
    assert all(a[1] == b[0] for a, b in zip(pieces, pieces[1:]))
    assert all(0 < b - a <= 8.0 * 50 for a, b in pieces)
    for _, cut in pieces[:-1]:
        assert not samples[(cut - 1) * tinyasr.FRAME:(cut + 1) * tinyasr.FRAME].any()


@pytest.mark.parametrize("seconds", [0, 0.01, 3])
def test_short_audio_is_one_piece(seconds):
    samples = np.zeros(int(seconds * tinyasr.RATE), np.int16)
    assert tinyasr.cuts(tinyasr.levels(samples), 8.0) == [(0, len(samples) // tinyasr.FRAME)]


def test_a_file_without_sound_has_no_words(tmp_path):
    (tmp_path / "a.pcm").write_bytes(b"")
    assert tinyasr.words(str(tmp_path / "a.pcm"), "en") == []


# --- the recognizer, played by a script -------------------------------------

@pytest.fixture()
def recognizer(tmp_path, monkeypatch):
    """Set what the program answers: one list of words per piece, and its exit code."""
    if os.name == "nt":
        pytest.skip("the stand-in is a shell script")

    def play(pieces, code=0):
        (tmp_path / "answer").write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in pieces),
                                         encoding="utf-8")
        exe = tmp_path / "exe"
        exe.write_text(f"#!/bin/sh\ncat > {tmp_path}/asked\necho \"$@\" > {tmp_path}/args\ncat {tmp_path}/answer\nexit {code}\n")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setattr(tinyasr, "binary", lambda: str(exe))
        monkeypatch.setattr(tinyasr, "model", lambda name: name)
        audio = tmp_path / "a.pcm"
        np.zeros(20 * tinyasr.RATE, np.int16).tofile(audio)
        return str(audio)
    return play


def _heard(text, start, end, join=False):
    return {"w": text, "s": start, "e": end, "j": join}


def test_words_drop_the_full_stop_of_a_cut_but_keep_the_one_before_a_pause(recognizer):
    audio = recognizer([[_heard("LibreOffice", 0, 1), _heard("में.", 1, 2)], [_heard("एक", 2.1, 2.3), _heard("है.", 2.3, 3)],
                        [_heard("नया", 9, 10)]])
    assert [w["word"] for w in tinyasr.words(audio, "hi")] == [" LibreOffice", " में", " एक", " है.", " नया"]


def test_words_keep_question_marks_and_numbers(recognizer):
    audio = recognizer([[_heard("version", 0, 1), _heard("3.3.4.", 1, 2)], [_heard("why?", 2.1, 3)], [_heard("yes", 3.1, 4)]])
    assert [w["word"] for w in tinyasr.words(audio, "hi")] == [" version", " 3.3.4", " why?", " yes"]


def test_words_reports_progress_and_asks_for_short_pieces(recognizer, tmp_path):
    audio, seen = recognizer([[], [], [], [], [], []]), []
    tinyasr.words(audio, "ja", seen.append)
    asked = [tuple(map(int, line.split())) for line in (tmp_path / "asked").read_text().splitlines()]
    assert all(b - a <= 8 * tinyasr.RATE for a, b in asked) and asked[-1][1] == 20 * tinyasr.RATE
    assert seen == [b / tinyasr.RATE for _, b in asked][:6]
    assert (tmp_path / "args").read_text().split()[:3] == ["words", "ja.tzf", "silero_vad.onnx"]


def test_a_crash_is_not_a_transcript(recognizer):
    audio = recognizer([[_heard("half", 0, 1)]], code=134)
    with pytest.raises(tinyasr.Unavailable, match="134"):
        tinyasr.words(audio, "en")


def test_segments_are_sentences_in_the_transcript_contract():
    words = [_w(" So", 0, .2), _w(" it", .2, .4), _w(" works.", .4, 1), _w(" Then", 1.1, 1.4), _w(" later", 3, 3.5)]
    segs = tinyasr.segments(words)
    assert [s["text"] for s in segs] == ["So it works.", "Then", "later"]
    assert (segs[0]["start"], segs[0]["end"]) == (0, 1)
    assert all(merge_continuation_words(s["words"]) == s["words"] for s in segs)


def test_a_model_file_with_the_wrong_content_is_refused(tmp_path, monkeypatch):
    import io
    monkeypatch.setenv("HF_HOME", str(tmp_path))
    monkeypatch.setattr(tinyasr.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"not it"))
    with pytest.raises(tinyasr.Unavailable, match="ja.tzf"):
        tinyasr.model("ja.tzf")
    assert not [f for _, _, files in os.walk(tmp_path) for f in files]


def test_the_program_and_the_models_are_of_one_commit():
    assert f"COMMIT={tinyasr.COMMIT}" in open(os.path.join(ROOT, "tinyasr-cli", "build.sh"), encoding="utf-8").read()
    assert set(tinyasr.PACKS) == set(tinyasr.PIECE) == set(tb.LANGUAGE_CHOICES) - {"auto"}
    assert set(tinyasr.PACKS.values()) < set(tinyasr.SHA256)


# --- who transcribes --------------------------------------------------------

@pytest.fixture()
def engines(tmp_path, monkeypatch):
    """TinyASR and whisper faked; returns the calls and what TinyASR's identifier and words answer."""
    monkeypatch.delenv("TRANSCRIBE_BACKEND", raising=False)
    calls, says = [], {"detect": {"hi": .9}, "words": [_w(" हाँ", 0, 1)], "whisper_detect": "hi", "binary": "x"}

    def extract(_path, container="wav"):
        p = tmp_path / "x.pcm"
        p.write_bytes(b"\0" * 32000 * 10)
        return str(p)

    monkeypatch.setattr(tb, "_has_audio_stream", lambda p: True)
    monkeypatch.setattr(tb, "_extract_audio", extract)
    monkeypatch.setattr(tinyasr, "binary", lambda: says["binary"])
    monkeypatch.setattr(tinyasr, "detect", lambda a: calls.append("detect") or says["detect"])
    monkeypatch.setattr(tinyasr, "words", lambda a, language, progress: calls.append(("tinyasr", language)) or says["words"])
    monkeypatch.setattr(tb, "_detect_whisper_language", lambda p: calls.append("whisper detect") or says["whisper_detect"])
    monkeypatch.setattr(tb, "_transcribe_with_whisper",
                        lambda p, language="auto": calls.append(("whisper", language)) or {"language": "?", "segments": []})
    return calls, says


def test_tinyasr_is_the_default(engines, tmp_path):
    calls, _ = engines
    t = tb.transcribe_media("v.mp4")
    assert calls == ["detect", ("tinyasr", "hi")] and t["language"] == "hi" and t["text"] == "हाँ"
    assert not (tmp_path / "x.pcm").exists()


def test_a_chosen_language_is_not_detected(engines):
    calls, _ = engines
    tb.transcribe_media("v.mp4", "ja")
    assert calls == [("tinyasr", "ja")]


def test_whisper_when_chosen(engines, monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_BACKEND", "whisper")
    tb.transcribe_media("v.mp4", "hi")
    assert engines[0] == [("whisper", "hi")]


def test_whisper_has_the_second_word_on_the_language(engines):
    calls, says = engines
    says["detect"] = {"ur": .5}
    tb.transcribe_media("v.mp4")
    assert calls == ["detect", "whisper detect", ("tinyasr", "hi")]


@pytest.mark.parametrize("change", [{"detect": {"es": .9}, "whisper_detect": "es"}, {"detect": {}, "whisper_detect": None},
                                    {"words": []}, {"binary": None}])
def test_whisper_takes_over(engines, change, capsys):
    calls, says = engines
    says.update(change)
    tb.transcribe_media("v.mp4")
    assert calls[-1] == ("whisper", "auto") and "falling back to whisper" in capsys.readouterr().out


def test_unknown_backends_mean_the_default(monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_BACKEND", "whisper")
    assert tb.normalize_backend("TinyASR") == "tinyasr" and tb.normalize_backend("nope") == "whisper"
    monkeypatch.setenv("TRANSCRIBE_BACKEND", "nope")
    assert tb.normalize_backend() == "tinyasr"


def test_whisper_decodes_hindi_without_the_repetition_retries():
    hindi, other = tb.whisper_params("hi"), tb.whisper_params("en")
    assert hindi["compression_ratio_threshold"] == 4.0 and hindi["chunk_length"] == 15
    assert "compression_ratio_threshold" not in other and "chunk_length" not in other
    assert "chunk_length" not in tb.WHISPER_TRANSCRIBE_PARAMS


def test_doctor_says_when_it_is_not_built(monkeypatch):
    monkeypatch.delenv("TRANSCRIBE_BACKEND", raising=False)
    monkeypatch.setattr(tinyasr, "binary", lambda: None)
    status, _, fix = doctor.check_tinyasr()
    assert status == "warn" and "build.sh" in fix
    monkeypatch.setattr(tinyasr, "binary", lambda: "x")
    assert doctor.check_tinyasr()[0] == "ok"


def test_japanese_sentence_ends_count():
    t = {"segments": [{"words": [_w(" 今日は", 0, 1), _w(" いい。", 1, 2), _w(" 次", 2, 3)]}]}
    assert [w[3] for w in clip_selection._sentence_words(t)] == [False, True, True]
