import datetime
import json

import pytest

from silentshorts.layouts import tweet_card_config as cfg
from silentshorts.layouts import tweet_card_fonts as fonts

AVATAR = "a" * 32


def test_defaults_match_the_reference_template():
    c = cfg.TweetCardConfig()
    assert c.headline.highlight_color == "#FFD400" and c.headline.emoji == cfg.SKULL
    assert c.footer.text == "Like & Subscribe Please \U0001F60A"
    assert c.stats.retweets == c.stats.quote_tweets == c.stats.likes == "random"
    assert c.stats.likes_range == (5000, 500000)
    assert c.captions.words_per_chunk == 3 and c.card.margin == 30
    assert c.profile.show_badge is False and c.date.enabled is False


def test_config_round_trips_through_json():
    c = cfg.parse({"profile": {"name": "N"}, "stats": {"likes": "184.5M"}})
    assert cfg.parse(json.loads(json.dumps(c.model_dump(mode="json")))) == c


@pytest.mark.parametrize("data,needle", [
    ({"profle": {}}, "profle: unknown key"),
    ({"profile": {"nmae": "x"}}, "profile.nmae: unknown key"),
    ({"colors": {"text": "white"}}, "colors.text"),
    ({"captions": {"words_per_chunk": 0}}, "captions.words_per_chunk"),
    ({"stats": {"likes_range": [9, 3]}}, "likes_range"),
    ({"headline": {"highlight": "rainbow"}}, "headline.highlight"),
    ({"profile": {"show_badge": "yes"}}, "profile.show_badge"),
])
def test_invalid_config_names_the_key(data, needle):
    with pytest.raises(cfg.ConfigError) as e:
        cfg.parse(data)
    assert needle in str(e.value)


def test_config_must_be_an_object():
    with pytest.raises(cfg.ConfigError):
        cfg.parse([1])


def test_font_accepts_a_family_a_path_or_a_string(tmp_path):
    ttf = tmp_path / "f.ttf"
    ttf.write_bytes(b"x")
    assert cfg.parse({"headline": {"font": "Impact"}}).headline.font.family == "Impact"
    assert cfg.parse({"headline": {"font": str(ttf)}}).headline.font.font_path == str(ttf)
    assert cfg.parse({"headline": {"font": {"font_path": str(ttf)}}}).headline.font.font_path == str(ttf)
    with pytest.raises(cfg.ConfigError):
        cfg.parse({"headline": {"font": {"font_path": str(tmp_path / "missing.ttf")}}})


def test_api_layers_cannot_name_server_paths():
    assert cfg.validate_untrusted({"profile": {"avatar": AVATAR}})
    for bad in ({"profile": {"avatar": "/etc/passwd"}}, {"profile": {"avatar": "../x"}},
                {"headline": {"font": {"font_path": "/etc/passwd"}}}, {"captions": {"font": "/x/a.ttf"}}):
        with pytest.raises(cfg.ConfigError):
            cfg.validate_untrusted(bad)


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_priority_job_over_profile_over_env_over_defaults(tmp_path):
    env = {
        cfg.ENV_BASE: json.dumps({"profile": {"name": "env", "handle": "@env"}, "footer": {"text": "env footer"}}),
        cfg.ENV_PROFILE_FILE: write(tmp_path / "p.json", {"profile": {"name": "saved"}, "footer": {"text": "saved footer"}}),
        cfg.ENV_JOB: json.dumps({"footer": {"text": "job footer"}}),
    }
    c = cfg.load(env)
    assert c.footer.text == "job footer"
    assert c.profile.name == "saved"
    assert c.profile.handle == "@env"
    assert c.stats.enabled is True


def test_job_override_is_per_section_not_a_wipe(tmp_path):
    env = {cfg.ENV_PROFILE_FILE: write(tmp_path / "p.json", {"profile": {"name": "Saved", "handle": "@saved", "avatar": AVATAR}}),
           cfg.ENV_JOB: json.dumps({"profile": {"name": "Job"}})}
    c = cfg.load(env)
    assert (c.profile.name, c.profile.handle, c.profile.avatar) == ("Job", "@saved", AVATAR)


def test_a_bad_layer_is_dropped_not_fatal(tmp_path):
    env = {cfg.ENV_PROFILE_FILE: write(tmp_path / "p.json", {"profile": {"name": "Saved"}}),
           cfg.ENV_JOB: json.dumps({"profile": {"nmae": "typo"}})}
    assert cfg.load(env).profile.name == "Saved"
    assert cfg.load({cfg.ENV_BASE: "{not json"}) == cfg.TweetCardConfig()
    assert cfg.load({cfg.ENV_BASE: "[1]"}) == cfg.TweetCardConfig()


def test_saved_profile_with_a_server_path_is_ignored(tmp_path):
    env = {cfg.ENV_PROFILE_FILE: write(tmp_path / "p.json", {"profile": {"avatar": "/etc/passwd"}})}
    assert cfg.load(env).profile.avatar is None


@pytest.mark.parametrize("n,text", [(0, "0"), (792, "792"), (999, "999"), (1000, "1.0K"), (54500, "54.5K"),
                                    (999_960, "1.0M"), (2_500_000, "2.5M"), (184_500_000, "184.5M")])
def test_format_count(n, text):
    assert cfg.format_count(n) == text


def test_parse_count():
    assert cfg.parse_count("250K") == 250_000 and cfg.parse_count("1.2M") == 1_200_000
    assert cfg.parse_count("1,234") == 1234 and cfg.parse_count("lots") is None


