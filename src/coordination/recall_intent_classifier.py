"""LLM-based recall-intent classifier — semantic, not pattern.

Replaces the hardcoded keyword classifier in
``interaction_recall.is_recall_intent`` as the primary path.
Returns a confidence score ``[0.0, 1.0]`` for whether the user
query is asking a *yes/no / count-of-occurrences* recall question
(answerable from ``events.jsonl``) vs a *content lookup*
(needs the full brain retrieval pipeline).

**Why LLM, not keywords.** Phase 3 lesson from LoCoMo
(memory note: Compression Lesson): rule-based classification
cost -4.5 % LoCoMo accuracy because real queries are
semantically rich and pattern matching false-positives
propagate into wrong retrieval paths downstream. Hardcoded
keywords also broke on the actual UI bug:
"What do you remember about me?" hit the substring
``do you remember`` → wrong fast-path → canned
``Yes — N times`` reply instead of memory content.

**Cost / latency.** gpt-4o-mini, ~80-token prompt, ~10-token
JSON output. ~$0.00002 per classify call, ~150-300 ms. Cached
by md5(query) so repeated queries hit free. Restart wipes.

**Fallback.** Any LLM error (no key, timeout, parse failure)
returns ``None`` so the caller can fall back to the keyword
classifier — brain pipeline keeps moving even without
OpenAI connectivity.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


_CLASSIFIER_PROMPT = """\
Classify this user query into ONE of two intents:

  - recall_yes_no: asking WHETHER a past event happened, HOW MANY \
TIMES it happened, or WHEN it most recently happened. Expected \
answer is a yes/no + count + timestamp from event log. Examples:
      - "did I greet you today?"
      - "have we discussed this before?"
      - "how many times have I mentioned X?"
      - "你还记得那次我们...吗"
      - "我跟你打过招呼吗"

  - content_lookup: asking WHAT/WHO/WHERE/WHY/HOW about a person, \
fact, or memory. Expected answer is the actual memory content. \
Examples:
      - "what do you remember about me?"
      - "tell me about my favorite color"
      - "who did I meet yesterday?"
      - "告诉我你还记得什么"
      - "我之前说过什么"
      - "我是谁"

Return ONLY a JSON object on one line:
  {{"intent": "recall_yes_no" | "content_lookup", "confidence": 0.X}}

Query: "{query}"
"""

DEFAULT_THRESHOLD: float = 0.7
_CACHE_KEY_LEN: int = 16
_MAX_INPUT_FOR_LLM: int = 200

# In-memory cache: md5(normalized query) → recall_yes_no score.
# Same pattern as ``AdaptiveConfigManager._cache``. Restart wipes.
_score_cache: dict[str, float] = {}


def _cache_key(query: str) -> str:
    return hashlib.md5(
        query.lower().strip().encode("utf-8")
    ).hexdigest()[:_CACHE_KEY_LEN]


async def classify_recall_intent_llm(query: Any) -> Optional[float]:
    """Return the recall_yes_no confidence in ``[0.0, 1.0]``.

    ``None`` on any failure path so the caller can choose to
    fall back (typically to the keyword classifier).

    Caches by normalized-query md5 so re-classifying the same
    query is free after the first call.
    """
    if not isinstance(query, str):
        return None
    text = query.strip()
    if not text or len(text) > _MAX_INPUT_FOR_LLM:
        return None

    key = _cache_key(text)
    cached = _score_cache.get(key)
    if cached is not None:
        return cached

    if not os.getenv("OPENAI_API_KEY"):
        logger.debug(
            "recall_intent_classifier: no OPENAI_API_KEY; "
            "caller should fall back",
        )
        return None

    try:
        # Lazy imports keep this module test-isolated; the shared
        # client manager pulls in coordinator-side wiring.
        from src.core.constants import DEFAULT_LLM_MODEL
        from src.services.shared_openai_client import (
            shared_client_manager,
        )

        client = await shared_client_manager.get_chat_client()
        prompt = _CLASSIFIER_PROMPT.format(
            query=text[:_MAX_INPUT_FOR_LLM],
        )
        response = await client.chat.completions.create(
            model       = DEFAULT_LLM_MODEL,
            messages    = [{"role": "user", "content": prompt}],
            temperature = 0.0,
            max_tokens  = 60,
        )
        content = response.choices[0].message.content.strip()
        if "{" not in content or "}" not in content:
            return None

        payload = json.loads(
            content[content.index("{"): content.rindex("}") + 1]
        )
        intent     = payload.get("intent")
        confidence = float(payload.get("confidence", 0.0))
        confidence = max(0.0, min(1.0, confidence))

        # Score is recall_yes_no probability. content_lookup with
        # confidence c → recall probability = 1 - c. Unknown
        # intent gets 0 (defaults to not-recall, fall-through
        # to brain pipeline — the safe direction).
        if intent == "recall_yes_no":
            score = confidence
        elif intent == "content_lookup":
            score = 1.0 - confidence
        else:
            score = 0.0

        _score_cache[key] = score
        logger.debug(
            "recall_intent_classifier: %r → intent=%s conf=%.2f score=%.2f",
            text[:60], intent, confidence, score,
        )
        return score

    except Exception as e:  # noqa: BLE001
        logger.debug(
            "recall_intent_classifier LLM error: %s", e,
        )
        return None


async def is_recall_intent_async(
    user_input: Any,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    keyword_fallback: Optional[Callable[[Any], bool]] = None,
) -> bool:
    """LLM-first recall-intent gate.

    Primary: LLM classifier returns a confidence score; ``True``
    iff score ``>= threshold``.

    Fallback: when the LLM path returns ``None`` (no key,
    timeout, parse failure) and ``keyword_fallback`` is
    supplied, defer to it. ``None`` fallback + ``None`` LLM
    score → ``False`` (don't fast-path on ambiguity).
    """
    score = await classify_recall_intent_llm(user_input)
    if score is None:
        if keyword_fallback is None:
            return False
        try:
            return bool(keyword_fallback(user_input))
        except Exception:  # noqa: BLE001
            return False
    return score >= threshold


def _reset_cache_for_tests() -> None:
    """Test-only cache clear."""
    _score_cache.clear()
