"""A re-render keeps the clip's Tweet Card: the same settings, headline and numbers."""
import datetime
import json

import pytest

pytest.importorskip("silentshorts.api.app")
from silentshorts.layouts import layout_ranges, tweet_card  # noqa: E402
from silentshorts.layouts import tweet_card_config as cfg  # noqa: E402
from silentshorts.render import recut  # noqa: E402
from test_rerender_endpoint import JOB_ID, _request, fake_recut, job  # noqa: E402,F401

SETTINGS = {"profile": {"name": "Neo"}, "captions": {"position": 0.3}, "window": {"corner_radius": 12},
            "date": {"enabled": True, "text": "auto"}}
DAY = datetime.date(2026, 1, 2)


def _card(headline="He **lived**"):
    return tweet_card.build_card(cfg.parse(SETTINGS), lambda: headline, "job:0")


def _ranges(card=None):
    return [(0, 30, "tweet_card", None, None, card.record(DAY) if card else None)]


@pytest.fixture()
def card_job(job):  # noqa: F811
    layout_ranges.write(str(job["dir"] / "mytitle_clip_1.mp4"), _ranges(_card()))
    return job


def _rerender(**body):
    return _request("POST", "/api/clip/rerender", {"job_id": JOB_ID, "clip_index": 0, **body})


OUTSIDE = [{"start": 5, "end": 40}]


def test_a_recorded_card_draws_the_same_picture(tmp_path):
    path = str(tmp_path / "c.mp4")
    layout_ranges.write(path, _ranges(_card()))
    again = tweet_card.recorded_card(layout_ranges.read(path))
    assert again.props(DAY + datetime.timedelta(days=9)) == _card().props(DAY)


def test_an_empty_headline_survives_the_round_trip():
    ranges = [{"start": 0, "end": 1, "layout": "tweet_card", "card": _card("").record(DAY)}]
    assert tweet_card.recorded_card(ranges).headline == ""


def test_captions_follow_the_clip_s_card_not_the_server_defaults():
    ranges = [{"start": 0, "end": 5, "layout": "tweet_card", "card": _card().record(DAY)}]
    assert tweet_card.margin_for(ranges) == tweet_card.caption_margin_v(cfg.parse(SETTINGS))
    assert tweet_card.margin_for(ranges) != tweet_card.caption_margin_v(cfg.TweetCardConfig())


def test_a_broken_record_is_ignored():
    ranges = [{"start": 0, "end": 1, "layout": "tweet_card", "card": {"config": {"nope": 1}}}]
    assert tweet_card.recorded_card(ranges) is None
    assert tweet_card.recorded_card([{"start": 0, "end": 1, "layout": "tweet_card"}]) is None


def test_the_card_moves_with_a_cut():
    ranges = [{"start": 0, "end": 30, "layout": "tweet_card", "card": {"seed": "s"}}]
    assert layout_ranges.remap(ranges, [{"start": 5, "end": 9}]) == [
        {"start": 0.0, "end": 4.0, "layout": "tweet_card", "card": {"seed": "s"}}]


@pytest.mark.parametrize("body", [
    {"segments": OUTSIDE}, {"segments": OUTSIDE, "framing": "full"}])
def test_extending_a_card_clip_draws_the_card_again(card_job, fake_recut, body):  # noqa: F811
    resp = _rerender(**body)
    assert resp.status_code == 200 and resp.json()["framing"] == "auto"
    assert fake_recut[0]["reframe"] is True and fake_recut[0]["force_strategy"] is None
    assert fake_recut[0]["card"].props(DAY) == _card().props(DAY)


def test_framing_alone_stays_on_the_card_clip(card_job, fake_recut):  # noqa: F811
    assert _rerender(segments=[{"start": 12, "end": 30}], framing="track").json()["render_path"] == "fast"


def test_a_plain_clip_gets_no_card(job, fake_recut):  # noqa: F811
    _rerender(segments=OUTSIDE)
    assert fake_recut[0]["card"] is None


def test_the_card_reaches_the_renderer(tmp_path, monkeypatch):
    seen = {}

    def render_clip(_i, out, _f, **kwargs):
        seen.update(kwargs)
        open(out, "wb").close()
        return True

    monkeypatch.setattr(recut, "_main_attr", lambda _name: render_clip)
    recut.perform_recut(
        input_path="s.mp4", segments=[{"start": 0, "end": 5}], output_dir=str(tmp_path),
        clean_name="t.mp4", reframe=True, card="the card", runner=lambda cmd: open(cmd[-1], "wb").close())
    assert seen["card"] == "the card"


def test_the_preview_knows_where_the_card_is(card_job):
    preview = _request("GET", f"/api/clip/{JOB_ID}/0/edl").json()["preview"]
    boxes = _card().boxes()
    assert preview["card"]["radius"] == 12
    assert preview["card"]["window"]["y"] == boxes["window"].y
    assert preview["captions"]["source"] == preview["captions"]["clean"]


def test_the_dashboard_can_tell_a_card_clip(card_job):
    from silentshorts.api import app as core
    clips = json.loads(card_job["meta_path"].read_text())["shorts"]
    kept, _missing = core._clips_actually_rendered(JOB_ID, str(card_job["dir"]), "mytitle", clips)
    assert tweet_card.is_card(kept[0]["layout_ranges"])
    del core.jobs[JOB_ID]
    core._recover_jobs_from_disk()
    assert tweet_card.is_card(core.jobs[JOB_ID]["result"]["clips"][0]["layout_ranges"])


def test_scene_framing_is_refused_on_a_card(card_job):
    scenes = _request("GET", f"/api/clip/{JOB_ID}/0/scenes")
    apply = _request("POST", "/api/clip/reframe",
                     {"job_id": JOB_ID, "clip_index": 0, "crop_overrides": {"0": 0.5}})
    for resp in (scenes, apply):
        assert resp.status_code == 400 and "Tweet Card" in resp.json()["detail"]
