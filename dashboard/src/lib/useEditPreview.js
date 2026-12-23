import { useEffect, useMemo, useRef, useState } from 'react';
import { getApiUrl } from '../config';
import { apiJson } from './api';
import { subtitleConfig } from './captionStyle';
import { PREVIEW_FPS, captionSeams, captionsFor, planSpans, previewSize, toFrame, totalOf } from './editPreview';

const FOCUS_DEBOUNCE_MS = 400;
const FALLBACK_SOURCE = { width: 1920, height: 1080 };

// The live preview of an edit: `composition` for <EditPreview>, or null when
// neither the clean clip nor the source is on the server, and what to tell the
// user about how close to the render it is.
export function useEditPreview({ jobId, clipIndex, edl, segments, framing, captions }) {
    const [focus, setFocus] = useState([]);
    const [pending, setPending] = useState(false);
    const [error, setError] = useState(null);
    const asked = useRef(new Map());

    // A card the server can draw again; clips made before it was recorded have none.
    const card = edl?.preview.card;
    const hasCard = !!edl?.preview.layout_ranges.some((r) => r.layout === 'tweet_card');
    const spans = useMemo(() => {
        if (!edl || !segments.length) return [];
        const { preview, source, canonical_range: range } = edl;
        const plan = (hasClean) => planSpans({
            segments, range, framing, hasClean, sourceOffset: source.offset,
        });
        const planned = plan(!!preview.clean_url);
        // Without it a render from the source has no card anywhere, not only outside the range.
        return hasCard && !card && planned.some((s) => !s.clean) ? plan(false) : planned;
    }, [edl, segments, framing, hasCard, card]);

    const format = edl?.preview.output_format;
    // Which source stretches need the subject located, as a stable key.
    const wanted = useMemo(() => (
        !edl?.source.available || framing === 'full' || format === 'horizontal' || card ? ''
            : spans.filter((s) => !s.clean)
                .map((s) => `${s.start.toFixed(2)}-${(s.start + s.frames / PREVIEW_FPS).toFixed(2)}`).join(',')
    ), [edl, spans, framing, format, card]);

    useEffect(() => {
        setError(null);
        if (!wanted) { setPending(false); return undefined; }
        let stale = false;
        const timer = setTimeout(async () => {
            setPending(true);
            try {
                const found = await Promise.all(wanted.split(',').map((key) => {
                    const [start, end] = key.split('-');
                    if (!asked.current.has(key)) {
                        const request = apiJson(`/api/clip/${jobId}/${clipIndex}/focus?start=${start}&end=${end}`);
                        request.catch(() => asked.current.delete(key));
                        asked.current.set(key, request);
                    }
                    return asked.current.get(key);
                }));
                if (!stale) setFocus(found.flatMap((f) => f.points).sort((a, b) => a.t - b.t));
            } catch (e) {
                if (!stale) setError(e.detail || e.message || 'could not locate the subject');
            } finally {
                if (!stale) setPending(false);
            }
        }, FOCUS_DEBOUNCE_MS);
        return () => { stale = true; clearTimeout(timer); };
    }, [wanted, jobId, clipIndex]);

    const fromSource = spans.some((s) => !s.clean);

    const composition = useMemo(() => {
        if (!spans.length || (fromSource && !edl.source.available)) return null;
        const source = edl.source.width ? { width: edl.source.width, height: edl.source.height } : FALLBACK_SOURCE;
        const size = previewSize(format, source);
        const { clean_url: cleanUrl, captions: looks, layout_ranges: ranges } = edl.preview;
        // One segment outside the clean clip sends the whole render to the source.
        const look = captions && (fromSource ? looks.source : looks.clean);
        return {
            size,
            frames: toFrame(totalOf(segments)),
            props: {
                spans,
                cleanUrl: cleanUrl && getApiUrl(cleanUrl),
                sourceUrl: edl.source.url && getApiUrl(edl.source.url),
                source,
                framing: format === 'horizontal' ? 'track' : framing,
                focus,
                card,
                keep: (look && edl.source.subtitle_band) || 1,
                subtitles: look ? subtitleConfig(look, captionsFor(edl.words, segments), {
                    height: size.height, seams: captionSeams(ranges, spans),
                }) : null,
            },
        };
    }, [edl, spans, fromSource, segments, framing, captions, focus, format, card]);

    return {
        composition,
        pending,
        error,
        // Framing of material no render has seen is estimated.
        estimated: fromSource && !card && framing !== 'full' && format !== 'horizontal',
        losesCard: fromSource && hasCard && !card,
    };
}
