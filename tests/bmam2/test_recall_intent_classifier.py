"""LLM-based recall-intent classifier — unit contract.

Locks the contract from
``src/coordination/recall_intent_classifier.py``:

  - Score in [0.0, 1.0] from LLM, threshold-gated to bool
  - Cache by md5(query) — repeat queries hit free
  - Fallback callable invoked on LLM error / no key / parse fail
  - Tolerant of non-string / empty / oversized inputs
  - Symmetric scoring: recall_yes_no with conf c → score c;
    content_lookup with conf c → score 1-c

LLM is mocked everywhere — no network, no cost.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def _reset_cache_and_env(monkeypatch):
    """Each test starts with a clean cache and a known env."""
    from src.coordination.recall_intent_classifier import (
        _reset_cache_for_tests,
    )
    _reset_cache_for_tests()
    # Default: OPENAI_API_KEY set so the LLM path is allowed to
    # run (under mock). Individual tests override to test the
    # no-key fallback path.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    yield
    _reset_cache_for_tests()


def _mock_llm_response(intent: str, confidence: float):
    """Build a fake AsyncOpenAI client whose
    ``chat.completions.create`` returns the JSON the classifier
    expects."""
    import json as _json
    fake = AsyncMock()
    response = AsyncMock()
    response.choices = [AsyncMock()]
    response.choices[0].message.content = _json.dumps({
        "intent": intent,
        "confidence": confidence,
    })
    fake.chat.completions.create = AsyncMock(return_value=response)
    return fake


# --------------------------------------------------------------------- #
# 1. classify_recall_intent_llm — scoring                                #
# --------------------------------------------------------------------- #

class TestClassifyScoring:
    @pytest.mark.asyncio
    async def test_recall_yes_no_high_confidence_returns_score(self):
        from src.coordination import recall_intent_classifier as r
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=_mock_llm_response("recall_yes_no", 0.92)),
        ):
            score = await r.classify_recall_intent_llm(
                "did i greet you this morning"
            )
        assert score == pytest.approx(0.92)

    @pytest.mark.asyncio
    async def test_content_lookup_inverts_to_low_recall_score(self):
        # content_lookup with conf 0.95 → recall score 0.05.
        from src.coordination import recall_intent_classifier as r
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=_mock_llm_response("content_lookup", 0.95)),
        ):
            score = await r.classify_recall_intent_llm(
                "what do you remember about me?"
            )
        assert score == pytest.approx(0.05)

    @pytest.mark.asyncio
    async def test_unknown_intent_returns_zero(self):
        from src.coordination import recall_intent_classifier as r
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=_mock_llm_response("garbage", 0.99)),
        ):
            score = await r.classify_recall_intent_llm("x")
        assert score == 0.0


# --------------------------------------------------------------------- #
# 2. Caching                                                            #
# --------------------------------------------------------------------- #

class TestCaching:
    @pytest.mark.asyncio
    async def test_same_query_cached(self):
        from src.coordination import recall_intent_classifier as r
        fake = _mock_llm_response("recall_yes_no", 0.8)
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=fake),
        ):
            s1 = await r.classify_recall_intent_llm("did i say hi")
            s2 = await r.classify_recall_intent_llm("did i say hi")
        assert s1 == s2 == pytest.approx(0.8)
        # LLM hit ONCE — second call cached.
        assert fake.chat.completions.create.await_count == 1

    @pytest.mark.asyncio
    async def test_normalized_cache_key_case_insensitive(self):
        # `"DID I SAY HI"` and `"did i say hi"` hit the same cache
        # entry — the classifier normalises (lower + strip) before
        # hashing.
        from src.coordination import recall_intent_classifier as r
        fake = _mock_llm_response("recall_yes_no", 0.8)
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=fake),
        ):
            await r.classify_recall_intent_llm("did i say hi")
            await r.classify_recall_intent_llm("DID I SAY HI")
            await r.classify_recall_intent_llm("  did i say hi  ")
        assert fake.chat.completions.create.await_count == 1


# --------------------------------------------------------------------- #
# 3. Edge inputs                                                        #
# --------------------------------------------------------------------- #

class TestEdgeInputs:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [None, 0, 1.5, [], {}, b"bytes"])
    async def test_non_string_returns_none(self, bad):
        from src.coordination import recall_intent_classifier as r
        score = await r.classify_recall_intent_llm(bad)
        assert score is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["", "   ", "\n\t"])
    async def test_empty_string_returns_none(self, text):
        from src.coordination import recall_intent_classifier as r
        score = await r.classify_recall_intent_llm(text)
        assert score is None

    @pytest.mark.asyncio
    async def test_oversized_input_returns_none(self):
        from src.coordination import recall_intent_classifier as r
        big = "a" * 5000
        score = await r.classify_recall_intent_llm(big)
        assert score is None


# --------------------------------------------------------------------- #
# 4. LLM error / no key path                                            #
# --------------------------------------------------------------------- #

class TestLLMFailureFallback:
    @pytest.mark.asyncio
    async def test_no_openai_key_returns_none(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        from src.coordination import recall_intent_classifier as r
        score = await r.classify_recall_intent_llm("did i say hi")
        assert score is None

    @pytest.mark.asyncio
    async def test_llm_exception_returns_none(self):
        from src.coordination import recall_intent_classifier as r
        fake = AsyncMock()
        fake.chat.completions.create = AsyncMock(
            side_effect=RuntimeError("network down")
        )
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=fake),
        ):
            score = await r.classify_recall_intent_llm("did i say hi")
        assert score is None

    @pytest.mark.asyncio
    async def test_malformed_json_returns_none(self):
        from src.coordination import recall_intent_classifier as r
        fake = AsyncMock()
        response = AsyncMock()
        response.choices = [AsyncMock()]
        response.choices[0].message.content = "not json at all"
        fake.chat.completions.create = AsyncMock(return_value=response)
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=fake),
        ):
            score = await r.classify_recall_intent_llm("did i say hi")
        assert score is None


# --------------------------------------------------------------------- #
# 5. is_recall_intent_async — threshold + keyword fallback              #
# --------------------------------------------------------------------- #

class TestIsRecallIntentAsync:
    @pytest.mark.asyncio
    async def test_above_threshold_returns_true(self):
        from src.coordination import recall_intent_classifier as r
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=_mock_llm_response("recall_yes_no", 0.9)),
        ):
            result = await r.is_recall_intent_async(
                "did i greet you today", threshold=0.7,
            )
        assert result is True

    @pytest.mark.asyncio
    async def test_below_threshold_returns_false(self):
        from src.coordination import recall_intent_classifier as r
        with patch(
            "src.services.shared_openai_client.shared_client_manager.get_chat_client",
            new=AsyncMock(return_value=_mock_llm_response("recall_yes_no", 0.4)),
        ):
            result = await r.is_recall_intent_async(
                "vague query", threshold=0.7,
            )
        assert result is False

    @pytest.mark.asyncio
    async def test_keyword_fallback_called_when_llm_none(self):
        # LLM unavailable (no key) → fall back to keyword.
        from src.coordination import recall_intent_classifier as r
        import os
        os.environ.pop("OPENAI_API_KEY", None)  # force fallback

        called = {"keyword": 0}

        def fake_keyword(query: Any) -> bool:
            called["keyword"] += 1
            return "did i" in str(query).lower()

        result_pos = await r.is_recall_intent_async(
            "did i greet you", keyword_fallback=fake_keyword,
        )
        result_neg = await r.is_recall_intent_async(
            "what is the weather", keyword_fallback=fake_keyword,
        )
        assert result_pos is True
        assert result_neg is False
        assert called["keyword"] == 2

    @pytest.mark.asyncio
    async def test_no_fallback_returns_false_on_llm_none(self):
        from src.coordination import recall_intent_classifier as r
        import os
        os.environ.pop("OPENAI_API_KEY", None)

        # No keyword_fallback supplied — LLM None and no
        # fallback → False (don't fast-path on ambiguity).
        result = await r.is_recall_intent_async("did i greet you")
        assert result is False
