const API_KEY_STORAGE_KEY = 'bmam_api_key';
const API_KEY_EVENT = 'bmam-api-key-changed';

export function getStoredApiKey() {
  try {
    return localStorage.getItem(API_KEY_STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

export function setStoredApiKey(value) {
  const apiKey = (value || '').trim();
  try {
    if (apiKey) {
      localStorage.setItem(API_KEY_STORAGE_KEY, apiKey);
    } else {
      localStorage.removeItem(API_KEY_STORAGE_KEY);
    }
  } catch {
    // Ignore storage failures; callers still get the in-memory event.
  }
  window.dispatchEvent(new CustomEvent(API_KEY_EVENT, { detail: { apiKey } }));
}

export function subscribeApiKeyChange(handler) {
  const listener = (event) => handler(event.detail?.apiKey || getStoredApiKey());
  window.addEventListener(API_KEY_EVENT, listener);
  return () => window.removeEventListener(API_KEY_EVENT, listener);
}

export function authHeaders(headers = {}) {
  const apiKey = getStoredApiKey();
  return apiKey ? { ...headers, 'X-API-Key': apiKey } : headers;
}

export async function apiFetch(input, init = {}) {
  const headers = authHeaders(init.headers || {});
  const response = await fetch(input, { ...init, headers });
  if (response.status === 401) {
    throw new Error('Invalid or missing API key');
  }
  return response;
}

export function buildWebSocketUrl(path = '/ws') {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const url = new URL(`${protocol}//${window.location.host}${path}`);
  const apiKey = getStoredApiKey();
  if (apiKey) {
    url.searchParams.set('api_key', apiKey);
  }
  return url.toString();
}
