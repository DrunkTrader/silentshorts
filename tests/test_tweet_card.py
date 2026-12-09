import json

import pytest

from silentshorts.layouts import tweet_card
from silentshorts.layouts import tweet_card_config as cfg


def test_card_props_use_the_template_defaults():
    props = tweet_card.Card(cfg.TweetCardConfig(), "HE LIVED", "seed").props()
    assert props["profile"]["showBadge"] is False and props["profile"]["avatar"] is None
    assert props["profile"]["name"] == "Your Channel" and props["profile"]["handle"] == "@yourchannel"
    assert [i["label"] for i in props["stats"]["items"]] == ["Retweets", "Quote Tweets", "Likes"]
    assert props["headline"]["words"][-1]["text"] == cfg.SKULL
    assert {f["family"] for f in props["fontFaces"]} == {"Archivo Black", "Figtree", "Liberation Serif"}


def test_props_are_repeatable_for_a_seed_and_json_serialisable():
    a = tweet_card.Card(cfg.TweetCardConfig(), "X", "job:1").props()
    assert a == tweet_card.Card(cfg.TweetCardConfig(), "X", "job:1").props()
    assert a["stats"] != tweet_card.Card(cfg.TweetCardConfig(), "X", "job:2").props()["stats"]
    json.dumps(a)


def test_hand_filled_stats_and_custom_text_reach_the_props():
    c = cfg.parse({"stats": {"likes": "184.5M", "retweets": "2.5M", "quote_tweets": "54.5K"},
                   "footer": {"text": "Follow me"}, "headline": {"text": "**big** news"}})
    props = tweet_card.Card(c, "ignored", "s").props()
    assert [i["value"] for i in props["stats"]["items"]] == ["2.5M", "54.5K", "184.5M"]
    assert props["footer"]["text"] == "Follow me"
    assert props["headline"]["words"][0] == {"text": "BIG", "part": "first"}


def test_avatar_id_resolves_inside_the_avatar_dir_only(tmp_path):
    (tmp_path / ("b" * 32 + ".png")).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 10)
    c = cfg.parse({"profile": {"avatar": "b" * 32}})
    assert tweet_card.Card(c, "", "s", str(tmp_path)).avatar_data_uri().startswith("data:image/png;base64,")
    assert tweet_card.Card(c, "", "s", None).avatar_data_uri() is None
    outside = tmp_path / "a.txt"
    outside.write_text("x")
    trusted = cfg.parse({"profile": {"avatar": str(outside)}})
    assert tweet_card.Card(trusted, "", "s").avatar_data_uri() is None
    assert tweet_card.Card(cfg.parse({"profile": {"avatar": str(tmp_path / "missing.png")}}), "", "s").avatar_data_uri() is None


def test_enabled_reads_the_job_env(monkeypatch):
    monkeypatch.delenv("TWEET_CARD", raising=False)
    assert not tweet_card.enabled()
    monkeypatch.setenv("TWEET_CARD", "1")
    assert tweet_card.enabled()


def test_clamp_headline_caps_length_and_ends_with_the_emoji():
    out = tweet_card.clamp_headline("word " * 60)
    assert len(out) <= tweet_card.HEADLINE_MAX and out.endswith(tweet_card.SKULL)
    assert tweet_card.clamp_headline("He lived!") == f"He lived {tweet_card.SKULL}"
    assert tweet_card.clamp_headline(f"Already {tweet_card.SKULL}") == f"Already {tweet_card.SKULL}"
    assert tweet_card.clamp_headline("   ") == ""
    assert tweet_card.clamp_headline("He lived!", "") == "He lived"
    assert len(tweet_card.clamp_headline("word " * 60, "")) <= tweet_card.HEADLINE_MAX


def test_margin_applies_only_to_clips_the_card_rendered(monkeypatch):
    monkeypatch.delenv(cfg.ENV_JOB, raising=False)
    card = [{"start": 0, "end": 5, "layout": "tweet_card"}]
    assert tweet_card.margin_for(card) == tweet_card.caption_margin_v(cfg.TweetCardConfig())
    assert tweet_card.margin_for([{"start": 0, "end": 5, "layout": "split"}]) is None
    assert tweet_card.margin_for([]) is None
    assert tweet_card.config_for([]) is None


def test_card_config_drives_the_caption_margin(monkeypatch):
    monkeypatch.setenv(cfg.ENV_JOB, json.dumps({"captions": {"position": 0.3}}))
    card = [{"start": 0, "end": 5, "layout": "tweet_card"}]
    assert tweet_card.margin_for(card) > tweet_card.caption_margin_v(cfg.TweetCardConfig())


def test_headline_is_asked_of_the_llm_only_for_auto():
    calls = []
    llm = lambda: calls.append(1) or "from llm"
    assert tweet_card.build_card(cfg.TweetCardConfig(), llm, "s").headline == "from llm"
    custom = tweet_card.build_card(cfg.parse({"headline": {"text": "mine"}}), llm, "s")
    assert custom.headline == "mine" and calls == [1]


def test_caption_fonts_stage_a_custom_font_file(tmp_path):
    pytest.importorskip("PIL")
    import os
    from silentshorts.paths import PROJECT_ROOT
    path = os.path.join(PROJECT_ROOT, "fonts", "ArchivoBlack-Regular.ttf")
    with tweet_card.caption_fonts(cfg.TweetCardConfig()) as (name, fonts_dir):
        assert (name, fonts_dir) == ("Archivo Black", None)
    with tweet_card.caption_fonts(cfg.parse({"captions": {"font": {"font_path": path}}})) as (name, fonts_dir):
        assert name == "Archivo Black" and os.path.isfile(os.path.join(fonts_dir, "custom.ttf"))
        staged = fonts_dir
    assert not os.path.exists(staged)