def test_random_stats_are_deterministic_and_plausible():
    stats = cfg.Stats()
    assert cfg.resolve_stats(stats, "job-1") == cfg.resolve_stats(stats, "job-1")
    assert cfg.resolve_stats(stats, "job-1") != cfg.resolve_stats(stats, "job-2")
    assert cfg.resolve_stats(stats, "x") == cfg.resolve_stats(cfg.Stats(seed="x"), "other")
    for i in range(300):
        s = cfg.resolve_stats(stats, f"job-{i}")
        likes, rts, qts = (cfg.parse_count(s[k]) for k in ("likes", "retweets", "quote_tweets"))
        assert 4_500 <= likes <= 510_000
        assert 0.025 * likes <= rts <= 0.26 * likes
        assert 1 <= qts <= max(1, 0.16 * rts)


def test_hand_filled_stats_anchor_the_random_ones():
    for i in range(50):
        s = cfg.resolve_stats(cfg.Stats(likes="250K"), f"j{i}")
        assert s["likes"] == "250K"
        assert 0.025 * 250_000 <= cfg.parse_count(s["retweets"]) <= 0.26 * 250_000
    fixed = cfg.resolve_stats(cfg.Stats(retweets="2.5M", quote_tweets="54.5K", likes="184.5M"), "j")
    assert (fixed["retweets"], fixed["quote_tweets"], fixed["likes"]) == ("2.5M", "54.5K", "184.5M")


def test_likes_range_and_bookmarks_are_configurable():
    s = cfg.resolve_stats(cfg.Stats(likes_range=(100, 200), bookmarks="random"), "k")
    assert 100 <= cfg.parse_count(s["likes"]) <= 200 and s["bookmarks"]
    assert cfg.resolve_stats(cfg.Stats(), "k")["bookmarks"] is None


def test_auto_date_uses_today_and_a_seeded_time():
    day = datetime.date(2026, 3, 9)
    text = cfg.resolve_date(cfg.DateLine(text="auto"), "s", day)
    assert text == cfg.resolve_date(cfg.DateLine(text="auto"), "s", day)
    assert "Mar 9, 2026" in text and text.endswith("Twitter for iPhone")
    assert cfg.resolve_date(cfg.DateLine(), "s", day) == cfg.DEFAULT_DATE_LINE


def parts(headline, text):
    words = cfg.headline_words(headline, text)
    return [(w["text"], w["part"]) for w in words]


def test_headline_auto_highlights_the_first_half():
    words = cfg.headline_words(cfg.Headline(), "he lived after the duel")
    assert [w["part"] for w in words[:5]] == ["first", "first", "rest", "rest", "rest"]
    assert words[0]["text"] == "HE" and words[-1] == {"text": cfg.SKULL, "part": "rest", "glue": True}


def test_headline_marker_picks_the_yellow_part():
    words = cfg.headline_words(cfg.Headline(highlight="marker"), "**aokiji couldn't stand** after the duel")
    assert [(w["text"], w["part"]) for w in words[:5]] == [
        ("AOKIJI", "first"), ("COULDN'T", "first"), ("STAND", "first"), ("AFTER", "rest"), ("THE", "rest")]
    auto = cfg.headline_words(cfg.Headline(), "**a b** c d e f")
    assert [w["part"] for w in auto[:4]] == ["first", "first", "rest", "rest"]


def test_headline_none_and_empty_emoji():
    words = cfg.headline_words(cfg.Headline(highlight="none", emoji=""), "one two three")
    assert {w["part"] for w in words} == {"rest"} and words[-1]["text"] == "THREE"
    assert parts(cfg.Headline(highlight="marker"), "no marker here")[0][1] == "rest"


def test_font_registry_defaults_per_role():
    assert fonts.resolve("headline", cfg.Font()).family == "Archivo Black"
    assert fonts.resolve("caption", cfg.Font()).ass_family == "Archivo Black"
    assert fonts.resolve("ui", cfg.Font()).family == "Figtree"
    assert fonts.resolve("footer", cfg.Font()).family == "Liberation Serif"
    assert set(fonts.ROLES) == set(fonts.BUNDLED)


def test_font_registry_family_and_file(tmp_path):
    assert fonts.resolve("headline", cfg.Font(family="Figtree")).src == "fonts/Figtree-Variable.ttf"
    system = fonts.resolve("headline", cfg.Font(family="Impact"))
    assert (system.family, system.src) == ("Impact", None)
    pytest.importorskip("PIL")
    from silentshorts.paths import PROJECT_ROOT
    import os
    path = os.path.join(PROJECT_ROOT, "fonts", "ArchivoBlack-Regular.ttf")
    custom = fonts.resolve("headline", cfg.Font(font_path=path))
    assert custom.src.startswith("data:font/ttf;base64,") and custom.ass_family == "Archivo Black"
    assert custom.family.startswith("TCFont-headline-")


def test_bundled_fonts_exist_with_licences():
    import os
    from silentshorts.paths import PROJECT_ROOT
    public = os.path.join(PROJECT_ROOT, "remotion", "public", "fonts")
    for b in fonts.BUNDLED.values():
        assert os.path.isfile(os.path.join(public, b.file))
    assert os.path.isfile(os.path.join(PROJECT_ROOT, "fonts", "ArchivoBlack-Regular.ttf"))
