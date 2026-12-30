"""Japanese captions: phrases, no spaces, a font with the glyphs."""
import os
import re

import pytest

from silentshorts.render import hooks, japanese, subtitles

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _units(text, step=0.1, start=0.0):
    return [{"word": ("" if i else " ") + c, "start": start + i * step, "end": start + (i + 1) * step} for i, c in enumerate(text)]


def _texts(units):
    return [w["word"] for w in japanese.phrases(units)]


def test_phrases_break_after_endings_and_punctuation():
    assert _texts(_units("今日はいい天気です。明日も")) == [" 今日はいい", " 天気です。", " 明日も"]


def test_phrases_break_at_pauses_and_stay_short():
    assert _texts(_units("東京") + _units("大阪", start=2.0)) == [" 東京", " 大阪"]
    assert _texts([*_units('アイウエオカキ'), {'word': '。', 'start': .7, 'end': .8}]) == [' アイウエオカキ。']
    assert all(len(t) <= japanese.PHRASE_CHARS + 1 for t in _texts(_units("アイウエオカキクケコサシスセソ")))


def test_phrases_lose_nothing_and_keep_the_times():
    units = _units("インターネットで検索すると、出てくるでしょう。")
    out = japanese.phrases(units)
    assert "".join(w["word"].strip() for w in out) == "".join(u["word"].strip() for u in units)
    assert out[0]["start"] == 0.0 and out[-1]["end"] == units[-1]["end"]
    assert all(a["end"] <= b["start"] + 1e-9 for a, b in zip(out, out[1:]))


def test_join_puts_spaces_only_beside_latin_words():
    assert japanese.join(["今日は", "Google", "を使う"]) == "今日は Google を使う"
    assert japanese.join(["天気", "です。"]) == "天気です。" and japanese.join(["so", "it", "is"]) == "so it is"


def test_captions(tmp_path):
    t = {"segments": [{"words": japanese.phrases(_units("今日はいい天気です。明日も晴れるでしょう。"))}]}
    out = tmp_path / "j.ass"
    subtitles.generate_ass(t, 0.0, 5.0, str(out), max_chars=16, fontsize=44, font_name="Anton")
    text = out.read_text(encoding="utf-8-sig")
    assert "Style: Default,Noto Sans JP," in text
    lines = [re.sub(r"{[^}]*}", "", ln.split(",,0,0,0,,")[1]) for ln in text.splitlines() if ln.startswith("Dialogue")]
    assert "今日はいい" in lines[0] and not any(" " in ln for ln in lines)
    longest = max(map(japanese.width, lines)) / 2
    size = int(re.search(r"Style: Default,Noto Sans JP,(\d+)", text)[1])
    assert size * longest <= 37 * 6   # what fills a 9:16 frame
    assert size >= 20
    srt = tmp_path / "j.srt"
    subtitles.generate_srt(t, 0.0, 5.0, str(srt))
    assert " " not in srt.read_text(encoding="utf-8-sig").splitlines()[2]


def test_the_font_has_the_glyphs_and_latin_text_keeps_its_own():
    assert subtitles.font_for_text("Anton", ["hello", "天気"]) == japanese.FONT
    assert subtitles.font_for_text("Anton", iter(["hello"])) == "Anton"
    ttlib = pytest.importorskip("fontTools.ttLib")
    font = ttlib.TTFont(os.path.join(ROOT, "fonts", "NotoSansJP-Bold.otf"))
    assert all(ord(c) in font.getBestCmap() for c in "今日天気あアー。、？A1")
    assert font["name"].getDebugName(1).startswith(japanese.FONT)


def test_hook_picks_the_font(tmp_path, monkeypatch):
    used, real = [], hooks.ImageFont.truetype
    monkeypatch.setattr(hooks, "download_font_if_needed", lambda: None)
    monkeypatch.setattr(hooks.ImageFont, "truetype",
                        lambda path, size, *a, **k: used.append(os.path.basename(path)) or real(
                            path if os.path.isabs(path) else os.path.join(ROOT, path), size, *a, **k))
    hooks.create_hook_image("これは信じられない", 800, str(tmp_path / "h.png"), font="anton")
    assert used[0] == "NotoSansJP-Bold.otf"


def test_a_hook_line_never_starts_with_punctuation():
    from PIL import Image, ImageDraw
    font = hooks.ImageFont.truetype(os.path.join(ROOT, "fonts", "NotoSansJP-Bold.otf"), 40)
    draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    assert hooks._break_long_word(draw, "あいうえお。", font, None, 210) == ["あいうえ", "お。"]
