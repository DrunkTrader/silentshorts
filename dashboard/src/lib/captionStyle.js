// A caption look in /api/subtitle field names -> the props of the Remotion
// Subtitles layer, so every preview draws what the server burns.

// Preview animation of each burned effect. 'karaoke' in the preview is a box
// behind the active word, which is the 'highlight' effect.
export const EFFECT_TO_ANIMATION = { pop: 'pop', glow: 'word-highlight', highlight: 'karaoke', box: 'karaoke', none: 'none' };

// libass sizes text against PlayResY 288 (subtitles.generate_ass): one unit
// there is ~3.85 CSS px in the 1080x1920 preview, measured on burned frames.
const PREVIEW_PX_PER_UNIT = 3.85;

// Mirrors subtitles._luminance (Rec. 601).
const luminance = (hex) => {
    const m = /^#?([0-9a-fA-F]{6})$/.exec(hex || '');
    if (!m) return 1;
    const [r, g, b] = [0, 2, 4].map((i) => parseInt(m[1].slice(i, i + 2), 16));
    return (0.299 * r + 0.587 * g + 0.114 * b) / 255;
};

export function subtitleConfig(look, captions, { height = 1920, seams } = {}) {
    const scale = height / 1920;
    const karaoke = look.style === 'karaoke';
    return {
        captions,
        seams,
        position: look.position,
        bottom: look.margin_bottom,
        maxWidth: look.max_width,
        maxChars: look.max_chars ?? 20,
        maxWords: look.max_words ?? undefined,
        maxDurationMs: (look.max_duration ?? 2) * 1000,
        style: {
            fontFamily: look.font_name,
            fontSize: Math.round(look.font_size * 0.85 * PREVIEW_PX_PER_UNIT * scale),
            fontColor: look.font_color,
            // The classic look has one colour for the whole line.
            highlightColor: karaoke ? look.highlight_color : look.font_color,
            borderColor: look.border_color,
            borderWidth: look.border_width * 1.5 * scale,
            bgColor: look.bg_color ?? '#000000',
            bgOpacity: look.bg_opacity ?? 0,
            animation: karaoke ? (EFFECT_TO_ANIMATION[look.effect] || 'none') : 'none',
            baseOpacity: karaoke ? look.base_opacity : 1,
            uppercase: karaoke && look.uppercase,
            reveal: karaoke && !!look.reveal,
            shadow: karaoke ? look.shadow || 0 : 0,
            // Text on the active-word box: black on a light box, as burned.
            highlightTextColor: luminance(look.highlight_color) > 0.6 ? '#000000' : look.font_color,
        },
    };
}
