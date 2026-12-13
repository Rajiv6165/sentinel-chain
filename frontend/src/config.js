// Centralized frontend API URL configuration
// In production builds, read from VITE_API_URL, falling back to window origin or relative API path
export const API_BASE_URL =
  typeof import.meta.env.VITE_API_URL === 'string' && import.meta.env.VITE_API_URL.trim() !== ''
    ? import.meta.env.VITE_API_URL.trim().replace(/\/+$/, '')
    : (import.meta.env.PROD ? '' : 'http://localhost:8000');

const VISITOR_ID_STORAGE_KEY = 'sentinel_visitor_id';
const UUID4_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
let memoryFallbackVisitorId = null;

function generateUuid4() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

/**
 * Creates a random UUIDv4 visitor identifier once in localStorage
 * and reuses it across API requests.
 */
export function getVisitorId() {
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      const existing = window.localStorage.getItem(VISITOR_ID_STORAGE_KEY);
      if (existing && UUID4_REGEX.test(existing.trim())) {
        return existing.trim();
      }
      const created = generateUuid4();
      window.localStorage.setItem(VISITOR_ID_STORAGE_KEY, created);
      return created;
    }
  } catch (_) {
    // Storage disabled/unavailable; fall through to in-memory UUID
  }
  if (!memoryFallbackVisitorId) {
    memoryFallbackVisitorId = generateUuid4();
  }
  return memoryFallbackVisitorId;
}

/**
 * Wrapper around fetch() that attaches X-Visitor-Id on every API call.
 */
export function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  if (!headers.has('X-Visitor-Id')) {
    headers.set('X-Visitor-Id', getVisitorId());
  }
  return fetch(url, {
    ...options,
    headers
  });
}

/**
 * Extracts the backend's detailed error message from an API response.
 * Handles FastAPI HTTPException {"detail": "..."}, validation errors,
 * rate limit responses {"detail": "...", "error": "..."}, or generic fallback.
 */
export async function extractErrorMessage(res, fallback = 'Request failed') {
  try {
    const data = await res.json();
    if (data) {
      if (typeof data.detail === 'string' && data.detail.trim()) {
        return data.detail;
      }
      if (Array.isArray(data.detail) && data.detail.length > 0) {
        return data.detail
          .map((d) => d.msg || (typeof d === 'string' ? d : JSON.stringify(d)))
          .join('; ');
      }
      if (typeof data.detail === 'object' && data.detail !== null) {
        return JSON.stringify(data.detail);
      }
      if (typeof data.error === 'string' && data.error.trim()) {
        return data.error;
      }
      if (typeof data.message === 'string' && data.message.trim()) {
        return data.message;
      }
    }
  } catch (_) {
    // Non-JSON response, fall through
  }

  if (res.status === 429) {
    return 'Rate limit reached, try again in a minute.';
  }
  if (res.status === 413) {
    return 'Upload exceeds maximum permitted size.';
  }
  return fallback;
}
