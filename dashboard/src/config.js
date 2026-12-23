// VITE_API_URL points at another host; empty means same-origin (proxied in dev).
const API_BASE_URL = import.meta.env.VITE_API_URL || '';

export const getApiUrl = (path) => (
    path.startsWith('http') ? path : `${API_BASE_URL}${path.startsWith('/') ? '' : '/'}${path}`
);
