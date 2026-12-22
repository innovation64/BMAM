"""Small in-process rate limiter for private-alpha API keys."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock


class RateLimitExceeded(RuntimeError):
    """Raised when a scope exceeds the configured request rate."""


_WINDOW_SECONDS = 60.0
_lock = Lock()
_scope_hits: dict[str, deque[float]] = defaultdict(deque)


def check_rate_limit(
    scope_id: str,
    *,
    limit_per_minute: int,
    now: float | None = None,
) -> None:
    """Record one request or raise when the private-alpha cap is exceeded."""

    if limit_per_minute <= 0:
        return

    current = time.monotonic() if now is None else now
    cutoff = current - _WINDOW_SECONDS
    with _lock:
        hits = _scope_hits[scope_id]
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= limit_per_minute:
            raise RateLimitExceeded(
                f"Rate limit exceeded for scope {scope_id!r}"
            )
        hits.append(current)


def reset_rate_limits() -> None:
    """Clear limiter state. Intended for tests and process restarts."""

    with _lock:
        _scope_hits.clear()
