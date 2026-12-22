"""BMAM-2 Phase 4.6-b — narrow per-request ContextVars for
``request_id`` / ``plan_id``.

Surfaced for in-process callers (currently the ranking-trace
hook in :mod:`brain_retrieval_integration`) that need to stamp
the **same** ids onto subsidiary observability records as the
``ExecutionTrace`` and ``SchedulerPlan`` that the coordinator
emits in its ``finally``-block.

Contract — kept as small as possible:

  - Both vars default to ``None``. If unset, callers fall back
    to a stable, non-empty placeholder (the schema rejects
    empty strings).
  - ``request_scope`` sets BOTH vars and resets BOTH on exit
    (token-based, async-safe per ``contextvars`` semantics).
  - We do NOT mutate any ContextVar from inside the retrieval
    hook itself — read-only consumers only.
  - This is intentionally NOT a generic "context dict". If a
    later phase needs more correlation ids, add them here as
    explicit ContextVars rather than abusing this module as a
    bag.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional


# Per-request id (uuid4 hex) generated at the top of
# ``BrainCoordinator.process_user_input``. Set by
# ``request_scope``; read by the ranking-trace hook.
current_request_id: ContextVar[Optional[str]] = ContextVar(
    'bmam2_current_request_id', default=None,
)


# Per-plan id (uuid4 hex) generated alongside the request id
# so the SchedulerPlan persisted in the finally-block can
# advertise the same value the in-flight retrieval hook
# stamped on its trace.
current_plan_id: ContextVar[Optional[str]] = ContextVar(
    'bmam2_current_plan_id', default=None,
)


@contextmanager
def request_scope(
    *,
    request_id: str,
    plan_id: str,
) -> Iterator[None]:
    """Bind ``request_id`` + ``plan_id`` for the lifetime of the
    block. Tokens are reset on exit (including exceptions).
    Async-safe via ``contextvars``.
    """
    rid_token = current_request_id.set(request_id)
    pid_token = current_plan_id.set(plan_id)
    try:
        yield
    finally:
        current_plan_id.reset(pid_token)
        current_request_id.reset(rid_token)
