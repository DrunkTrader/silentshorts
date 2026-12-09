import os
import re
import shutil
import subprocess

import pytest

from silentshorts.layouts import tweet_card as t
from silentshorts.layouts import tweet_card_config as cfg
from silentshorts.paths import PROJECT_ROOT
from silentshorts.render import subtitles

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")

WORDS = ("WHAT", "BRINGS", "YOU", "TO", "THE", "LAND")
TRANSCRIPT = {"segments": [{"words": [
    {"word": w, "start": 0.2 + i * 0.4, "end": 0.55 + i * 0.4} for i, w in enumerate(WORDS)]}]}
SLACK_PX = 2


def _ass(config, tmp_path):
    out = str(tmp_path / "caps.ass")
    with t.caption_fonts(config) as (font_name, fonts_dir):
        args = {**t.caption_kwargs(config), "font_name": font_name}
        assert subtitles.generate_ass(TRANSCRIPT, 0.0, 3.0, out, **args)
    return out, fonts_dir or os.path.join(PROJECT_ROOT, "fonts")


def _events(path):
    text = open(path, encoding="utf-8-sig").read()
    found = re.findall(r"^Dialogue: \d+,([\d:.]+),([\d:.]+),[^,]*,[^,]*,\d+,\d+,\d+,[^,]*,(.*)$", text, re.M)
    sec = lambda s: sum(float(p) * m for p, m in zip(s.split(":"), (3600, 60, 1)))
    return [(sec(a), sec(b), re.sub(r"\{[^}]*\}", "", body)) for a, b, body in found]


def _frame(ass, fonts_dir, at, background):
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x{background}:s=1080x1920:d=3:r=25",
           "-vf", f"ass=filename={ass}:fontsdir={fonts_dir}", "-ss", f"{at}", "-frames:v", "1",
           "-f", "image2pipe", "-vcodec", "png", "-"]
    png = subprocess.run(cmd, check=True, capture_output=True, timeout=120).stdout
    return cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR).astype(int)


def _bbox(mask):
    ys, xs = np.nonzero(mask)
    return xs.min(), ys.min(), xs.max() + 1, ys.max() + 1


def _ink(img, background):
    bg = np.array([int(background[i:i + 2], 16) for i in (4, 2, 0)])
    return np.abs(img - bg).max(axis=2) > 24


@pytest.fixture(scope="module")
def default_ass(tmp_path_factory):
    return _ass(cfg.TweetCardConfig(), tmp_path_factory.mktemp("caps"))


def test_one_caption_event_is_live_at_a_time(default_ass):
    events = _events(default_ass[0])
    assert events
    for i, (a0, a1, _) in enumerate(events):
        for b0, b1, _ in events[i + 1:]:
            assert a1 <= b0 + 1e-6 or b1 <= a0 + 1e-6
    for _, _, body in events:
        assert body.count("WHAT") <= 1 and body.count("BRINGS") <= 1


@pytest.mark.parametrize("background", ["808080", "ffffff", "000000"])
def test_caption_pixels_stay_inside_the_caption_area_and_the_window(default_ass, background):
    ass, fonts_dir = default_ass
    config = cfg.TweetCardConfig()
    boxes = t.boxes(config)
    area, win = boxes["captions_area"], boxes["window"]
    for start, end, _ in _events(ass)[:6:2]:
        img = _frame(ass, fonts_dir, (start + end) / 2, background)
        x0, y0, x1, y1 = _bbox(_ink(img, background))
        assert x0 >= area.x - SLACK_PX and x1 <= area.right + SLACK_PX, (x0, x1, area)
        assert y0 >= area.y - SLACK_PX and y1 <= area.bottom + SLACK_PX, (y0, y1, area)
        assert x0 >= win.x and x1 <= win.right and y0 >= win.y and y1 <= win.bottom


def test_the_outline_is_an_even_ring_not_a_blob(default_ass):
    ass, fonts_dir = default_ass
    start, end, _ = _events(ass)[0]
    img = _frame(ass, fonts_dir, (start + end) / 2, "808080")
    fill = (img.min(axis=2) > 235)
    fx0, fy0, fx1, fy1 = _bbox(fill)
    ox0, oy0, ox1, oy1 = _bbox(_ink(img, "808080"))
    pads = [fx0 - ox0, ox1 - fx1, fy0 - oy0, oy1 - fy1]
    assert max(pads) - min(pads) <= 4, pads
    assert max(pads) <= 0.4 * (fy1 - fy0), pads


def test_an_oversized_outline_is_what_drew_the_ghost_line(tmp_path):
    config = cfg.parse({"captions": {"outline_width": 4}})
    ass, fonts_dir = _ass(config, tmp_path)
    start, end, _ = _events(ass)[0]
    img = _frame(ass, fonts_dir, (start + end) / 2, "808080")
    area = t.boxes(config)["captions_area"]
    _x0, y0, _x1, y1 = _bbox(_ink(img, "808080"))
    assert y0 < area.y - SLACK_PX or y1 > area.bottom + SLACK_PX


SOURCES = {
    "16_9": "color=c=0x3060a0:s=1280x720:r=25:d=3",
    "2.35_letterboxed": "color=c=0x3060a0:s=1280x720:r=25:d=3,drawbox=y=0:w=iw:h=87:c=black:t=fill,"
                        "drawbox=y=ih-87:w=iw:h=87:c=black:t=fill",
}


@pytest.mark.parametrize("source", SOURCES.values(), ids=SOURCES.keys())
def test_captions_sit_in_the_window_over_the_clip(source, tmp_path):
    config = cfg.TweetCardConfig()
    boxes = t.boxes(config)
    ass, fonts_dir = _ass(config, tmp_path)
    graph = t.filtergraph(boxes["window"]).replace("[mid][1:v]overlay=0:0:format=auto,format=yuv420p[v]",
                                                    "[mid]format=yuv420p[v]")
    start, end, _ = _events(ass)[0]
    out = str(tmp_path / "f.png")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source,
                    "-filter_complex", graph + f";[v]ass=filename={ass}:fontsdir={fonts_dir}[o]",
                    "-map", "[o]", "-ss", f"{(start + end) / 2}", "-frames:v", "1", out],
                   check=True, capture_output=True, timeout=180)
    img = cv2.imread(out).astype(int)
    window = boxes["window"]
    white = img.min(axis=2) > 235
    outside = white.copy()
    outside[window.y:window.bottom, window.x:window.right] = False
    assert not outside.any()
    x0, y0, x1, y1 = _bbox(white[window.y:window.bottom, window.x:window.right])
    area = boxes["captions_area"]
    assert window.y + y0 >= area.y - SLACK_PX and window.y + y1 <= area.bottom + SLACK_PX
