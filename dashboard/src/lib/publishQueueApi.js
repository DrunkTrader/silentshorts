import { useEffect, useState } from 'react';
import { apiJson, ApiError } from './api';

const JSON_HEADERS = { 'Content-Type': 'application/json' };

// {unavailable: reason} when the queue is offline (503: the Telegram bot is off).
export async function fetchQueue() {
  try {
    return { data: await apiJson('/api/publish-queue') };
  } catch (e) {
    if (e instanceof ApiError && e.status === 503) {
      return { unavailable: e.detail || 'The queue is offline: the Telegram bot is not running.' };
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
export function usePublishQueueAvailable() {
  const [available, setAvailable] = useState(false);
  useEffect(() => {
    let live = true;
    fetchQueue().then((r) => { if (live) setAvailable(!r.unavailable); }).catch(() => {});
    return () => { live = false; };
  }, []);
  return available;
}
