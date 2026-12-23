"""The clip editor's live preview: what /edl tells the browser, and /focus."""
import json

import pytest

pytest.importorskip("silentshorts.api.app")
from silentshorts.api import app as core  # noqa: E402
from silentshorts.api import live_preview  # noqa: E402
from silentshorts.layouts import layout_ranges, tweet_card  # noqa: E402
from test_rerender_endpoint import JOB_ID, _request, job  # noqa: E402,F401


def _edl():
    return _request("GET", f"/api/clip/{JOB_ID}/0/edl").json()


def _edit_meta(job, **clip):  # noqa: F811
    meta = json.loads(job["meta_path"].read_text())
    meta["shorts"][0].update(clip)
    job["meta_path"].write_text(json.dumps(meta))
    return meta


def test_edl_points_at_the_clean_clip_not_the_captioned_one(job):  # noqa: F811
    _edit_meta(job, video_url=f"/videos/{JOB_ID}/subtitled_1_mytitle_clip_1.mp4")
    preview = _edl()["preview"]
    assert preview["clean_url"] == f"/videos/{JOB_ID}/mytitle_clip_1.mp4"
    assert preview["output_format"] == "auto"


def test_no_clean_clip_means_the_source_is_used(job):  # noqa: F811
    (job["dir"] / "mytitle_clip_1.mp4").unlink()
    assert _edl()["preview"]["clean_url"] is None


def test_looks_follow_what_a_rerender_burns(monkeypatch):
    monkeypatch.delenv("AUTO_CAPTIONS", raising=False)
    monkeypatch.delenv("AUTO_CAPTION_PRESET", raising=False)
    auto = live_preview.caption_looks({}, [])
    assert auto["clean"] == auto["source"]
    assert (auto["clean"]["font_name"], auto["clean"]["position"]) == ("Anton", "bottom")
    chosen = {"style": "classic", "font_name": "Verdana"}
    assert live_preview.caption_looks({"caption_style": chosen}, []) == {"clean": chosen, "source": chosen}
    monkeypatch.setenv("AUTO_CAPTIONS", "0")
    assert live_preview.caption_looks({}, []) == {"clean": None, "source": None}


def test_card_captions_only_apply_to_the_clean_clip():
    looks = live_preview.caption_looks({}, [{"start": 0, "end": 5, "layout": tweet_card.LAYOUT_NAME}])
    assert looks["clean"]["margin_bottom"] == pytest.approx(tweet_card.caption_margin_v() / 288, abs=1e-3)
    assert "margin_bottom" not in looks["source"]


def test_layout_ranges_come_from_the_clean_clip(job):  # noqa: F811
    layout_ranges.write(str(job["dir"] / "mytitle_clip_1.mp4"), [(0, 4, "SPLIT")])
    assert _edl()["preview"]["layout_ranges"] == [{"start": 0.0, "end": 4.0, "layout": "split"}]


def test_words_carry_the_caption_spelling_only_where_it_differs(job, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FEATURE_PROFANITY_MASK", "1")
    monkeypatch.setenv("PROFANITY_EXTRA", "world")
    assert [w.get("c") for w in _edl()["words"]] == [None, "w****", None]
    # A look picked in the modal burns the stored words.
    _edit_meta(job, caption_style={"style": "classic"})
    assert not any("c" in w for w in _edl()["words"])


@pytest.mark.parametrize("query, status", [
    ("start=5&end=5", 400), ("start=-1&end=5", 400), ("start=0&end=999", 400)])
def test_focus_rejects_bad_ranges(job, query, status):  # noqa: F811
    assert _request("GET", f"/api/clip/{JOB_ID}/0/focus?{query}").status_code == status


def test_focus_samples_the_source(job, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(live_preview, "focus_points", lambda *a: calls.append(a) or [{"t": 1}])
    resp = _request("GET", f"/api/clip/{JOB_ID}/0/focus?start=0&end=5")
    assert resp.json() == {"points": [{"t": 1}]}
    assert calls == [(str(job["dir"] / "src.mp4"), 0.0, 5.0, 0.0)]


def test_focus_without_a_source_is_a_409(job):  # noqa: F811
    (job["dir"] / "src.mp4").unlink()
    assert _request("GET", f"/api/clip/{JOB_ID}/0/focus?start=0&end=5").status_code == 409
    assert JOB_ID in core.jobs


def test_camera_holds_until_the_subject_leaves_the_safe_zone():
    one = lambda x: [(x, 10)]  # noqa: E731
    points = live_preview.plan_focus([(0, one(.30)), (1, one(.33)), (2, one(.70)), (3, [])], 0.316)
    assert [p["x"] for p in points] == [.30, .30, .70, .70]


def test_the_largest_face_leads_and_the_face_count_picks_the_layout():
    group = [(.2, 5), (.8, 50)]
    points = live_preview.plan_focus([(t, group) for t in range(3)], 0.316)
    assert {(p["x"], p["layout"]) for p in points} == {(.8, "general")}
    assert {p["layout"] for p in live_preview.plan_focus([(t, []) for t in range(3)], 0.3)} == {"general"}
    # One missed detection does not flip the layout.
    seen = [[(.5, 1)], [(.5, 1)], [], [(.5, 1)], [(.5, 1)]]
    assert {p["layout"] for p in live_preview.plan_focus(list(enumerate(seen)), 0.3)} == {"track"}


def test_the_waveform_can_ask_for_the_size_of_the_source(job):  # noqa: F811
    resp = _request("HEAD", f"/api/source/{JOB_ID}")
    assert (resp.status_code, resp.headers["content-length"], resp.content) == (200, "6", b"")
