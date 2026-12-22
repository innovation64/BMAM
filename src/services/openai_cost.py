"""OpenAI token + USD spend metering.

Process-lifetime counters in the same shape as
``src/api/metrics.py``: one process, one set of accumulators,
reset on restart. Surfaced by ``/v1/system/ops-status`` as
``openai.spend_usd`` (float) and ``openai.tokens.*`` (ints) —
flips the last ``"not_instrumented"`` literal on that
endpoint to a real number.

``instrument_client`` is the integration hook: it takes an
``AsyncOpenAI`` client and replaces ``client.chat.completions
.create`` and ``client.embeddings.create`` with thin wrappers
that read ``response.usage`` on success and add to the
counters. Idempotent — re-wrapping is a no-op.

Pricing is a fixed snapshot table (per 1M tokens, USD). Models
not in the table accumulate tokens with $0 cost — correct for
local / self-hosted LLMs, wrong for un-priced cloud providers
(OpenRouter, Anthropic via OpenAI-compatible proxy, etc).
Extending the table is the operator's job when that becomes
load-bearing; for the closed-beta single-provider deployment
the snapshot is accurate.

Snapshot date: 2025-Q1 (OpenAI public pricing page). Refresh
when the operator notices drift.
"""

from __future__ import annotations

import logging
import re
import time
from contextvars import ContextVar, Token
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)


def _today_utc() -> date:
    """Today's UTC date — a seam tests monkeypatch to
    fast-forward the daily window."""
    return datetime.now(timezone.utc).date()


def _next_utc_midnight_iso() -> str:
    """ISO 8601 string for the next UTC midnight — the
    quota's ``resets_at`` field in 429 bodies."""
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).date()
    midnight = datetime(
        year=tomorrow.year, month=tomorrow.month, day=tomorrow.day,
        tzinfo=timezone.utc,
    )
    return midnight.isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------- #
# Pricing snapshot                                                      #
# --------------------------------------------------------------------- #

# USD per 1M tokens, (input, output). Embedding models have
# output = 0.0 (no completion tokens billed).
PRICING_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    # Chat — current generation
    "gpt-4o":         (2.50, 10.00),
    "gpt-4o-mini":    (0.15,  0.60),
    "gpt-4-turbo":    (10.00, 30.00),
    "gpt-4":          (30.00, 60.00),
    "gpt-3.5-turbo":  (0.50,  1.50),
    # Embeddings
    "text-embedding-3-small": (0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.0),
    "text-embedding-ada-002": (0.10, 0.0),
}

# OpenAI ships dated aliases (e.g. ``gpt-4o-2024-08-06``) that
# price identically to the base name. Strip the trailing
# ``-YYYY-MM-DD`` before lookup so the table doesn't have to
# enumerate every snapshot.
_DATE_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def _price_for(model: str) -> tuple[float, float]:
    """Return ``(input_per_mtok, output_per_mtok)`` USD for the
    given model, or ``(0.0, 0.0)`` if unknown.
    """
    if model in PRICING_USD_PER_MTOK:
        return PRICING_USD_PER_MTOK[model]
    base = _DATE_SUFFIX.sub("", model or "")
    if base in PRICING_USD_PER_MTOK:
        return PRICING_USD_PER_MTOK[base]
    return (0.0, 0.0)


# --------------------------------------------------------------------- #
# Counters                                                              #
# --------------------------------------------------------------------- #

_DEFAULT_SCOPE = "default"

_prompt_tokens_total:     int   = 0
_completion_tokens_total: int   = 0
_embedding_tokens_total:  int   = 0
_spend_usd_total:         float = 0.0

# Per-scope buckets. Only scopes with non-zero usage appear
# (lazy-created on first record). Each bucket is a dict with
# the same keys as the globals so dashboards iterate the
# same shape.
_per_scope: dict[str, dict[str, float]] = {}


def _scope_bucket(scope: str | None) -> dict[str, Any]:
    """Get or create the per-scope bucket. ``None`` → default.

    The bucket carries lifetime counters plus a daily-window
    sub-state (``daily_spend_usd`` + ``daily_window_date``).
    The daily field is rolled on first access if the stored
    date doesn't match today; the lifetime fields are never
    rolled.
    """
    key = scope or _DEFAULT_SCOPE
    bucket = _per_scope.get(key)
    today = _today_utc()
    if bucket is None:
        bucket = {
            "prompt_tokens":      0,
            "completion_tokens":  0,
            "embedding_tokens":   0,
            "spend_usd":          0.0,
            "daily_spend_usd":    0.0,
            "daily_window_date":  today,
        }
        _per_scope[key] = bucket
    elif bucket["daily_window_date"] != today:
        # Roll the daily window. Lifetime fields stay.
        bucket["daily_spend_usd"]   = 0.0
        bucket["daily_window_date"] = today
    return bucket


def prompt_tokens_total() -> int:
    return _prompt_tokens_total


def completion_tokens_total() -> int:
    return _completion_tokens_total


def embedding_tokens_total() -> int:
    return _embedding_tokens_total


def spend_usd_total() -> float:
    return _spend_usd_total


