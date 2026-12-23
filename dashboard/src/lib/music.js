// Background music: the pure parts. The server's side is render/music.py, where a
// clip with music is `music_<13 digits>_<file>` next to `<file>`, which has none.

export const DEFAULT_VOLUME = 10;

const MUSIC_PREFIX = /^music_\d{13}_/;

export const stripMusic = (name) => (name || '').replace(MUSIC_PREFIX, '');

export const stripMusicFromUrl = (url) => (url || '').replace(/[^/]*$/, stripMusic);

// The clean clip under every burned layer, for previews composited on top of it.
export function stripBurns(name) {
    let f = name || '', prev;
    do {
        prev = f;
        f = stripMusic(f).replace(/^subtitled_\d+_/, '').replace(/^hooked_\d+_/, '').replace(/^hook_/, '');
    } while (f !== prev);
    return f;
}

// True when the server file carries something a render over the clean clip would lose.
export const hasServerLayers = (name) => /(^|_)(subtitled|hook|hooked|music_\d{13})_/.test(name || '');

// Any typed or remembered value as a whole-or-decimal percentage in 1..100.
export function clampVolume(value) {
    const n = Number(value);
    if (value === '' || value == null || !Number.isFinite(n)) return DEFAULT_VOLUME;
    return Math.min(100, Math.max(1, n));
}

// What an <audio> must be set to so the preview sounds like the rendered clip.
export const previewGain = (gainDb, percent) => Math.min(1, 10 ** ((gainDb || 0) / 20) * percent / 100);

// The /api/process fields: none at all without a track.
export const musicFields = ({ musicId, musicVolume }) => (musicId
    ? { music_id: musicId, music_volume: clampVolume(musicVolume) }
    : { music_id: null, music_volume: null });

// The /api/clip/music body. No track: remove. The clip's own track: volume alone,
// which still works once the track has left the library.
export function clipMusicBody(jobId, index, current, trackId, volume) {
    const body = { job_id: jobId, clip_index: index };
    if (!trackId) return body;
    if (current?.id !== trackId) body.music_id = trackId;
    body.volume = clampVolume(volume);
    return body;
}