def test_failed_card_render_falls_back_to_the_plain_layout(monkeypatch, tmp_path):
    pytest.importorskip("cv2")
    from silentshorts.pipeline import main

    calls = []
    monkeypatch.setattr(main, "trim_subtitle_band", lambda path, band: path)
    monkeypatch.setattr(main, "_render_clip", lambda *a, **k: calls.append("plain") or True)

    def boom(*a, **k):
        raise RuntimeError("no remotion here")

    monkeypatch.setattr(tweet_card, "render", boom)
    out = str(tmp_path / "out.mp4")
    card = tweet_card.Card(cfg.TweetCardConfig(), "H", "s")
    assert main.render_clip("in.mp4", out, "vertical", card=card) is True
    assert calls == ["plain"]
    calls.clear()
    assert main.render_clip("in.mp4", out, "horizontal", card=card) is True
    assert calls == ["plain"]


def test_headline_prompt_carries_the_transcript_and_the_limit():
    prompt = tweet_card.headline_prompt("he fell after the duel", "a duel ends", "en")
    assert "he fell after the duel" in prompt and "a duel ends" in prompt
    assert str(tweet_card.HEADLINE_MAX - 10) in prompt
    assert tweet_card.headline_schema()(headline="x").headline == "x"


def test_card_headline_uses_the_llm_and_clamps_it(monkeypatch):
    pytest.importorskip("cv2")
    from silentshorts.pipeline import main

    monkeypatch.setattr(main.llm_backend, "active", lambda: True)
    monkeypatch.setattr(main.llm_backend, "model_name", lambda lang=None: "m")
    seen = {}

    def fake_stage(client, model, prompt, schema):
        seen.update(client=client, model=model, prompt=prompt, schema=schema)
        return {"headline": "x" * 200}, None

    monkeypatch.setattr(main, "_run_gemini_stage", fake_stage)
    transcript = {"language": "en", "segments": [{"start": 0, "end": 4, "text": "he fell down",
                  "words": [{"word": " he", "start": 0, "end": 1}, {"word": " fell", "start": 1, "end": 2}]}]}
    out = main.card_headline({"viral_hook_text": "hook"}, transcript, 0, 4)
    assert len(out) <= tweet_card.HEADLINE_MAX and out.endswith(tweet_card.SKULL)
    assert not main.card_headline({"viral_hook_text": "hook"}, transcript, 0, 4, emoji="").endswith(tweet_card.SKULL)
    assert seen["client"] is None and seen["model"] == "m"
    assert "he fell" in seen["prompt"]


def test_card_headline_falls_back_to_the_hook_when_the_llm_fails(monkeypatch):
    pytest.importorskip("cv2")
    from silentshorts.pipeline import main

    monkeypatch.setattr(main.llm_backend, "active", lambda: True)
    monkeypatch.setattr(main.llm_backend, "model_name", lambda lang=None: "m")

    def boom(*a, **k):
        raise RuntimeError("server down")

    monkeypatch.setattr(main, "_run_gemini_stage", boom)
    assert main.card_headline({"viral_hook_text": "He lived"}, {"language": "en", "segments": []}, 0, 4) \
        == f"He lived {tweet_card.SKULL}"


def test_tweet_card_is_a_selectable_layout_for_jobs():
    app_module = pytest.importorskip("silentshorts.api.app")
    assert app_module.layout_env(["tweet_card"]) == {"TWEET_CARD": "1"}
    assert app_module.layout_env(["auto", "tweet_card"]) == {"AUTO_LAYOUT": "1", "TWEET_CARD": "1"}
    assert app_module.layout_env(["none"]) == {"AUTO_LAYOUT": "0"}


def test_mcp_process_video_lists_the_tweet_card_layout():
    mcp_server = pytest.importorskip("silentshorts.api.mcp_server")
    tool = next(t for t in mcp_server.TOOLS if t["name"] == "process_video")
    assert "tweet_card" in tool["inputSchema"]["properties"]["layouts"]["items"]["enum"]


def _words(n):
    return {"segments": [{"words": [{"word": f" w{i}", "start": i * 0.4, "end": i * 0.4 + 0.3} for i in range(n)]}]}


def test_card_captions_chunk_by_word_count_without_fake_bold(tmp_path):
    subtitles = pytest.importorskip("silentshorts.render.subtitles")
    out = tmp_path / "c.ass"
    kw = tweet_card.caption_kwargs(cfg.TweetCardConfig())
    kw.update(fontsize=kw.pop("fontsize"), font_name="Archivo Black")
    assert subtitles.generate_ass(_words(6), 0, 10, str(out), **kw)
    text = out.read_text(encoding="utf-8-sig")
    style = next(line for line in text.splitlines() if line.startswith("Style: Default"))
    fields = style.split(",")
    assert fields[1] == "Archivo Black" and fields[7] == "0" and int(fields[2]) == tweet_card.caption_units(cfg.TweetCardConfig())
    first_block = [l for l in text.splitlines() if l.startswith("Dialogue") and "W0" in l]
    assert first_block and "W3" not in first_block[-1]
    assert any(l.endswith("W3{\\r}") or "W3" in l for l in text.splitlines() if l.startswith("Dialogue"))


def test_default_caption_burn_is_unchanged_and_fonts_dir_overrides():
    subtitles = pytest.importorskip("silentshorts.render.subtitles")
    assert "fontsdir='/x'" in subtitles.subtitles_filter("a.ass", fonts_dir="/x")
    assert "/fonts'" in subtitles.subtitles_filter("a.ass")
