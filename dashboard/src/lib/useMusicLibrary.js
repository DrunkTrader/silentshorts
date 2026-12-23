import { useCallback, useEffect, useState } from 'react';
import { apiJson } from './api';

// The server's track library. `tracks` is null until a load succeeded, so "not
// loaded" is never mistaken for "that track is gone".
export function useMusicLibrary() {
    const [tracks, setTracks] = useState(null);
    const [loadError, setLoadError] = useState('');
    const [adding, setAdding] = useState(false);
    const [error, setError] = useState('');

    const reload = useCallback(async () => {
        setLoadError('');
        try {
            const data = await apiJson('/api/music');
            setTracks(data.items || []);
        } catch {
            setLoadError('The track list could not be loaded.');
        }
    }, []);

    useEffect(() => { reload(); }, [reload]);

    // `source` is a File or a link. Answers the new track, or null with `error` set.
    const add = async (source) => {
        setAdding(true);
        setError('');
        try {
            const body = new FormData();
            body.append(typeof source === 'string' ? 'url' : 'file', source);
            const item = await apiJson('/api/music', { method: 'POST', body });
            setTracks((list) => [...(list || []), item]);
            return item;
        } catch (e) {
            setError(e.detail || 'The track could not be added.');
            return null;
        } finally {
            setAdding(false);
        }
    };

    const remove = async (id) => {
        setError('');
        try {
            await apiJson(`/api/music/${id}`, { method: 'DELETE' });
            setTracks((list) => (list || []).filter((t) => t.id !== id));
            return true;
        } catch (e) {
            setError(e.detail || 'The track could not be deleted.');
            return false;
        }
    };

    return { tracks, loadError, reload, add, adding, remove, error };
}

// One sound at a time: `ownRef`'s element pauses when any other one starts.
// Muted players (a card playing on hover) make no sound and do not count.
export function usePauseOnOtherSound(ownRef, alsoOwnRef) {
    useEffect(() => {
        const onPlay = (e) => {
            const own = ownRef.current;
            if (!own || e.target === own || e.target === alsoOwnRef?.current || e.target.muted) return;
            own.pause();
        };
        document.addEventListener('play', onPlay, true);
        return () => document.removeEventListener('play', onPlay, true);
    }, [ownRef, alsoOwnRef]);
}
