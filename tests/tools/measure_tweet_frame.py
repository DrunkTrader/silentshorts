"""Measure the Tweet Card in a rendered 1080x1920 frame from its pixels and
compare it with the box model.

    python tests/tools/measure_tweet_frame.py frame.png [config.json] [--solid]

The card is the connected near-black region, the window the biggest
non-black region inside it, the headline the ink between header and window.
--solid says the window holds a flat colour (no captions), so the watermark is
the ink that differs from it. Exits 1 when the card or window is more than
TOLERANCE px from the model."""
import json
import sys

import cv2
import numpy as np

TOLERANCE = 6
BLACK = 12


def _bbox(mask, ox=0, oy=0):
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    return (int(xs.min()) + ox, int(ys.min()) + oy, int(xs.max()) + 1 + ox, int(ys.max()) + 1 + oy)


def measure(img, model, solid=False):
    card_box = model["card"]
    black = (img.max(axis=2) <= BLACK).astype(np.uint8)
    _n, labels, stats, _c = cv2.connectedComponentsWithStats(black, connectivity=4)
    label = labels[card_box.y + 3, card_box.x + 3]
    x, y, w, h = stats[label][:4]
    out = {"card": (int(x), int(y), int(x + w), int(y + h))}
    cx0, cy0, cx1, cy1 = out["card"]
    inner = (img[cy0:cy1, cx0:cx1].max(axis=2) > BLACK).astype(np.uint8)
    _n, lab, st, _c = cv2.connectedComponentsWithStats(inner, connectivity=4)
    big = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    wx, wy, ww, wh = st[big][:4]
    out["window"] = (int(wx) + cx0, int(wy) + cy0, int(wx + ww) + cx0, int(wy + wh) + cy0)
    top, bottom = cy0 + model["header"].h + 2, out["window"][1]
    band = inner[top - cy0:bottom - cy0]
    out["headline"] = _bbox(band, cx0, top)
    if solid:
        x0, y0, x1, y1 = out["window"]
        pad = 4
        crop = img[y0 + pad:y1 - pad, x0 + pad:x1 - pad].astype(int)
        fill = np.median(crop.reshape(-1, 3), axis=0)
        out["watermark"] = _bbox(np.abs(crop - fill).max(axis=2) > 30, x0 + pad, y0 + pad)
    return out


def compare(measured, model):
    rows = []
    for name, got in measured.items():
        box = model[name]
        want = (box.x, box.y, box.right, box.bottom)
        if got is None:
            rows.append((name, None, want, None, False))
            continue
        delta = tuple(g - w for g, w in zip(got, want))
        if name in ("card", "window"):
            ok = all(abs(d) <= TOLERANCE for d in delta)
        else:
            ok = (got[0] >= want[0] - TOLERANCE and got[1] >= want[1] - TOLERANCE
                  and got[2] <= want[2] + TOLERANCE and got[3] <= want[3] + TOLERANCE)
        rows.append((name, got, want, delta, ok))
    return rows


def main(argv):
    from silentshorts.layouts import tweet_card, tweet_card_config
    args = [a for a in argv if not a.startswith("--")]
    config = tweet_card_config.parse(json.load(open(args[1])) if len(args) > 1 else {})
    model = tweet_card.boxes(config)
    img = cv2.imread(args[0])
    rows = compare(measure(img, model, "--solid" in argv), model)
    for name, got, want, delta, ok in rows:
        print(f"{name:9s} measured={got} model={want} delta={delta} {'ok' if ok else 'OFF'}")
    return 0 if all(r[4] for r in rows if r[0] in ("card", "window")) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
