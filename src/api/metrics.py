"""Process-lifetime HTTP request + error counters.

Module-level state, same pattern as ``src/api/uptime.py``:
one process, one set of counters, reset on restart. Read by
``/v1/system/ops-status`` to flip ``request_count`` /
``error_count`` from the ``"not_instrumented"`` literal to
real integers.

Locked semantics:

  - ``request_count`` increments once per HTTP response (any
    status). WebSocket / lifespan scopes never touch it.
  - ``error_count`` increments when the response status is in
    ``[400, 600)``. 1xx, 2xx, 3xx are not errors.
  - Counters are not persisted; restart wipes them. Multi-
    worker uvicorn would have per-process counters — for
    closed beta we run single-worker, so this matches the
    operator's mental model.
  - Asyncio is single-threaded; Python int ``+= 1`` is
    atomic. No lock needed.

Test hook ``reset_metrics()`` zeroes both counters; never
called from production code.
"""

from __future__ import annotations


_request_count: int = 0
_error_count:   int = 0


def request_count() -> int:
    """Total HTTP requests handled since process start."""
    return _request_count


def error_count() -> int:
    """Total HTTP responses with ``400 <= status < 600``."""
    return _error_count


def record_response(status_code: int) -> None:
    """Increment counters once per HTTP response. Called from
    ``RequestCounterMiddleware`` after the inner ASGI app
    has produced its response (or raised, in which case the
    middleware reports a synthetic 500).
    """
    global _request_count, _error_count
    _request_count += 1
    if 400 <= status_code < 600:
        _error_count += 1


def reset_metrics() -> None:
    """Test-only hook so unit tests start from zero."""
    global _request_count, _error_count
    _request_count = 0
    _error_count = 0
