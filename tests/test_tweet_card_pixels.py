import os
import shutil
import sys

import pytest

from silentshorts.layouts import tweet_card as t
from silentshorts.layouts import tweet_card_config as cfg
from silentshorts.paths import PROJECT_ROOT

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
pytest.importorskip("PIL")
sys.path.insert(0, os.path.join(PROJECT_ROOT, "tests", "tools"))
import measure_tweet_frame as measure  # noqa: E402

pytestmark = pytest.mark.skipif(
    not shutil.which("npx") or not os.path.isdir(os.path.join(PROJECT_ROOT, "remotion", "node_modules")),
    reason="remotion is not installed")

CASES = {
    "default": {},
    "date_on_no_stats": {"date": {"enabled": True}, "stats": {"enabled": False}},
    "no_footer_no_icons": {"footer": {"enabled": False}, "icons": {"enabled": False}},
    "short_window": {"window": {"height": 320}},
}


@pytest.mark.parametrize("name", CASES)
def test_rendered_card_matches_the_box_model(name, tmp_path):
    from PIL import Image
    config = cfg.parse({**CASES[name], "profile": {"name": "Pixel Check"}})
    card = t.Card(config, "a headline long enough to need two lines in the card", "px")
    png = str(tmp_path / "card.png")
    t.render_card_png(card.props(), png)
    frame = Image.new("RGBA", (t.FRAME_W, t.FRAME_H), (30, 60, 130, 255))
    with Image.open(png) as overlay:
        frame.alpha_composite(overlay.convert("RGBA"))
    img = cv2.cvtColor(np.array(frame.convert("RGB")), cv2.COLOR_RGB2BGR)
    model = card.boxes()
    rows = measure.compare(measure.measure(img, model, solid=True), model)
    for row in rows:
        assert row[4], row


def _ink_runs(rows):
    runs, start = [], None
    for i, on in enumerate(rows):
        if on and start is None:
            start = i
        if not on and start is not None:
            runs.append((start, i))
            start = None
    return runs + ([(start, len(rows))] if start is not None else [])


@pytest.mark.parametrize("text", [
    "SINTEL FOUND THE DRAGON AND NOBODY WAS READY FOR WHAT CAME NEXT",
    "HE LOST EVERYTHING BUT KEPT ONE PROMISE",
])
def test_headline_lines_keep_air_between_them_and_stay_in_the_box(text, tmp_path):
    from PIL import Image
    config = cfg.parse({"headline": {"emoji": "", "highlight": "none"}})
    card = t.Card(config, text, "px")
    png = str(tmp_path / "card.png")
    t.render_card_png(card.props(), png)
    box = card.boxes()["headline"]
    with Image.open(png) as overlay:
        rgba = np.array(overlay.convert("RGBA"))
    band = rgba[box.y - 20:box.bottom + 20, box.x:box.right]
    ink = (band[..., 3] > 128) & (band[..., :3].min(axis=2) > 200)
    runs = _ink_runs(ink.any(axis=1))
    assert len(runs) == 2, runs
    cap = runs[0][1] - runs[0][0]
    pitch = runs[1][0] - runs[0][0]
    assert 1.25 <= pitch / cap <= 1.75, (cap, pitch)
    assert runs[0][0] >= 20 and runs[1][1] <= box.h + 20