def per_scope_usage() -> dict[str, dict[str, float]]:
    """Return a copy of the per-scope buckets.

    Each value is ``{prompt_tokens, completion_tokens,
    embedding_tokens, spend_usd}``. Scopes with no recorded
    usage are absent (no zero-row padding) — configuration-
    only scopes don't pollute dashboards.

    Internal fields (daily window state) are stripped here
    so external readers see a stable shape; daily totals are
    fetched via :func:`daily_spend_usd`.
    """
    return {
        k: {
            "prompt_tokens":     v["prompt_tokens"],
            "completion_tokens": v["completion_tokens"],
            "embedding_tokens":  v["embedding_tokens"],
            "spend_usd":         v["spend_usd"],
        }
        for k, v in _per_scope.items()
    }


def daily_spend_usd(scope: str) -> float:
    """Today's UTC spend for ``scope``. Rolls automatically:
    a bucket whose ``daily_window_date`` is not today reads
    as 0.0 (and gets reset on next record)."""
    bucket = _per_scope.get(scope or _DEFAULT_SCOPE)
    if bucket is None:
        return 0.0
    if bucket["daily_window_date"] != _today_utc():
        return 0.0
    return float(bucket["daily_spend_usd"])


def over_quota(scope: str, quota_usd: float | None) -> bool:
    """True iff today's UTC spend for ``scope`` exceeds
    ``quota_usd``. ``quota_usd=None`` → always False
    (unlimited).
    """
    if quota_usd is None:
        return False
    return daily_spend_usd(scope) > float(quota_usd)


def raise_if_over_quota(
    scope: str, quota_usd: float | None,
) -> None:
    """Raise :class:`QuotaExceeded` when over the daily
    ceiling. Called from ``instrument_client``'s wrapper
    BEFORE the actual LLM call (Phase 8.5)."""
    if not over_quota(scope, quota_usd):
        return
    raise QuotaExceeded(
        scope     = scope,
        limit_usd = float(quota_usd),  # type: ignore[arg-type]
        spent_usd = daily_spend_usd(scope),
        window    = "daily",
        resets_at = _next_utc_midnight_iso(),
    )


class QuotaExceeded(Exception):
    """Raised when a scope's daily UTC spend has crossed
    its configured ``quota_usd_daily``. Carries the
    operator-actionable fields the HTTP layer needs to
    build the 429 body (Phase 8.6 contract).
    """

    def __init__(
        self,
        scope: str,
        limit_usd: float,
        spent_usd: float,
        window: str,
        resets_at: str,
    ) -> None:
        self.scope     = scope
        self.limit_usd = limit_usd
        self.spent_usd = spent_usd
        self.window    = window
        self.resets_at = resets_at
        super().__init__(
            f"quota_exceeded scope={scope!r} "
            f"spent={spent_usd:.6f} limit={limit_usd:.6f} "
            f"window={window} resets_at={resets_at}"
        )


