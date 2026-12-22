"""Unit tests for src.services.openai_cost — token + USD metering.

Locks the contract that flips ``openai.spend_usd`` on
``/v1/system/ops-status`` from the ``"not_instrumented"`` literal
to a real float. Same module-level-counter pattern as
``src/api/metrics.py``.

The module exposes:

  - ``record_chat_usage(scope, model, prompt_tokens, completion_tokens)``
  - ``record_embedding_usage(scope, model, tokens)``
  - read accessors: ``prompt_tokens_total``, ``completion_tokens_total``,
    ``embedding_tokens_total``, ``spend_usd_total``
  - ``reset_openai_cost()`` test-only zero-out
  - ``instrument_client(client)`` — wraps an ``AsyncOpenAI`` client
    in place so its ``chat.completions.create`` and
    ``embeddings.create`` calls record usage. Idempotent.

Pricing is a snapshot table (per 1M tokens, USD). Unknown models
accumulate tokens but $0 cost (correct for local / self-hosted
LLMs; un-priced OpenAI-compatible providers would need a table
extension).
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_cost():
    """Zero counters around each test so they start clean."""
    from src.services.openai_cost import reset_openai_cost
    reset_openai_cost()
    try:
        yield
    finally:
        reset_openai_cost()


# --------------------------------------------------------------------- #
# 1. record_chat_usage — accumulation + pricing math                    #
# --------------------------------------------------------------------- #

class TestRecordChatUsage:
    def test_accumulates_prompt_and_completion_tokens(self):
        from src.services.openai_cost import (
            completion_tokens_total,
            prompt_tokens_total,
            record_chat_usage,
        )
        record_chat_usage(None, "gpt-4o-mini", 100, 50)
        record_chat_usage(None, "gpt-4o-mini", 200, 75)
        assert prompt_tokens_total() == 300
        assert completion_tokens_total() == 125

    def test_gpt_4o_mini_pricing(self):
        # gpt-4o-mini: $0.15 / 1M input, $0.60 / 1M output
        # 1_000_000 input + 1_000_000 output = $0.75
        from src.services.openai_cost import (
            record_chat_usage,
            spend_usd_total,
        )
        record_chat_usage(None, "gpt-4o-mini", 1_000_000, 1_000_000)
        assert spend_usd_total() == pytest.approx(0.75, rel=1e-9)

    def test_gpt_4o_pricing(self):
        # gpt-4o: $2.50 / 1M input, $10.00 / 1M output
        # 1M input + 1M output = $12.50
        from src.services.openai_cost import (
            record_chat_usage,
            spend_usd_total,
        )
        record_chat_usage(None, "gpt-4o", 1_000_000, 1_000_000)
        assert spend_usd_total() == pytest.approx(12.50, rel=1e-9)

    def test_dated_model_alias_strips_date_suffix(self):
        # gpt-4o-2024-08-06 → priced same as gpt-4o.
        # Locked because OpenAI periodically renames stable
        # models with a date suffix; we shouldn't silently
        # drop their cost to 0.
        from src.services.openai_cost import (
            record_chat_usage,
            spend_usd_total,
        )
        record_chat_usage(None, "gpt-4o-2024-08-06", 1_000_000, 0)
        assert spend_usd_total() == pytest.approx(2.50, rel=1e-9)

    def test_unknown_model_accumulates_tokens_zero_cost(self):
        # Local / self-hosted / un-priced OpenAI-compatible
        # provider — count tokens, charge $0. Operator can
        # extend the table; we don't invent a default price.
        from src.services.openai_cost import (
            prompt_tokens_total,
            record_chat_usage,
            spend_usd_total,
        )
        record_chat_usage(None, "some-local-llm-7b", 500, 200)
        assert prompt_tokens_total() == 500
        assert spend_usd_total() == 0.0


# --------------------------------------------------------------------- #
# 2. record_embedding_usage                                             #
# --------------------------------------------------------------------- #

class TestRecordEmbeddingUsage:
    def test_accumulates_embedding_tokens(self):
        from src.services.openai_cost import (
            embedding_tokens_total,
            record_embedding_usage,
        )
        record_embedding_usage(None, "text-embedding-3-small", 1_000)
        record_embedding_usage(None, "text-embedding-3-small", 500)
        assert embedding_tokens_total() == 1_500

    def test_embedding_pricing(self):
        # text-embedding-3-small: $0.02 / 1M tokens
        from src.services.openai_cost import (
            record_embedding_usage,
            spend_usd_total,
        )
        record_embedding_usage(None, "text-embedding-3-small", 1_000_000)
        assert spend_usd_total() == pytest.approx(0.02, rel=1e-9)

    def test_embedding_does_not_increment_chat_tokens(self):
        from src.services.openai_cost import (
            completion_tokens_total,
            prompt_tokens_total,
            record_embedding_usage,
        )
        record_embedding_usage(None, "text-embedding-3-small", 10_000)
        assert prompt_tokens_total() == 0
        assert completion_tokens_total() == 0


# --------------------------------------------------------------------- #
# 3. reset_openai_cost                                                  #
# --------------------------------------------------------------------- #

class TestResetOpenAICost:
    def test_reset_zeros_everything(self):
        from src.services.openai_cost import (
            completion_tokens_total,
            embedding_tokens_total,
            prompt_tokens_total,
            record_chat_usage,
            record_embedding_usage,
            reset_openai_cost,
            spend_usd_total,
        )
        record_chat_usage(None, "gpt-4o-mini", 100, 50)
        record_embedding_usage(None, "text-embedding-3-small", 1_000)
        assert spend_usd_total() > 0
        reset_openai_cost()
        assert prompt_tokens_total() == 0
        assert completion_tokens_total() == 0
        assert embedding_tokens_total() == 0
        assert spend_usd_total() == 0.0


# --------------------------------------------------------------------- #
# 4. instrument_client — wraps a fake OpenAI client                     #
# --------------------------------------------------------------------- #


class _FakeUsage:
    def __init__(self, prompt_tokens: int = 0, completion_tokens: int = 0):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = prompt_tokens + completion_tokens


class _FakeChatResponse:
    def __init__(self, model: str, prompt: int, completion: int):
        self.model = model
        self.usage = _FakeUsage(prompt, completion)


class _FakeEmbedResponse:
    def __init__(self, model: str, tokens: int):
        self.model = model
        self.usage = _FakeUsage(prompt_tokens=tokens)


class _FakeCompletions:
    def __init__(self, response):
        self._response = response
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        return self._response


class _FakeEmbeddings:
    def __init__(self, response):
        self._response = response
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        return self._response


class _FakeChatNamespace:
    def __init__(self, response):
        self.completions = _FakeCompletions(response)


class _FakeClient:
    """Mimics the AsyncOpenAI shape we wrap — ``client.chat.completions
    .create`` and ``client.embeddings.create``. No network."""

    def __init__(self, chat_response=None, embed_response=None):
        self.chat = _FakeChatNamespace(
            chat_response or _FakeChatResponse("gpt-4o-mini", 100, 50)
        )
        self.embeddings = _FakeEmbeddings(
            embed_response or _FakeEmbedResponse(
                "text-embedding-3-small", 200,
            )
        )


class TestInstrumentClient:
    @pytest.mark.asyncio
    async def test_chat_call_records_usage(self):
        from src.services.openai_cost import (
            completion_tokens_total,
            instrument_client,
            prompt_tokens_total,
            spend_usd_total,
        )
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        instrument_client(client)
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert prompt_tokens_total() == 100
        assert completion_tokens_total() == 50
        # 100 input @ $0.15/1M + 50 output @ $0.60/1M
        # = 0.000015 + 0.00003 = 0.000045
        assert spend_usd_total() == pytest.approx(0.000045, rel=1e-6)

    @pytest.mark.asyncio
    async def test_embedding_call_records_usage(self):
        from src.services.openai_cost import (
            embedding_tokens_total,
            instrument_client,
            spend_usd_total,
        )
        client = _FakeClient(
            embed_response=_FakeEmbedResponse(
                "text-embedding-3-small", 1_000_000,
            ),
        )
        instrument_client(client)
        await client.embeddings.create(
            model="text-embedding-3-small",
            input="hi",
        )
        assert embedding_tokens_total() == 1_000_000
        assert spend_usd_total() == pytest.approx(0.02, rel=1e-9)

    @pytest.mark.asyncio
    async def test_instrument_is_idempotent(self):
        # Wrapping twice must not double-count. The brain
        # initialisation path may reset and re-init the client;
        # if we re-wrapped on top of an already-wrapped create,
        # one call would record twice and spend would be wrong.
        from src.services.openai_cost import (
            instrument_client,
            prompt_tokens_total,
        )
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        instrument_client(client)
        instrument_client(client)
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert prompt_tokens_total() == 100  # not 200

    @pytest.mark.asyncio
    async def test_response_without_usage_does_not_crash(self):
        # Some SDK paths (streaming, partial responses) may not
        # populate ``response.usage``. Metering must NEVER raise
        # — that would convert a successful LLM call into a
        # failed one for the caller. Just silently skip the
        # increment.
        from src.services.openai_cost import (
            instrument_client,
            prompt_tokens_total,
        )

        class _NoUsageResponse:
            model = "gpt-4o-mini"
            usage = None

        client = _FakeClient()
        client.chat.completions = _FakeCompletions(_NoUsageResponse())
        instrument_client(client)
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert prompt_tokens_total() == 0  # nothing recorded, no exception


# --------------------------------------------------------------------- #
# 5. Per-scope cost accounting — Phase 7.6                              #
# --------------------------------------------------------------------- #

class TestPerScopeAccounting:
    """The cost meter takes a scope arg. Global totals are
    the sum across scopes; ``per_scope_usage()`` returns the
    breakdown. Required by Phase 7.6 to surface
    ``per_scope_spend`` on ops-status.
    """

    def test_record_chat_usage_with_scope(self):
        from src.services.openai_cost import (
            per_scope_usage,
            prompt_tokens_total,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 100, 50)
        # Global total reflects the call (backward-compat).
        assert prompt_tokens_total() == 100
        # Per-scope breakdown carries the same call.
        per_scope = per_scope_usage()
        assert "alice" in per_scope
        assert per_scope["alice"]["prompt_tokens"] == 100
        assert per_scope["alice"]["completion_tokens"] == 50
        assert per_scope["alice"]["embedding_tokens"] == 0

    def test_per_scope_spend_usd_correct(self):
        # gpt-4o-mini: $0.15 / 1M input, $0.60 / 1M output.
        # 1M input + 1M output = $0.75
        from src.services.openai_cost import (
            per_scope_usage,
            record_chat_usage,
        )
        record_chat_usage(
            "alice", "gpt-4o-mini", 1_000_000, 1_000_000,
        )
        assert per_scope_usage()["alice"]["spend_usd"] == (
            pytest.approx(0.75, rel=1e-9)
        )

    def test_multiple_scopes_separate_buckets(self):
        from src.services.openai_cost import (
            per_scope_usage,
            prompt_tokens_total,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 100, 50)
        record_chat_usage("bob",   "gpt-4o-mini", 200, 100)
        record_chat_usage("alice", "gpt-4o-mini", 50, 25)
        per_scope = per_scope_usage()
        # alice accumulates across her calls
        assert per_scope["alice"]["prompt_tokens"] == 150
        assert per_scope["alice"]["completion_tokens"] == 75
        # bob is isolated
        assert per_scope["bob"]["prompt_tokens"] == 200
        assert per_scope["bob"]["completion_tokens"] == 100
        # global total is the sum
        assert prompt_tokens_total() == 350

    def test_embedding_usage_tagged_to_scope(self):
        from src.services.openai_cost import (
            embedding_tokens_total,
            per_scope_usage,
            record_embedding_usage,
        )
        record_embedding_usage(
            "alice", "text-embedding-3-small", 5_000,
        )
        assert per_scope_usage()["alice"]["embedding_tokens"] == 5_000
        # Global total reflects.
        assert embedding_tokens_total() == 5_000

    def test_none_scope_buckets_under_default(self):
        # Calls without an explicit scope (legacy callers,
        # tests, etc) bucket under "default" — matches the
        # ContextVar's default value.
        from src.services.openai_cost import (
            per_scope_usage,
            record_chat_usage,
        )
        record_chat_usage(None, "gpt-4o-mini", 100, 50)
        per_scope = per_scope_usage()
        assert "default" in per_scope
        assert per_scope["default"]["prompt_tokens"] == 100

    def test_scope_with_no_calls_absent_from_dict(self):
        # per_scope_usage returns only scopes that have
        # actually been recorded against — no zero-row
        # padding. Configuration-only scopes (manifest set,
        # never used) don't appear.
        from src.services.openai_cost import (
            per_scope_usage,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 1, 1)
        assert "bob" not in per_scope_usage()

    def test_reset_clears_per_scope_buckets(self):
        from src.services.openai_cost import (
            per_scope_usage,
            record_chat_usage,
            reset_openai_cost,
        )
        record_chat_usage("alice", "gpt-4o-mini", 100, 50)
        assert per_scope_usage()["alice"]["prompt_tokens"] == 100
        reset_openai_cost()
        assert per_scope_usage() == {}

    @pytest.mark.asyncio
    async def test_instrument_client_carries_scope_through(self):
        # instrument_client(client, scope="alice") closes
        # over the scope. Calls on the wrapped client go into
        # alice's bucket, even though the call site doesn't
        # pass scope explicitly.
        from src.services.openai_cost import (
            instrument_client,
            per_scope_usage,
        )
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        instrument_client(client, scope="alice")
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert per_scope_usage()["alice"]["prompt_tokens"] == 100

    @pytest.mark.asyncio
    async def test_instrument_client_default_scope_when_unset(self):
        # Backward-compat: instrument_client without scope
        # arg buckets under "default".
        from src.services.openai_cost import (
            instrument_client,
            per_scope_usage,
        )
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        instrument_client(client)  # no scope
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert per_scope_usage()["default"]["prompt_tokens"] == 100


# --------------------------------------------------------------------- #
# 6. Phase 8 — daily-windowed buckets + QuotaExceeded                   #
# --------------------------------------------------------------------- #


class TestDailyWindow:
    """Per-scope spend has a daily UTC window. record_chat_usage
    transparently rolls the bucket when the day changes.
    Locks Phase 8.4 contract.
    """

    def test_daily_spend_starts_zero(self):
        from src.services.openai_cost import daily_spend_usd
        # Fresh process, fresh scope → 0.0
        assert daily_spend_usd("never-seen") == 0.0

    def test_daily_spend_reflects_recorded_chat(self):
        from src.services.openai_cost import (
            daily_spend_usd,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 1_000_000, 1_000_000)
        # 1M input + 1M output @ gpt-4o-mini = $0.75
        assert daily_spend_usd("alice") == pytest.approx(0.75, rel=1e-9)

    def test_daily_rolls_at_utc_midnight(self, monkeypatch):
        # On a fresh UTC day, the daily bucket resets even
        # though the per-scope lifetime bucket keeps
        # accumulating. Lock: daily_spend_usd reads today.
        from datetime import date, datetime, timezone
        from src.services.openai_cost import (
            daily_spend_usd,
            per_scope_usage,
            record_chat_usage,
        )
        # Pin "today" to 2026-05-12.
        fixed_yesterday = date(2026, 5, 12)
        fixed_today     = date(2026, 5, 13)

        import src.services.openai_cost as oc
        monkeypatch.setattr(oc, "_today_utc", lambda: fixed_yesterday)
        record_chat_usage("alice", "gpt-4o-mini", 1_000_000, 1_000_000)
        assert daily_spend_usd("alice") == pytest.approx(0.75)

        # Day rolls — daily resets to 0, lifetime stays.
        monkeypatch.setattr(oc, "_today_utc", lambda: fixed_today)
        assert daily_spend_usd("alice") == 0.0
        # Lifetime per-scope view still has yesterday's spend.
        assert per_scope_usage()["alice"]["spend_usd"] == (
            pytest.approx(0.75)
        )


class TestQuotaExceeded:
    """Cost meter exposes an over-quota check + a raise
    helper. Phase 8.4 contract. The instrument_client wrapper
    in Phase 8.5 reads these at the call site.
    """

    def test_no_quota_is_unlimited(self):
        # Quota None → over_quota always False.
        from src.services.openai_cost import (
            over_quota,
            record_chat_usage,
        )
        # Whatever the spend, no quota = no enforcement.
        record_chat_usage("alice", "gpt-4o-mini", 5_000_000, 5_000_000)
        assert over_quota("alice", quota_usd=None) is False

    def test_under_quota_allows(self):
        from src.services.openai_cost import (
            over_quota,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 100, 50)
        assert over_quota("alice", quota_usd=1.00) is False

    def test_over_quota_blocks(self):
        from src.services.openai_cost import (
            over_quota,
            record_chat_usage,
        )
        # gpt-4o-mini: $0.15 / 1M input, $0.60 / 1M output
        # 1M+1M = $0.75 > $0.50 ceiling
        record_chat_usage("alice", "gpt-4o-mini", 1_000_000, 1_000_000)
        assert over_quota("alice", quota_usd=0.50) is True

    def test_raise_if_over_no_quota_noop(self):
        from src.services.openai_cost import raise_if_over_quota
        # No quota → no-op even on a fresh unknown scope.
        raise_if_over_quota("never-seen", quota_usd=None)

    def test_raise_if_over_under(self):
        from src.services.openai_cost import (
            raise_if_over_quota,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 100, 50)
        raise_if_over_quota("alice", quota_usd=1.00)  # under, no raise

    def test_raise_if_over_blocks_with_QuotaExceeded(self):
        from src.services.openai_cost import (
            QuotaExceeded,
            raise_if_over_quota,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 1_000_000, 1_000_000)
        with pytest.raises(QuotaExceeded) as exc_info:
            raise_if_over_quota("alice", quota_usd=0.50)
        # Locked: exception carries the operator-actionable
        # fields so the HTTP layer builds a 429 body.
        exc = exc_info.value
        assert exc.scope == "alice"
        assert exc.limit_usd == pytest.approx(0.50)
        assert exc.spent_usd == pytest.approx(0.75)
        assert exc.window == "daily"
        # resets_at is the next UTC midnight ISO string.
        import re
        assert re.match(
            r"^\d{4}-\d{2}-\d{2}T00:00:00.*Z$", exc.resets_at,
        ), exc.resets_at


# --------------------------------------------------------------------- #
# 7. Phase 8.5 — instrument_client honours quota                        #
# --------------------------------------------------------------------- #


class TestInstrumentClientWithQuota:
    """instrument_client(client, scope, quota_usd_daily=...)
    raises QuotaExceeded BEFORE forwarding to the underlying
    chat.completions.create — blocking the call before it
    costs money. Locks Phase 8.5 contract.
    """

    @pytest.mark.asyncio
    async def test_quota_none_never_blocks(self):
        from src.services.openai_cost import (
            instrument_client,
            record_chat_usage,
        )
        # Pre-spend a lot. Without a quota, calls still go.
        record_chat_usage("alice", "gpt-4o-mini", 5_000_000, 5_000_000)
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        instrument_client(client, scope="alice", quota_usd_daily=None)
        # Should NOT raise.
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )

    @pytest.mark.asyncio
    async def test_under_quota_calls_through(self):
        from src.services.openai_cost import (
            instrument_client,
            record_chat_usage,
        )
        # Pre-spend $0.01. Quota $1 → still under.
        record_chat_usage("alice", "gpt-4o-mini", 1_000, 500)
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        instrument_client(client, scope="alice", quota_usd_daily=1.00)
        # Should NOT raise.
        response = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert response is not None

    @pytest.mark.asyncio
    async def test_over_quota_raises_before_call(self):
        # Daily spend already exceeds ceiling. The wrapper
        # MUST NOT forward to the inner create — verify the
        # FakeCompletions.calls counter doesn't tick.
        from src.services.openai_cost import (
            QuotaExceeded,
            instrument_client,
            record_chat_usage,
        )
        record_chat_usage("alice", "gpt-4o-mini", 1_000_000, 1_000_000)
        # Spent $0.75; ceiling $0.50 → over.
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        completions = client.chat.completions
        instrument_client(client, scope="alice", quota_usd_daily=0.50)
        with pytest.raises(QuotaExceeded):
            await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "hi"}],
            )
        # Inner create never invoked.
        assert completions.calls == 0

    @pytest.mark.asyncio
    async def test_daily_reset_clears_quota_block(
        self, monkeypatch,
    ):
        # Yesterday alice blew the budget. Today, fresh.
        import src.services.openai_cost as oc
        from datetime import date
        from src.services.openai_cost import (
            instrument_client,
            record_chat_usage,
        )
        monkeypatch.setattr(oc, "_today_utc", lambda: date(2026, 5, 12))
        record_chat_usage("alice", "gpt-4o-mini", 1_000_000, 1_000_000)
        # Day rolls.
        monkeypatch.setattr(oc, "_today_utc", lambda: date(2026, 5, 13))
        client = _FakeClient(
            chat_response=_FakeChatResponse("gpt-4o-mini", 100, 50),
        )
        instrument_client(client, scope="alice", quota_usd_daily=0.50)
        # Should NOT raise — yesterday's spend doesn't count.
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
