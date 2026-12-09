import itertools

import pytest

from silentshorts.layouts import tweet_card as t
from silentshorts.layouts import tweet_card_config as cfg

NESTED_HEADER = {"avatar", "name_row", "handle", "menu_dots"}
NESTED_WINDOW = {"watermark", "captions_area"}

STRESS = {
    "default": {},
    "date_on": {"date": {"enabled": True}},
    "stats_off": {"stats": {"enabled": False}},
    "stats_and_date_off": {"stats": {"enabled": False}, "date": {"enabled": False}},
    "footer_off": {"footer": {"enabled": False}},
    "icons_off": {"icons": {"enabled": False}},
    "all_rows_off": {"stats": {"enabled": False}, "footer": {"enabled": False}, "icons": {"enabled": False}},
    "everything_on": {"date": {"enabled": True}, "stats": {"bookmarks": "random"}},
    "no_menu": {"profile": {"show_menu_dots": False}},
    "short_window": {"window": {"height": 300}},
    "tall_window": {"window": {"height": 900}},
    "narrow_window": {"window": {"width": 700}},
    "wide_margin": {"card": {"margin": 100}},
    "no_margin": {"card": {"margin": 0}},
    "shifted_down": {"card": {"y_offset": 120}},
    "shifted_up": {"card": {"y_offset": -120}},
    "big_captions": {"captions": {"size_scale": 2.0, "position": 0.15}},
    "wm_top_left": {"window": {"watermark_position": "top-left"}},
    "wm_top_right": {"window": {"watermark_position": "top-right"}},
    "wm_bottom_left": {"window": {"watermark_position": "bottom-left"}},
    "long_watermark": {"window": {"watermark_text": "x" * 80}},
}


def overlap(a, b):
    return a.x < b.right and b.x < a.right and a.y < b.bottom and b.y < a.bottom


def inside(a, outer):
    return a.x >= outer.x and a.y >= outer.y and a.right <= outer.right and a.bottom <= outer.bottom


@pytest.mark.parametrize("name", STRESS)
def test_box_model_invariants(name):
    b = t.boxes(cfg.parse(STRESS[name]))
    card, win, header = b["card"], b["window"], b["header"]
    assert card.x >= 0 and card.right <= t.FRAME_W and card.y >= 0 and card.bottom <= t.FRAME_H
    top = [n for n in b if n != "card" and n not in NESTED_HEADER | NESTED_WINDOW]
    for n in top:
        assert inside(b[n], card), n
    for x, y in itertools.combinations(top, 2):
        assert not overlap(b[x], b[y]), (x, y)
    for group, parent in ((NESTED_HEADER, header), (NESTED_WINDOW, win)):
        kids = [n for n in b if n in group]
        for n in kids:
            assert inside(b[n], parent), n
        for x, y in itertools.combinations(kids, 2):
            assert not overlap(b[x], b[y]), (x, y)
    if "card" not in STRESS[name]:
        assert card.y == t.FRAME_H - card.bottom


@pytest.mark.parametrize("offset", [-120, 120])
def test_offset_moves_the_card_by_exactly_the_offset(offset):
    base = t.boxes(cfg.TweetCardConfig())["card"]
    moved = t.boxes(cfg.parse({"card": {"y_offset": offset}}))["card"]
    assert moved.y - base.y == offset and moved.h == base.h


def test_default_boxes_match_the_reference_measurements():
    b = t.boxes(cfg.TweetCardConfig())
    ref = {"card": (30, 431, 1050, 1486), "window": (43, 674, 1036, 1244)}
    for name, (x0, y0, x1, y1) in ref.items():
        got = (b[name].x, b[name].y, b[name].right, b[name].bottom)
        assert all(abs(g - r) <= 6 for g, r in zip(got, (x0, y0, x1, y1))), (name, got)
    assert b["card"].y == t.FRAME_H - b["card"].bottom


def test_default_rows_follow_the_reference_order_and_spacing():
    b = t.boxes(cfg.TweetCardConfig())
    assert "date_line" not in b
    assert b["window"].bottom == b["footer_line"].y
    assert b["footer_line"].bottom == b["divider1"].y
    assert b["divider1"].bottom == b["stats_row"].y
    assert b["stats_row"].bottom == b["divider2"].y
    assert b["divider2"].bottom == b["icon_row"].y
    assert 0 <= b["card"].bottom - b["icon_row"].bottom < 4
    for name in ("footer_line", "divider1", "stats_row", "divider2", "icon_row"):
        assert (b[name].x, b[name].w) == (b["avatar"].x, b["card"].w - 2 * (b["avatar"].x - b["card"].x))


def test_disabled_rows_leave_no_boxes_and_the_card_shrinks_and_recentres():
    full = t.boxes(cfg.TweetCardConfig())
    off = t.boxes(cfg.parse({"stats": {"enabled": False}, "date": {"enabled": False}}))
    assert "stats_row" not in off and "divider1" in off and "divider2" not in off
    assert off["card"].h < full["card"].h and off["card"].y == t.FRAME_H - off["card"].bottom
    bare = t.boxes(cfg.parse(STRESS["all_rows_off"]))
    assert not {"footer_line", "stats_row", "icon_row", "divider1"} & set(bare)
    assert bare["card"].bottom - bare["window"].bottom >= 10


def test_window_override_must_fit_or_be_refused():
    with pytest.raises(cfg.ConfigError):
        t.boxes(cfg.parse({"window": {"y": 100}}))
    with pytest.raises(cfg.ConfigError):
        t.boxes(cfg.parse({"card": {"y_offset": 600}, "window": {"height": 1500}}))


def test_captions_sit_in_their_area_inside_the_window():
    c = cfg.TweetCardConfig()
    b = t.boxes(c)
    area, win = b["captions_area"], b["window"]
    assert win.y < area.y and area.bottom < win.bottom
    margin_px = t.caption_margin_v(c) * t.FRAME_H / t.ASS_PLAY_RES_Y
    assert abs((t.FRAME_H - margin_px) - area.bottom) <= t.FRAME_H / t.ASS_PLAY_RES_Y
    assert b["watermark"].bottom < area.y


def test_caption_kwargs_carry_the_card_style():
    kw = t.caption_kwargs(cfg.parse({"captions": {"words_per_chunk": 2, "uppercase": False, "fill_color": "#FF0000"}}))
    assert kw["max_words"] == 2 and kw["uppercase"] is False and kw["font_color"] == "#FF0000"
    assert kw["bold"] is False and kw["effect"] == "none"


def test_filtergraph_places_the_clip_in_the_window_under_the_card():
    win = t.boxes(cfg.TweetCardConfig())["window"]
    graph = t.filtergraph(win)
    assert f"scale={win.w}:{win.h}:force_original_aspect_ratio=increase,crop={win.w}:{win.h}" in graph
    assert f"overlay={win.x}:{win.y}" in graph
    assert graph.index(f"overlay={win.x}:{win.y}") < graph.index("[1:v]overlay=0:0")
    assert f"scale={t.FRAME_W}:{t.FRAME_H}" in graph


def test_props_carry_every_box_once():
    card = t.Card(cfg.TweetCardConfig(), "hello world", "s")
    props = card.props()
    assert props["boxes"] == {k: {"x": v.x, "y": v.y, "w": v.w, "h": v.h} for k, v in card.boxes().items()}


@pytest.mark.parametrize("name", STRESS)
def test_window_is_on_even_pixels_so_chroma_does_not_bleed_at_its_edge(name):
    win = t.boxes(cfg.parse(STRESS[name]))["window"]
    assert win.x % 2 == win.y % 2 == win.w % 2 == win.h % 2 == 0
