import { useEffect, useState } from 'react';
import { Navigate, useLocation } from 'react-router-dom';
import { getStoredApiKey, setStoredApiKey, subscribeApiKeyChange } from '../utils/apiClient';

/**
 * Route guard.
 *
 *   - No stored token  → instant redirect to /login.
 *   - Token present    → render children.
 *   - On mount, do a single GET /v1/auth/me to validate the
 *     token. If 401, clear it and redirect — covers expired
 *     JWTs and operator-rotated keys.
 *
 * Operator API keys do NOT match /v1/auth/me's "Bearer JWT"
 * format, so we treat anything 3-segment as a JWT and check
 * it; legacy operator keys bypass validation (the modal flow
 * is for operators and the WS/REST paths will 401 directly
 * if the key is bad).
 */
export function RequireAuth({ children }) {
  const location = useLocation();
  const [token, setToken] = useState(() => getStoredApiKey());

  useEffect(() => {
    return subscribeApiKeyChange(setToken);
  }, []);

  useEffect(() => {
    if (!token) return;
    if (token.split('.').length !== 3) return;  // legacy operator key
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch('/v1/auth/me', {
          headers: { 'Authorization': `Bearer ${token}` },
        });
        if (cancelled) return;
        if (res.status === 401) {
          setStoredApiKey('');
        }
      } catch {
        // Network errors don't auto-logout; user retries.
      }
    })();
    return () => { cancelled = true; };
  }, [token]);

  if (!token) {
    return (
      <Navigate
        to="/login"
        replace
        state={{ from: location.pathname + location.search }}
      />
    );
  }
  return children;
}
