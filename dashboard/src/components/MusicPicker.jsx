import { useEffect, useId, useRef, useState } from 'react';
import { Loader2, Pause, Play, Trash2 } from 'lucide-react';
import { getApiUrl } from '../config';
import { clampVolume } from '../lib/music';
import { usePauseOnOtherSound } from '../lib/useMusicLibrary';

const fmtLength = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
const ICON_BTN = 'w-11 h-11 sm:w-9 sm:h-9 shrink-0 flex items-center justify-center rounded-full text-muted hover:text-ink hover:bg-paper3 transition-colors';
const RADIO = 'w-4 h-4 shrink-0 accent-[var(--color-accent)] cursor-pointer';

// Slider and number field of one percentage. The field keeps what is being typed
// and settles it on blur.
function Volume({ value, onChange, disabled }) {
    const id = useId();
    const [draft, setDraft] = useState(null);
    const type = (text) => {
        setDraft(text);
        const n = Number(text);
        if (text !== '' && n >= 1 && n <= 100) onChange(n);
    };
    return (
        <div>
            <label htmlFor={id} className="block text-xs text-ink2 mb-1">Music volume, % of the clip&apos;s own volume</label>
            <div className="flex items-center gap-3">
                <input
                    id={id} type="range" min="1" max="100" step="1" value={value} disabled={disabled}
                    onChange={(e) => { setDraft(null); onChange(Number(e.target.value)); }}
                    className="flex-1 min-w-0 accent-[var(--color-accent)] cursor-pointer disabled:cursor-not-allowed disabled:opacity-45"
                />
                <input
                    type="number" min="1" max="100" step="1" value={draft ?? value} disabled={disabled}
                    aria-label="Music volume in percent"
                    onChange={(e) => type(e.target.value)}
                    onBlur={() => { if (draft !== null) onChange(clampVolume(draft === '' ? value : draft)); setDraft(null); }}
                    onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); e.currentTarget.blur(); } }}
                    className="input-field !w-20 !py-2 min-h-11 sm:min-h-0 tabular shrink-0 disabled:opacity-45"
                />
            </div>
        </div>
    );
}

