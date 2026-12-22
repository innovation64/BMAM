"""Process-lifetime tracker for /v1/system/ops-status.

Module-level state on purpose — there's exactly one process
and exactly one startup time. Set in the FastAPI lifespan
on startup; read by the ops-status handler on each request.
"""

from __future__ import annotations

import time
from typing import Optional

_started_at: Optional[float] = None


def mark_started_now() -> None:
    """Record the current monotonic-ish wall-clock time as the
    process start. Intended to be called once from the FastAPI
    lifespan startup hook."""
    global _started_at
    _started_at = time.time()


def seconds_since_start() -> float:
    """Return seconds since the last ``mark_started_now`` call.
    Returns ``0.0`` if never marked (test envs that built an
    app without exercising the lifespan)."""
    if _started_at is None:
        return 0.0
    return max(0.0, time.time() - _started_at)


def reset_for_tests() -> None:
    """Test-only hook so a unit test can clear the tracker
    between cases. The endpoint never calls this."""
    global _started_at
    _started_at = None
