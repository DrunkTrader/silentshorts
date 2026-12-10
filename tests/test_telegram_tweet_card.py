"""Tweet card menu parity: every field the dashboard edits is editable in Telegram and
round-trips through the same saved profile (/api/tweet-card/profile)."""
import json

import httpx
import pytest

from silentshorts.integrations import telegram_bot as tb
from silentshorts.layouts import tweet_card_config as cfg, tweet_card_fonts as fonts
from test_telegram_bot import CHAT, card_panel, card_sent, keyboard_labels, last_json, press, rig, say  # noqa: F401


def menu(rig):
    kb = last_json(rig, "editMessageReplyMarkup")["reply_markup"]["inline_keyboard"]
    return [(b["text"], b["callback_data"]) for row in kb for b in row]


def test_main_menu_links_to_the_style_and_font_menus(rig):
    card_panel(rig)
    press(rig, "m:tc")
    assert ("🎨 Style", "m:tcs") in menu(rig) and ("🔤 Fonts", "m:tcf") in menu(rig)


def test_style_menu_cycles_every_flag_and_navigates_back(rig):
    card_panel(rig)
    press(rig, "m:tcs")
    labels = " | ".join(t for t, _ in menu(rig))
    for word in ("Highlight: default", "Highlight colour", "Stats row: default", "Menu dots: default", "Badge colour"):
        assert word in labels
    assert ("« Back", "m:tc") in menu(rig)
    press(rig, "tc:hm")
    assert "Highlight: marker" in keyboard_labels_style(rig)
    press(rig, "tc:hm", "tc:hm")
    assert "Highlight: auto" in keyboard_labels_style(rig)
    press(rig, "tc:hm")
    assert "Highlight: default" in keyboard_labels_style(rig)
    press(rig, "tc:so")
    assert "Stats row: off" in keyboard_labels_style(rig)
    press(rig, "tc:md", "tc:md")
    assert "Menu dots: on" in keyboard_labels_style(rig)
    press(rig, "tc:so", "tc:so", "tc:md")
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {}


def keyboard_labels_style(rig):
    kb = last_json(rig, "editMessageText")["reply_markup"]["inline_keyboard"]
    return " | ".join(b["text"] for row in kb for b in row)


def test_every_new_field_reaches_the_job_payload(rig):
    card_panel(rig)
    press(rig, "tc:hm", "tc:so", "tc:md")
    press(rig, "tw:hc")
    say(rig, "red")
    press(rig, "tw:bc")
    say(rig, "#1da1f2")
    press(rig, "tw:hr")
    say(rig, "70%")
    press(rig, "tf:fhl:1")
    press(rig, "tw:fcp")
    say(rig, "DejaVu Sans")
    press(rig, "go")
    assert card_sent(rig) == {
        "headline": {"highlight": "marker", "highlight_ratio": 0.7, "highlight_color": "#FF3B30",
                     "font": {"family": "Figtree"}},
        "stats": {"enabled": False}, "profile": {"show_menu_dots": False, "badge_color": "#1DA1F2"},
        "captions": {"font": {"family": "DejaVu Sans"}}}
    cfg.validate_untrusted(card_sent(rig))


def test_each_role_has_a_picker_listing_the_bundled_families(rig):
    card_panel(rig)
    press(rig, "m:tcf")
    codes = {d for _, d in menu(rig) if d.startswith("tf:")}
    assert codes == {f"tf:{c}" for c in tb.TC_FONTS}
    assert {sec for sec, _ in tb.TC_FONTS.values()} == set(fonts.SECTION_ROLE)
    for code, (sec, label) in tb.TC_FONTS.items():
        press(rig, f"tf:{code}")
        items = menu(rig)
        assert (f"✓ Default ({fonts.default_family(sec)})", f"tf:{code}:d") in items, label
        assert [t for t, d in items if d.startswith(f"tf:{code}:") and not d.endswith(":d")] == list(fonts.FAMILIES)
        assert (f"⌨️ Type a family name", f"tw:{code}") in items and ("« Back", "m:tcf") in items
    press(rig, "tf:fst:2")
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {"stats": {"font": {"family": fonts.FAMILIES[2]}}}
    assert "✓ " + fonts.FAMILIES[2] in [t for t, _ in menu_after_edit(rig)]
    press(rig, "tf:fst:d")
    assert rig.bot.data["panels"][str(CHAT)]["7"]["s"]["tc"] == {}


