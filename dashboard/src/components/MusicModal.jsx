import { useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { getApiUrl } from '../config';
import { apiJson } from '../lib/api';
import { clipMusicBody, DEFAULT_VOLUME, previewGain, stripMusic } from '../lib/music';
import { useMusicLibrary, usePauseOnOtherSound } from '../lib/useMusicLibrary';
import MusicPicker from './MusicPicker';
import Modal from './ui/Modal';

// iOS ignores a page's volume, so the mix cannot be previewed there.
const canSetVolume = () => {
    const a = document.createElement('audio');
    a.volume = 0.5;
    return a.volume === 0.5;
};

// The clip without music, with the track under it at the chosen level. No render:
// an <audio> follows the video, looped the way the server loops it.
function Preview({ src, fallbackSrc, track, volume }) {
    const videoRef = useRef(null);
    const audioRef = useRef(null);
    const [failed, setFailed] = useState(false);
    const [mixable] = useState(canSetVolume);
    const audioSrc = track && !track.gone && !failed && mixable
        ? getApiUrl(`/api/music/${track.id}/audio`) : undefined;

    usePauseOnOtherSound(videoRef, audioRef);

    const level = () => {
        const v = videoRef.current, a = audioRef.current;
        a.volume = previewGain(track?.gain_db, volume) * v.volume;
        a.muted = v.muted;
    };
    useEffect(level);

    // Where the track is at this point of the clip; corrects only a real drift.
    const align = (slack = 0) => {
        const v = videoRef.current, a = audioRef.current;
        if (!a.duration) return;
        const at = v.currentTime % a.duration;
        const off = Math.abs(a.currentTime - at);
        if (Math.min(off, a.duration - off) > slack) a.currentTime = at;
    };
    const follow = () => {
        const v = videoRef.current, a = audioRef.current;
        if (!a.getAttribute('src') || v.paused) return;
        align(0.05);
        a.play().catch(() => {});
    };
    const hold = () => audioRef.current.pause();

    useEffect(() => {
        const audio = audioRef.current;
        if (!audioSrc) audio.pause();
        return () => audio.pause();
    }, [audioSrc]);

    return (
        <div className="space-y-2">
            <video
                ref={videoRef}
                src={failed ? fallbackSrc : src}
                controls
                playsInline
                preload="metadata"
                aria-label="Preview"
                className="w-full max-h-[34vh] sm:max-h-[56vh] bg-black rounded-input object-contain"
                onError={() => setFailed(true)}
                onPlaying={follow}
                onPause={hold}
                onWaiting={hold}
                onEnded={hold}
                onSeeked={() => align()}
                onTimeUpdate={() => { if (!videoRef.current.paused) align(0.3); }}
                onRateChange={() => { audioRef.current.playbackRate = videoRef.current.playbackRate; }}
                onVolumeChange={level}
            />
            <audio ref={audioRef} src={audioSrc} loop preload="auto" onLoadedMetadata={follow} />
            {track && (
                <p className="text-[11px] leading-relaxed text-muted">
                    {failed ? 'The clip without music is no longer on the server, so this cannot be previewed.'
                        : !mixable ? 'This device does not let a page set loudness, so the music is not previewed.'
                            : track.gone ? 'This track is no longer in the library, so it is not previewed.'
                                : 'Play the preview to hear the mix. Volume changes apply at once.'}
                </p>
            )}
        </div>
    );
}

// Music of one finished clip. `file` is the clip's current server file, which can
// be newer than clip.video_url. `onApplied(index, answer)` reports every change.
export default function MusicModal({ jobId, index, file, clips, unsavedPreview, onApplied, onClose }) {
    const clip = clips[index];
    const current = clip.music || null;
    const library = useMusicLibrary();
    const [trackId, setTrackId] = useState(current?.id || '');
    const [volume, setVolume] = useState(current?.volume ?? DEFAULT_VOLUME);
    const [busy, setBusy] = useState(null); // {label}
    const [error, setError] = useState('');

    const inLibrary = library.tracks?.find((t) => t.id === trackId);
    const track = inLibrary
        || (library.tracks && trackId && trackId === current?.id ? { ...current, gone: true } : null);

    const dir = (clip.video_url || '').replace(/[^/]*$/, '');

    const request = async (i, body) => {
        const data = await apiJson('/api/clip/music', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        onApplied(i, data);
    };

    const applyOne = async (body, label) => {
        setBusy({ label });
        setError('');
        try {
            await request(index, body);
            onClose();
        } catch (e) {
            setError(e.detail || 'The music could not be changed.');
            setBusy(null);
        }
    };

    // One request after the other. Always with the track id: another clip may
    // have no music, or another track.
    const applyAll = async () => {
        setError('');
        let failed = 0, reason = '';
        for (let i = 0; i < clips.length; i++) {
            setBusy({ label: `${i + 1} of ${clips.length}` });
            try {
                await request(i, clipMusicBody(jobId, i, null, trackId, volume));
            } catch (e) {
                failed += 1;
                reason = e.detail || 'The music could not be changed.';
            }
        }
        if (!failed) { onClose(); return; }
        setError(`${failed} of ${clips.length} clips could not be changed. ${reason}`);
        setBusy(null);
    };

    const nothingToDo = !trackId && !current;

    return (
        <Modal
            isOpen
            onClose={busy ? undefined : onClose}
            title="music"
            size="lg"
            footer={
                <div className="space-y-2">
                    {error && <p className="text-sm text-danger break-words" role="alert">{error}</p>}
                    {busy && (
                        <p className="text-sm text-muted flex items-center gap-2" role="status">
                            <Loader2 size={14} className="animate-spin text-brass shrink-0" aria-hidden="true" />
                            {busy.label}
                        </p>
                    )}
                    <div className="flex flex-wrap justify-end gap-2">
                        {current && (
                            <button type="button" className="btn-danger mr-auto" disabled={!!busy}
                                onClick={() => applyOne(clipMusicBody(jobId, index, current, '', volume), 'Removing the music')}>
                                Remove music
                            </button>
                        )}
                        {clips.length > 1 && (
                            <button type="button" className="btn-ghost px-4 py-2" disabled={!!busy || !inLibrary} onClick={applyAll}>
                                Apply to all clips
                            </button>
                        )}
                        <button type="button" className="btn-primary px-5 py-2" disabled={!!busy || nothingToDo}
                            onClick={() => applyOne(clipMusicBody(jobId, index, current, trackId, volume), 'Applying')}>
                            Apply
                        </button>
                    </div>
                </div>
            }
        >
            <div className="grid gap-5 sm:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
                <Preview
                    key={file}
                    src={getApiUrl(dir + stripMusic(file))}
                    fallbackSrc={getApiUrl(dir + file)}
                    track={track}
                    volume={volume}
                />
                <div className="min-w-0 space-y-3">
                    {unsavedPreview && (
                        <p className="text-xs text-warn">
                            This card has edits that only exist in the browser preview. The preview here does not show them.
                        </p>
                    )}
                    <MusicPicker
                        library={library}
                        value={trackId}
                        onChange={setTrackId}
                        volume={volume}
                        onVolume={setVolume}
                        ownTrack={current}
                        disabled={!!busy}
                    />
                </div>
            </div>
        </Modal>
    );
}