// `value` is a track id, '' for none. `ownTrack` is the track a clip already has
// when the library no longer does. Safe inside a <form>.
export default function MusicPicker({ library, value, onChange, volume, onVolume, compact = false, ownTrack = null, disabled = false }) {
    const { tracks, loadError, reload, add, adding, remove, error } = library;
    const group = useId();
    const linkId = useId();
    const audioRef = useRef(null);
    const fileRef = useRef(null);
    const noneRef = useRef(null);
    const [playing, setPlaying] = useState(null);
    const [confirming, setConfirming] = useState(null);
    const [link, setLink] = useState('');

    usePauseOnOtherSound(audioRef);
    useEffect(() => {
        const audio = audioRef.current;
        return () => audio?.pause();
    }, []);

    const listen = (id) => {
        const audio = audioRef.current;
        if (playing === id) { audio.pause(); return; }
        audio.dataset.track = id;
        audio.src = getApiUrl(`/api/music/${id}/audio`);
        audio.play().catch(() => setPlaying(null));
    };

    const addTrack = async (source) => {
        const item = await add(source);
        if (!item) return;
        setLink('');
        onChange(item.id);
    };
    const addLink = () => { if (link.trim() && !adding) addTrack(link.trim()); };

    const deleteTrack = async (id) => {
        if (playing === id) audioRef.current.pause();
        if (!await remove(id)) return;
        setConfirming(null);
        // Back to what the clip has, so that Apply does not remove it by surprise.
        if (value === id) onChange(ownTrack?.id || '');
        noneRef.current?.focus();
    };
    // Back to the trash button the confirm replaced.
    const trashRefs = useRef({});
    const cancelDelete = (id) => {
        setConfirming(null);
        requestAnimationFrame(() => trashRefs.current[id]?.focus());
    };

    const rows = [...(tracks || [])];
    if (ownTrack && tracks && !tracks.some((t) => t.id === ownTrack.id)) rows.push({ ...ownTrack, gone: true });

    return (
        <fieldset disabled={disabled} className="min-w-0 space-y-3">
            <legend className="sr-only">Background music</legend>
            <audio
                ref={audioRef}
                onPlay={(e) => setPlaying(e.target.dataset.track)}
                onPause={() => setPlaying(null)}
                onEnded={() => setPlaying(null)}
            />
            <ul className={`divide-y divide-[color:var(--color-rule)] border-y border-rule overflow-y-auto custom-scrollbar ${compact ? 'max-h-48' : 'max-h-64'}`}>
                <li>
                    <label className="flex items-center gap-3 min-h-11 px-1 cursor-pointer text-sm text-ink2">
                        <input ref={noneRef} type="radio" name={group} checked={!value} onChange={() => onChange('')} className={RADIO} />
                        No music
                    </label>
                </li>
                {rows.map((t) => (
                    <li key={t.id} className="flex items-center gap-1 px-1">
                        {confirming === t.id ? (
                            <div className="flex flex-wrap items-center gap-2 flex-1 min-w-0 py-1" onKeyDown={(e) => { if (e.key === 'Escape') { e.stopPropagation(); cancelDelete(t.id); } }}>
                                <span className="text-sm text-ink mr-auto min-w-0 break-words">Delete {t.name}? Clips that have it keep it.</span>
                                <button type="button" className="btn-danger" onClick={() => deleteTrack(t.id)}>Delete</button>
                                <button type="button" className="btn-quiet" autoFocus onClick={() => cancelDelete(t.id)}>Cancel</button>
                            </div>
                        ) : (<>
                            <label className="flex items-center gap-3 flex-1 min-w-0 min-h-11 cursor-pointer">
                                <input type="radio" name={group} checked={value === t.id} onChange={() => onChange(t.id)} className={RADIO} />
                                <span className="min-w-0 flex-1 truncate text-sm text-ink" title={t.name}>{t.name}</span>
                                <span className="readout tabular shrink-0">{t.gone ? 'not in library' : fmtLength(t.duration)}</span>
                            </label>
                            {!t.gone && (<>
                                <button type="button" className={ICON_BTN} onClick={() => listen(t.id)} aria-label={`${playing === t.id ? 'Pause' : 'Play'} ${t.name}`}>
                                    {playing === t.id ? <Pause size={16} /> : <Play size={16} />}
                                </button>
                                <button type="button" ref={(el) => { trashRefs.current[t.id] = el; }} className={ICON_BTN} onClick={() => setConfirming(t.id)} aria-label={`Delete ${t.name}`}>
                                    <Trash2 size={16} />
                                </button>
                            </>)}
                        </>)}
                    </li>
                ))}
            </ul>
            {!tracks && !loadError && <p className="text-xs text-muted" role="status">Loading tracks…</p>}
            {loadError && (
                <p className="text-xs text-danger" role="alert">
                    {loadError} <button type="button" className="underline" onClick={reload}>Try again</button>
                </p>
            )}

            <div className="space-y-2">
                <p className="text-xs text-ink2">Add a track</p>
                <div className="flex flex-wrap gap-2">
                    <input
                        ref={fileRef} type="file" className="hidden"
                        accept="audio/*,video/*,.mp3,.m4a,.aac,.wav,.ogg,.oga,.opus,.flac,.mp4,.mov,.webm,.mkv"
                        onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ''; if (f) addTrack(f); }}
                    />
                    <button type="button" className="btn-quiet shrink-0" disabled={adding} onClick={() => fileRef.current.click()}>Choose a file</button>
                    <div className="flex gap-2 flex-1 min-w-[13rem]">
                        <label htmlFor={linkId} className="sr-only">Link to a track</label>
                        <input
                            id={linkId} type="url" value={link} placeholder="or paste a link" disabled={adding}
                            onChange={(e) => setLink(e.target.value)}
                            onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); addLink(); } }}
                            className="input-field !py-2 flex-1 min-w-0"
                        />
                        <button type="button" className="btn-quiet shrink-0 disabled:opacity-45 disabled:cursor-not-allowed" disabled={adding || !link.trim()} onClick={addLink}>Add link</button>
                    </div>
                </div>
                {adding && (
                    <p className="text-xs text-muted flex items-center gap-2" role="status">
                        <Loader2 size={14} className="animate-spin text-brass shrink-0" aria-hidden="true" />
                        Adding the track. A link can take a minute.
                    </p>
                )}
                {error && <p className="text-xs text-danger break-words" role="alert">{error}</p>}
            </div>

            <Volume value={volume} onChange={onVolume} disabled={!value} />
            <p className="text-[11px] leading-relaxed text-muted">Songs you do not own can get a copyright claim on YouTube.</p>
        </fieldset>
    );
}
