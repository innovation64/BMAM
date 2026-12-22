"""Error response hygiene — security pass §2 + §6.

Single helper used everywhere we'd otherwise write
``raise HTTPException(status_code=500, detail=str(exc))``.

The problem with ``str(exc)`` is that the exception message
may carry:

  - resolved filesystem paths
    (``FileNotFoundError('/data/alice/memory/brain_memory.db')``)
  - third-party library stack hints
    (``RuntimeError("sk-... not valid")``)
  - environment-variable contents reflected by downstream code

All of these end up in the client-visible 500 body, even
for low-tier roles, and there's no per-role redaction layer.

The fix: ``raise_internal`` logs the full exception
(traceback + class + args) server-side at ERROR level, then
raises a fresh HTTPException with a locked generic detail
string. Operators read the log; clients see "internal error".

Auth-layer exceptions (``TenantScopeAuthError``,
``TenantScopeConfigError``, ``RateLimitExceeded``) are
intentionally NOT routed through this helper — those carry
controlled, user-facing messages by design ("Invalid or
missing API key", etc.) and must surface as-is.
"""

from __future__ import annotations

import logging
from typing import NoReturn

from fastapi import HTTPException, status


# Locked detail string — v1 contract. Monitoring scripts can
# branch on it; clients see the same shape for every internal
# failure. If we ever need per-role detail (operator/owner
# debug breadcrumbs), add a separate helper rather than
# weakening this contract.
_INTERNAL_DETAIL: str = "internal error"


def raise_internal(
    exc: Exception,
    *,
    logger: logging.Logger,
) -> NoReturn:
    """Log ``exc`` (with traceback) and raise a generic 500.

    Use inside ``except Exception as exc:`` blocks across the
    API routes. The full exception is preserved in the
    server-side log; the client gets a non-revealing
    ``{"detail": "internal error"}`` body.
    """
    # ERROR level + exc_info so the traceback lands in the
    # operator's logs. The %r serialisation captures class +
    # args without losing the path content the client must
    # never see.
    logger.error("internal error: %r", exc, exc_info=True)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=_INTERNAL_DETAIL,
    )
