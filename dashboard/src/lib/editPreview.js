// The live preview of a clip edit: which file shows each moment of the clip,
// where the picture sits in the frame, and what the captions say. Pure, so the
// rules shared with the server (recut.py, reframe_v2.py) are tested on their own.
export const PREVIEW_FPS = 30;

// recut.RANGE_TOLERANCE: edges this close to the clean clip's range are inside it.
const RANGE_TOLERANCE = 0.05;
// reframe_v2.GENERAL_CONTENT_HEIGHT_RATIO.
const GENERAL_HEIGHT = 0.42;

export const toFrame = (t) => Math.round(t * PREVIEW_FPS);
export const totalOf = (segments) => segments.reduce((acc, s) => acc + (s.end - s.start), 0);

// Pixel size of the preview, for the job's output format.
export function previewSize(format, source) {
    if (format === 'square') return { width: 1080, height: 1080 };
    if (format === 'horizontal') return { width: source.width, height: source.height };
    return { width: 1080, height: 1920 };
}

// Cuts one segment at the edges of the clean clip's range: what is inside plays
// the clean file, what is outside can only come from the source.
function pieces(seg, range) {
    const lo = Math.max(seg.start, range.start);
    const hi = Math.min(seg.end, range.end);
    if (hi - lo <= RANGE_TOLERANCE) return [{ start: seg.start, end: seg.end, clean: false }];
    const from = lo - seg.start <= RANGE_TOLERANCE ? seg.start : lo;
    const to = seg.end - hi <= RANGE_TOLERANCE ? seg.end : hi;
    return [
        { start: seg.start, end: from, clean: false },
        { start: from, end: to, clean: true },
        { start: to, end: seg.end, clean: false },
    ].filter((p) => p.end > p.start);
}

// The clip as back-to-back spans, in frames: { from, frames, clean, start, at }.
// `start` is source time, `at` the time inside the file that shows it. `clean`
// needs a clean file and automatic framing, the same rule /api/clip/rerender uses.
export function planSpans({ segments, range, hasClean, framing, sourceOffset = 0 }) {
    const spans = [];
    let t = 0;
    for (const seg of segments) {
        const parts = hasClean && framing === 'auto'
            ? pieces(seg, range) : [{ start: seg.start, end: seg.end, clean: false }];
        for (const p of parts) {
            const from = toFrame(t);
            t += p.end - p.start;
            // Rounded on the running total, so errors never add up over a clip.
            const frames = toFrame(t) - from;
            if (frames <= 0) continue;
            const at = Math.max(0, p.start - (p.clean ? range.start : sourceOffset));
            const last = spans[spans.length - 1];
            // A split without a gap keeps playing instead of reloading the file.
            if (last && last.clean === p.clean
                && Math.abs(last.at + last.frames / PREVIEW_FPS - at) < 1 / PREVIEW_FPS) {
                last.frames += frames;
            } else {
                spans.push({ from, frames, clean: p.clean, start: p.start, at });
            }
        }
    }
    return spans;
}

// The transcript on the clip's timeline (recut.virtual_transcript).
export function captionsFor(words, segments) {
    const out = [];
    let t = 0;
    for (const seg of segments) {
        const length = seg.end - seg.start;
        for (const w of words) {
            if (w.e <= seg.start || w.s >= seg.end) continue;
            out.push({
                text: w.c ?? w.w,
                startMs: Math.round((Math.max(0, w.s - seg.start) + t) * 1000),
                endMs: Math.round((Math.min(length, w.e - seg.start) + t) * 1000),
            });
        }
        t += length;
    }
    return out;
}

// Stretches of the clip where the two speakers are stacked: captions sit on the
// seam there. `ranges` are on the clean file's timeline.
export function captionSeams(ranges, spans) {
    const out = [];
    for (const r of ranges.filter((x) => x.layout === 'split')) {
        for (const s of spans.filter((x) => x.clean)) {
            const start = Math.max(r.start, s.at);
            const end = Math.min(r.end, s.at + s.frames / PREVIEW_FPS);
            const shift = s.from / PREVIEW_FPS - s.at;
            if (end > start) out.push({ startMs: (start + shift) * 1000, endMs: (end + shift) * 1000, at: r.seam ?? 0.5 });
        }
    }
    return out;
}

// Where the source picture sits in the frame. `track` crops around `x` (the
// subject, as a fraction of the width); `wide` keeps the full width; `general`
// is the reframe engine's group-shot layout, a little larger than full width.
export function frameBox(layout, source, out, x = 0.5) {
    const ratio = source.width / source.height;
    if (layout === 'track') {
        const width = Math.max(out.width, out.height * ratio);
        const height = width / ratio;
        const left = Math.min(0, Math.max(out.width - width, out.width / 2 - x * width));
        return { left, top: (out.height - height) / 2, width, height };
    }
    const full = out.width / ratio;
    const height = layout === 'general' ? Math.max(out.height * GENERAL_HEIGHT, full) : full;
    const width = height * ratio;
    return { left: (out.width - width) / 2, top: (out.height - height) / 2, width, height };
}

// The samples of one span: a neighbour that ends elsewhere in the source says
// nothing about where the subject is here.
export const focusWithin = (points, start, end) => points.filter((p) => p.t >= start - 0.01 && p.t <= end + 0.01);

// The camera at source time `t`: the last sample at or before it.
export function focusAt(points, t) {
    let found = points[0];
    for (const p of points) {
        if (p.t > t) break;
        found = p;
    }
    return found ?? { x: 0.5, layout: 'track' };
}
