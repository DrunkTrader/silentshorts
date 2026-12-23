"""What the clip editor needs to play an edit before it is rendered.

The browser puts the preview together from two files already on disk: the clean
framed clip, which is what a fast recut is cut from, and the source video. This
module supplies what it cannot work out from those: the captions a re-render
would burn, and where the subject stands in material that was never framed.
"""
import os
from dataclasses import asdict

from silentshorts.layouts import layout_ranges, tweet_card, tweet_card_fonts
from silentshorts.render import subtitles

FOCUS_STEP_SECONDS = 1.0
FOCUS_MAX_SAMPLES = 60
CROP_ASPECT = 9 / 16          # only sets how far the subject moves before the camera does
FOCUS_WIDTH = 640            # the reframe engine analyses at this width too
# reframe picks a layout from the average face count (analyze_scenes_strategy).
TRACK_FACES = (0.5, 1.2)
SAFE_ZONE = 0.25             # of the crop width, as in SmoothedCameraman


# --- captions ---------------------------------------------------------------

def _auto_look():
    style = subtitles.auto_caption_style(os.environ.get("AUTO_CAPTION_PRESET"))
    return {"position": style.pop("alignment"), **style}


def _card_look(cfg):
    args = tweet_card.caption_kwargs(cfg)
    return {
        **_auto_look(), "font_size": args["fontsize"], "shadow": 0, "base_opacity": 1.0,
        "reveal": False,
        "font_name": tweet_card_fonts.resolve("caption", cfg.captions.font).ass_family,
        # The burn keeps 10 units free on each side.
        "max_width": round(1 - 20 / args["play_res_x"], 4),
        "margin_bottom": round(args["margin_v"] / tweet_card.ASS_PLAY_RES_Y, 4),
        **{k: args[k] for k in ("font_color", "highlight_color", "border_color", "border_width",
                                "effect", "uppercase", "max_chars", "max_words")},
    }


def caption_looks(clip, ranges, card=None):
    """``{"clean", "source"}``: the caption look a re-render burns when it cuts
    the clean clip, and when it goes back to the source (which draws ``card``
    again, or has none). None means that render ships without captions."""
    if clip.get("caption_style"):
        return {"clean": clip["caption_style"], "source": clip["caption_style"]}
    if os.environ.get("AUTO_CAPTIONS", "1").strip() == "0":
        return {"clean": None, "source": None}
    look = _auto_look()
    config = tweet_card.config_for(ranges)
    return {"clean": _card_look(config) if config else look,
            "source": _card_look(card.config) if card else look}


def caption_words(clip, transcript):
    """The transcript as a re-render captions it: a look chosen in the modal
    burns the stored words, the automatic one rewrites them first."""
    return transcript if clip.get("caption_style") else subtitles.auto_caption_transcript(transcript)


def edl_block(clip, card, clean_path, clean_url, output_format):
    """The ``preview`` part of the clip editor's recipe, minus the words.
    ``card``: the Tweet Card a re-render from the source draws again, if any."""
    has_clean = os.path.exists(clean_path)
    ranges = layout_ranges.read(clean_path) if has_clean else []
    return {
        "clean_url": clean_url if has_clean else None,
        "output_format": output_format,
        "layout_ranges": ranges,
        "captions": caption_looks(clip, ranges, card),
        "card": {"radius": card.config.window.corner_radius,
                 **{k: asdict(v) for k, v in card.boxes().items() if k in ("card", "window")}}
                if card else None,
    }


def frame_size(path):
    """``{"width", "height"}`` of a video, empty when it cannot be read."""
    import cv2
    cap = cv2.VideoCapture(path)
    try:
        width, height = (int(cap.get(p)) for p in (cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT))
        return {"width": width, "height": height} if width > 0 and height > 0 else {}
    finally:
        cap.release()


# --- framing ----------------------------------------------------------------

def plan_focus(samples, crop_fraction):
    """``samples``: ``(t, [(face centre as a fraction of the width, size), ...])``.
    Returns ``[{"t", "x", "layout"}, ...]``: a camera that holds still until the
    subject leaves the safe zone, and the layout the face count points to."""
    counts = [len(faces) for _t, faces in samples]
    centres = [max(faces, key=lambda f: f[1])[0] if faces else None for _t, faces in samples]
    x = next((c for c in centres if c is not None), 0.5)
    low, high = TRACK_FACES
    points = []
    for i, (t, _faces) in enumerate(samples):
        if centres[i] is not None and abs(centres[i] - x) > SAFE_ZONE * crop_fraction:
            x = centres[i]
        near = counts[max(0, i - 1):i + 2]
        track = low <= sum(near) / len(near) <= high
        points.append({"t": round(t, 3), "x": round(x, 4), "layout": "track" if track else "general"})
    return points


def focus_points(path, start, end, offset):
    """Sample ``[start, end]`` (source time; the file begins at ``offset``)."""
    import cv2
    from silentshorts.layouts import frame_sampler
    from silentshorts.pipeline import main as pipeline
    cap = cv2.VideoCapture(path)
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        width, height = (cap.get(p) for p in (cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT))
        count = max(1, min(FOCUS_MAX_SAMPLES, int((end - start) / FOCUS_STEP_SECONDS) + 1))
        times = [start + (end - start) * (i + 0.5) / count for i in range(count)]
        samples = []
        frames = frame_sampler.read_at(cap, [max(0, int((t - offset) * fps)) for t in times])
        for t, frame in zip(times, frames):
            faces = []
            if frame is not None:
                if frame.shape[1] > FOCUS_WIDTH:
                    frame = cv2.resize(frame, (FOCUS_WIDTH, round(frame.shape[0] * FOCUS_WIDTH / frame.shape[1])))
                faces = [((x + w / 2) / frame.shape[1], w * h)
                         for x, _y, w, h in (c["box"] for c in pipeline.detect_face_candidates(frame))]
            samples.append((t, faces))
        crop = min(1.0, height * CROP_ASPECT / width) if width and height else 1.0
        return plan_focus(samples, crop)
    finally:
        cap.release()
