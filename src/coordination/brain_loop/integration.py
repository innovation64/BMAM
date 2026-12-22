"""Wire the brain loop to a live BrainInspiredCoordinator (opt-in).

Enabled with ``BMAM_BRAIN_LOOP=circuit``. The loop reads the same
KeyValueMemoryStore the hippocampus writes to, and embeds queries with the
hippocampus's own embedding service, so query and memory vectors match (the
store path embeds "content [KEYWORDS: ...]").

Knobs (env, overridable per request via ``context``):
  BMAM_BRAIN_LOOP_DEADLINE_MS   retrieval deadline, default 400
  BMAM_BRAIN_LOOP_ESCALATION    "1" to allow the one PFC adjudication call, default 1
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from src.coordination.brain_loop.channels import (
    EntityChannel,
    HippocampusChannel,
    LexicalChannel,
    TimelineChannel,
    WorkingChannel,
)
from src.coordination.brain_loop.loop import BrainLoop
from src.coordination.brain_loop.types import Candidate, LoopConfig, LoopResult

logger = logging.getLogger(__name__)

_ADJUDICATE_PROMPT = (
    "You pick which memories best answer a question. Judge only from the memories' text and "
    "timestamps; prefer the one that states the answer directly and, if memories conflict, the "
    "one with the more specific and more recent evidence. Reply with a JSON array of memory ids, "
    "best first, and nothing else."
)


def enabled() -> bool:
    return os.getenv("BMAM_BRAIN_LOOP", "").strip().lower() == "circuit"


def _store_of(coordinator: Any):
    hip = getattr(coordinator, "hippocampus", None)
    return getattr(hip, "memory_store", None) or getattr(coordinator, "kv_memory_store", None)


async def _adjudicate(query: str, cands: List[Candidate]) -> List[str]:
    from src.core.constants import DEFAULT_LLM_MODEL
    from src.services.shared_openai_client import shared_client_manager

    listing = "\n".join(
        f'- id={c.memory_id} time={c.timestamp or "?"} text={c.content[:400]!r}' for c in cands
    )
    client = await shared_client_manager.get_chat_client()
    resp = await client.chat.completions.create(
        model=os.getenv("DEFAULT_MODEL") or DEFAULT_LLM_MODEL,
        messages=[
            {"role": "system", "content": _ADJUDICATE_PROMPT},
            {"role": "user", "content": f"Question: {query}\nMemories:\n{listing}"},
        ],
        temperature=0,
        max_tokens=200,
    )
    text = resp.choices[0].message.content or ""
    match = re.search(r"\[.*?\]", text, re.S)
    ids = json.loads(match.group(0)) if match else []
    return [str(i) for i in ids]


def loop_for(coordinator: Any) -> Optional[BrainLoop]:
    """Build (once per store instance) the loop for this coordinator."""
    store = _store_of(coordinator)
    if store is None:
        return None
    cached = getattr(coordinator, "_brain_loop_cache", None)
    if cached and cached[0] is store:
        return cached[1]

    hip = coordinator.hippocampus
    service = getattr(hip, "embedding_service", None)

    async def embed(text: str, image: Optional[str] = None) -> np.ndarray:
        if image and hasattr(service, "encode_media"):       # searching with a picture (src/memory/media.py)
            try:
                return np.asarray(await service.encode_media(text, image), dtype=np.float32)
            except Exception as exc:                          # text-only embedding server: search by the words
                logger.warning("image query fell back to text: %s", exc)
        return np.asarray(await service.encode_text(text), dtype=np.float32)

    try:
        from src.agents.brain_regions.hippocampus_agent.retrieval import extract_entities_from_query
    except Exception:  # pragma: no cover - optional
        extract_entities_from_query = lambda q: []  # noqa: E731

    lexical = LexicalChannel(store)
    channels = [lexical, TimelineChannel(store, lexical),
                EntityChannel(store, extract_entities_from_query), WorkingChannel()]
    if service is not None:
        channels.insert(0, HippocampusChannel(store, embed))
    loop = BrainLoop(channels, LoopConfig(), adjudicator=_adjudicate)
    coordinator._brain_loop_cache = (store, loop)
    return loop


def _to_dicts(result: LoopResult) -> List[Dict[str, Any]]:
    out = []
    for c in result.memories:
        meta = dict(c.metadata)
        meta["brain_loop"] = {"support": c.support, "strength": c.strength}
        out.append({
            "id": c.memory_id, "content": c.content, "score": round(c.evidence, 6),
            "memory_type": meta.get("memory_type", "episodic"),
            "brain_region": min(c.support, key=c.support.get) if c.support else "hippocampus",
            "timestamp": c.timestamp, "metadata": meta,
        })
    return out


async def circuit_retrieve(
    coordinator: Any, query: str, k: int, context: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[List[Dict[str, Any]], Dict[str, Any]]]:
    """Run one cognitive cycle. Returns (memory dicts, trace), or None if unavailable."""
    loop = loop_for(coordinator)
    if loop is None:
        return None
    ctx = dict(context or {})
    deadline = float(ctx.pop("deadline_ms", os.getenv("BMAM_BRAIN_LOOP_DEADLINE_MS", "400")))
    allow = ctx.pop("allow_escalation", os.getenv("BMAM_BRAIN_LOOP_ESCALATION", "1") == "1")
    result = await loop.run(query, k=k, deadline_ms=deadline, allow_escalation=bool(allow), context=ctx)
    logger.info("brain_loop path=%s conflict=%.2f llm=%d total_ms=%.0f channels=%s cut=%s",
                result.path, result.conflict, result.llm_calls, result.timings_ms.get("total", 0),
                result.channels_used, result.channels_cut)
    return _to_dicts(result), result.trace()