def menu_after_edit(rig):
    kb = last_json(rig, "editMessageText")["reply_markup"]["inline_keyboard"]
    return [(b["text"], b["callback_data"]) for row in kb for b in row]


def test_text_fields_keep_the_other_fields_of_their_section():
    tc = {"headline": {"text": "Hello", "highlight": "none", "font": {"family": "Figtree"}},
          "stats": {"enabled": False, "likes": "1K"}, "footer": {"enabled": False, "font": {"family": "Figtree"}}}
    out = tb.tc_apply(tc, "hl", "auto")
    assert out["headline"] == {"highlight": "none", "font": {"family": "Figtree"}}
    assert tb.tc_apply(tc, "st", "random")["stats"] == {"enabled": False}
    assert tb.tc_apply(tc, "ft", "default")["footer"] == {"font": {"family": "Figtree"}}
    assert tb.tc_line({"tc": tc}) == "Tweet card: headline, highlight, footer, stats, stats row, fonts changed"


@pytest.mark.parametrize("field,text", [("hr", "101"), ("hr", "lots"), ("hc", "not a colour"), ("bc", "#12"), ("fhl", "/etc/passwd"),
                                        ("fcp", "my.ttf"), ("fpf", "x" * 61)])
def test_bad_colours_and_fonts_are_refused(field, text):
    with pytest.raises(ValueError):
        tb.tc_apply({}, field, text)


def test_colour_and_font_words():
    assert tb.tc_apply({}, "hc", "Yellow") == {"headline": {"highlight_color": "#FFD400"}}
    assert tb.tc_apply({}, "bc", "1d9bf0") == {"profile": {"badge_color": "#1D9BF0"}}
    assert tb.tc_apply({"profile": {"badge_color": "#FFFFFF"}}, "bc", "default") == {}
    assert tb.tc_apply({}, "hr", "25") == {"headline": {"highlight_ratio": 0.25}}
    assert tb.tc_apply({"headline": {"highlight_ratio": 0.2}}, "hr", "default") == {}
    assert tb.tc_apply({}, "fft", "Georgia") == {"footer": {"font": {"family": "Georgia"}}}


def test_presets_keep_the_new_fields_and_drop_bad_ones():
    clean = tb.clean_tc({"headline": {"highlight": "marker", "highlight_color": "red", "font": {"family": "Figtree"}},
                         "stats": {"enabled": False}, "profile": {"badge_color": "#123456", "show_menu_dots": False,
                                                                   "font": {"font_path": "/x.ttf"}},
                         "captions": {"font": {"family": "Figtree"}}})
    assert clean == {"headline": {"highlight": "marker", "font": {"family": "Figtree"}},
                     "stats": {"enabled": False}, "profile": {"badge_color": "#123456", "show_menu_dots": False},
                     "captions": {"font": {"family": "Figtree"}}}


def test_save_as_my_default_round_trips_the_new_fields(rig):
    saved = {"profile": {"name": "Old"}, "headline": {"highlight_color": "#00FF00"}}
    rig.routes["GET /api/tweet-card/profile"] = httpx.Response(200, json={"config": saved, "effective": {}})
    rig.routes["PUT /api/tweet-card/profile"] = httpx.Response(200, json={"config": {}})
    card_panel(rig)
    press(rig, "tc:hm", "tc:so", "tc:md", "tf:fdt:0")
    press(rig, "tw:bc")
    say(rig, "pink")
    press(rig, "tc:save")
    put = json.loads(rig.named("PUT /api/tweet-card/profile")[0].content)
    assert put == {"profile": {"name": "Old", "badge_color": "#FF2D87", "show_menu_dots": False},
                   "headline": {"highlight_color": "#00FF00", "highlight": "marker"},
                   "stats": {"enabled": False}, "date": {"font": {"family": fonts.FAMILIES[0]}}}
    assert cfg.parse(put).headline.highlight == "marker"


def test_help_lists_the_new_card_fields():
    assert "highlight" in tb.HELP and "Fonts" in tb.HELP