def record_chat_usage(
    scope: str | None,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> None:
    """Add a chat-completion call's usage to the counters.

    Increments BOTH the global totals AND the per-scope
    bucket. ``scope=None`` buckets under ``"default"`` (the
    ContextVar default).
    """
    global _prompt_tokens_total, _completion_tokens_total
    global _spend_usd_total
    in_p, out_p = _price_for(model)
    spend = (
        (prompt_tokens     / 1_000_000) * in_p
        + (completion_tokens / 1_000_000) * out_p
    )
    _prompt_tokens_total     += int(prompt_tokens)
    _completion_tokens_total += int(completion_tokens)
    _spend_usd_total         += spend
    bucket = _scope_bucket(scope)
    bucket["prompt_tokens"]     += int(prompt_tokens)
    bucket["completion_tokens"] += int(completion_tokens)
    bucket["spend_usd"]         += spend
    bucket["daily_spend_usd"]   += spend


def record_embedding_usage(
    scope: str | None, model: str, tokens: int,
) -> None:
    """Add an embedding call's usage to the counters."""
    global _embedding_tokens_total, _spend_usd_total
    in_p, _ = _price_for(model)
    spend = (tokens / 1_000_000) * in_p
    _embedding_tokens_total += int(tokens)
    _spend_usd_total        += spend
    bucket = _scope_bucket(scope)
    bucket["embedding_tokens"] += int(tokens)
    bucket["spend_usd"]        += spend
    bucket["daily_spend_usd"]  += spend


# --------------------------------------------------------------------- #
# Per-request call budget (brain-loop v3 baseline instrumentation)      #
# --------------------------------------------------------------------- #
# One mutable dict per HTTP request, bound by LLMBudgetMiddleware. Tasks
# spawned inside the request copy the context and therefore share the
# same dict, so concurrent region calls are counted too.

_request_llm_stats: ContextVar[dict[str, float] | None] = ContextVar(
    "bmam_request_llm_stats", default=None,
)


def new_request_llm_stats() -> dict[str, float]:
    return {"chat_calls": 0, "embedding_calls": 0, "chat_ms": 0.0, "embedding_ms": 0.0}


def bind_request_llm_stats(stats: dict[str, float]) -> Token:
    return _request_llm_stats.set(stats)


def unbind_request_llm_stats(token: Token) -> None:
    _request_llm_stats.reset(token)


def current_request_llm_stats() -> dict[str, float] | None:
    return _request_llm_stats.get()


def _note_call(kind: str, elapsed_ms: float) -> None:
    stats = _request_llm_stats.get()
    if stats is None:
        return
    stats[f"{kind}_calls"] += 1
    stats[f"{kind}_ms"] += elapsed_ms


def reset_openai_cost() -> None:
    """Test-only hook so unit tests start from zero. Never
    called from production code.
    """
    global _prompt_tokens_total, _completion_tokens_total
    global _embedding_tokens_total, _spend_usd_total
    _prompt_tokens_total = 0
    _completion_tokens_total = 0
    _embedding_tokens_total = 0
    _spend_usd_total = 0.0
    _per_scope.clear()


# --------------------------------------------------------------------- #
# Client instrumentation                                                #
# --------------------------------------------------------------------- #

_SENTINEL_ATTR = "_bmam_cost_instrumented"


def _extract_tokens(response: Any) -> tuple[str, int, int]:
    """Pull ``(model, prompt_tokens, completion_tokens)`` from a
    response. Tolerant of missing fields — returns zeros instead
    of raising so metering never breaks the call site.
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return "", 0, 0
    model = getattr(response, "model", "") or ""
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    return model, prompt, completion


def instrument_client(
    client: Any,
    scope: str | None = None,
    quota_usd_daily: float | None = None,
) -> Any:
    """Wrap an ``AsyncOpenAI`` client so every
    ``chat.completions.create`` and ``embeddings.create`` call
    records token usage against ``scope``.

    Phase 8.5: if ``quota_usd_daily`` is set, the wrapper
    calls ``raise_if_over_quota`` BEFORE the inner create —
    blocking the call before it costs money. ``None`` is
    unlimited and matches Phase 7.4's prior wrap behaviour
    (no-op pre-check).

    Returns the same client (for fluent construction). Idempotent
    — calling on an already-instrumented client is a no-op,
    guarding against double-counting when the brain reinitialises
    its clients across event loops.

    ``scope=None`` buckets calls under ``"default"`` (matches the
    ContextVar default value).

    Relies on the OpenAI SDK caching ``client.chat`` and
    ``client.embeddings`` as ``cached_property``; if a future
    SDK rev re-instantiates those each access, the monkey-patch
    silently breaks and ``spend_usd`` flatlines at 0 (no
    exception). Caught by ``test_spend_usd_reflects_recorded_usage``
    when wiring is in place via ``record_chat_usage`` directly,
    but the SDK-level wrap should still be smoke-tested if the
    SDK version is bumped.
    """
    effective_scope = scope or _DEFAULT_SCOPE
    effective_quota = quota_usd_daily
    if getattr(client, _SENTINEL_ATTR, False):
        return client

    orig_chat_create  = client.chat.completions.create
    orig_embed_create = client.embeddings.create

    async def _wrapped_chat_create(*args, **kwargs):
        # Phase 8.5: pre-call quota check. QuotaExceeded
        # propagates up — caller (FastAPI handler at
        # api/app.py) translates to 429 with the locked body.
        raise_if_over_quota(effective_scope, effective_quota)
        t0 = time.perf_counter()
        try:
            response = await orig_chat_create(*args, **kwargs)
        finally:
            _note_call("chat", (time.perf_counter() - t0) * 1000)
        try:
            model, prompt, completion = _extract_tokens(response)
            if prompt or completion:
                record_chat_usage(
                    effective_scope,
                    model or kwargs.get("model", ""),
                    prompt,
                    completion,
                )
        except Exception:
            # Metering must NEVER convert a successful LLM call
            # into a failure for the caller.
            logger.debug(
                "openai_cost: failed to record chat usage",
                exc_info=True,
            )
        return response

    async def _wrapped_embed_create(*args, **kwargs):
        # Phase 8.5: embeddings also count against the quota
        # (they cost money). Check before the underlying call.
        raise_if_over_quota(effective_scope, effective_quota)
        t0 = time.perf_counter()
        try:
            response = await orig_embed_create(*args, **kwargs)
        finally:
            _note_call("embedding", (time.perf_counter() - t0) * 1000)
        try:
            usage = getattr(response, "usage", None)
            if usage is not None:
                # Embedding usage has prompt_tokens or
                # total_tokens depending on SDK version.
                tokens = int(
                    getattr(usage, "prompt_tokens", 0)
                    or getattr(usage, "total_tokens", 0)
                    or 0
                )
                if tokens:
                    model = (
                        getattr(response, "model", "")
                        or kwargs.get("model", "")
                    )
                    record_embedding_usage(
                        effective_scope, model, tokens,
                    )
        except Exception:
            logger.debug(
                "openai_cost: failed to record embedding usage",
                exc_info=True,
            )
        return response

    client.chat.completions.create = _wrapped_chat_create
    client.embeddings.create       = _wrapped_embed_create
    setattr(client, _SENTINEL_ATTR, True)
    return client
