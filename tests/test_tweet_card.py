import json

import pytest

from silentshorts.layouts import tweet_card


def test_defaults_are_a_placeholder_with_no_fake_signals():
    cfg = tweet_card.TweetCardConfig()
    props = cfg.props()
    assert props["showBadge"] is False
    assert props["showStats"] is True
    assert (props["retweets"], props["quoteTweets"], props["likes"]) == ("6.8K", "792", "19.5K")
    assert props["avatar"] is None
    assert props["dateLine"].startswith("10:03 AM")
    assert props["profileName"] == "Your Channel"
    assert props["handle"] == "@yourchannel"


def test_env_config_opts_in_per_field_and_ignores_junk(monkeypatch):
    monkeypatch.setenv("TWEET_CARD_CONFIG", json.dumps({
        "profile_name": "Clip Lab", "handle": "@cliplab", "show_badge": True,
        "show_stats": "yes", "likes": 7, "retweets": " 1.2K ", "date_line": "Today", "headline": "ignored", "bogus": 1,
    }))
    cfg = tweet_card.TweetCardConfig.from_env(headline="H")
    assert cfg.profile_name == "Clip Lab" and cfg.handle == "@cliplab"
    assert cfg.show_badge is True
    assert cfg.show_stats is True
    assert cfg.likes == "19.5K" and cfg.retweets == "1.2K" and cfg.date_line == "Today"
    assert cfg.headline == "H"


@pytest.mark.parametrize("raw", ["", "{not json", "[1, 2]"])
def test_bad_env_config_falls_back_to_defaults(monkeypatch, raw):
    monkeypatch.setenv("TWEET_CARD_CONFIG", raw)
    assert tweet_card.TweetCardConfig.from_env() == tweet_card.TweetCardConfig()


def test_avatar_is_inlined_only_for_small_local_images(tmp_path):
    png = tmp_path / "a.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 10)
    txt = tmp_path / "a.txt"
    txt.write_text("x")
    assert tweet_card.TweetCardConfig(avatar_path=str(png)).avatar_data_uri().startswith("data:image/png;base64,")
    assert tweet_card.TweetCardConfig(avatar_path=str(txt)).avatar_data_uri() is None
    assert tweet_card.TweetCardConfig(avatar_path="http://example.com/a.png").avatar_data_uri() is None
    assert tweet_card.TweetCardConfig(avatar_path=str(tmp_path / "missing.png")).avatar_data_uri() is None


def test_window_is_16_9_inside_the_card_inside_the_frame():
    w, c = tweet_card.WINDOW, tweet_card.CARD
    assert abs(w["w"] / w["h"] - 16 / 9) < 0.01
    assert c["x"] <= w["x"] and w["x"] + w["w"] <= c["x"] + c["w"]
    assert c["y"] < w["y"] and w["y"] + w["h"] < c["y"] + c["h"]
    assert c["x"] + c["w"] <= tweet_card.FRAME_W and c["y"] + c["h"] <= tweet_card.FRAME_H


def test_caption_margin_keeps_captions_inside_the_window():
    margin_px = tweet_card.caption_margin_v() * tweet_card.FRAME_H / tweet_card.ASS_PLAY_RES_Y
    window_bottom = tweet_card.WINDOW["y"] + tweet_card.WINDOW["h"]
    caption_bottom = tweet_card.FRAME_H - margin_px
    assert tweet_card.WINDOW["y"] < caption_bottom < window_bottom


def test_enabled_reads_the_job_env(monkeypatch):
    monkeypatch.delenv("TWEET_CARD", raising=False)
    assert not tweet_card.enabled()
    monkeypatch.setenv("TWEET_CARD", "1")
    assert tweet_card.enabled()


def test_clamp_headline_caps_length_and_ends_with_the_skull():
    long = "word " * 60
    out = tweet_card.clamp_headline(long)
    assert len(out) <= tweet_card.HEADLINE_MAX
    assert out.endswith(tweet_card.SKULL)
    assert tweet_card.clamp_headline("He lived!") == f"He lived {tweet_card.SKULL}"
    assert tweet_card.clamp_headline(f"Already {tweet_card.SKULL}") == f"Already {tweet_card.SKULL}"
    assert tweet_card.clamp_headline("   ") == ""


def test_margin_applies_only_to_clips_the_card_rendered():
    card = [{"start": 0, "end": 5, "layout": "tweet_card"}]
    assert tweet_card.margin_for(card) == tweet_card.caption_margin_v()
    assert tweet_card.margin_for([{"start": 0, "end": 5, "layout": "split"}]) is None
    assert tweet_card.margin_for([]) is None


def test_filtergraph_places_the_clip_in_the_window_under_the_card():
    graph = tweet_card.filtergraph()
    w = tweet_card.WINDOW
    assert f"scale={w['w']}:{w['h']}" in graph
    assert f"overlay={w['x']}:{w['y']}" in graph
    assert graph.index(f"overlay={w['x']}:{w['y']}") < graph.index("[1:v]overlay=0:0")
    assert f"scale={tweet_card.FRAME_W}:{tweet_card.FRAME_H}" in graph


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
    assert main.render_clip("in.mp4", out, "vertical", card=tweet_card.TweetCardConfig()) is True
    assert calls == ["plain"]
    calls.clear()
    assert main.render_clip("in.mp4", out, "horizontal", card=tweet_card.TweetCardConfig()) is True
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


def test_card_is_centred_with_room_for_the_headline_above_the_window():
    c, w = tweet_card.CARD, tweet_card.WINDOW
    assert c["y"] == tweet_card.FRAME_H - (c["y"] + c["h"])
    assert w["y"] - c["y"] >= 300
    assert w["x"] - c["x"] == c["x"] + c["w"] - (w["x"] + w["w"])


def test_stats_can_be_turned_off_in_one_flag(monkeypatch):
    monkeypatch.setenv("TWEET_CARD_CONFIG", json.dumps({"show_stats": False}))
    assert tweet_card.TweetCardConfig.from_env().props()["showStats"] is False
