import { useEffect, useState } from 'react';
import { apiJson, ApiError } from './api';

const JSON_HEADERS = { 'Content-Type': 'application/json' };

// {unavailable: reason} when the server has no queue (404 hosted, 503 bot off).
export async function fetchQueue() {
  try {
    return { data: await apiJson('/api/publish-queue') };
  } catch (e) {
    if (e instanceof ApiError && (e.status === 404 || e.status === 503)) {
      return { unavailable: e.status === 503
        ? (e.detail || 'The queue is offline: the Telegram bot is not running.')
        : 'The publish queue is only available on a self-hosted server.' };
    }
    throw e;
  }
}

export const patchItem = (id, body) => apiJson(`/api/publish-queue/${encodeURIComponent(id)}`, {
  method: 'PATCH', headers: JSON_HEADERS, body: JSON.stringify(body),
});

export const putDefaultPrivacy = (privacy) => apiJson('/api/publish-queue/settings', {
  method: 'PUT', headers: JSON_HEADERS, body: JSON.stringify({ default_privacy: privacy }),
});

// One probe for the app shell: should the nav show the tab at all.
export function usePublishQueueAvailable(enabled) {
  const [available, setAvailable] = useState(false);
  useEffect(() => {
    if (!enabled) { setAvailable(false); return undefined; }
    let live = true;
    fetchQueue().then((r) => { if (live) setAvailable(!r.unavailable); }).catch(() => { if (live) setAvailable(false); });
    return () => { live = false; };
  }, [enabled]);
  return available;
}
