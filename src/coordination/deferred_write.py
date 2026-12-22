"""Keep LLM work off the memory write path (brain-loop v3, "sleep" consolidation).

With ``BMAM_DEFER_WRITE_LLM=1`` a store does only cheap work synchronously (embedding, key/value
write, event log, keyword emotion tags, rule-based event boundaries). The LLM steps that the v1
write path ran inline are queued per scope and replayed offline by ``run_deferred`` (called from
the nightly job via ``POST /v1/brain/deferred/run``):

  consolidate  hippocampus -> temporal lobe consolidation decision (+ transfer)
  compress     LLM atomic-fact compression into temporal lobe + fact store
  shaping      adaptive memory shaping callback

Measured on one consumer GPU before this change: 4-5 LLM calls and 5.5-7 s per stored memory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)
_lock = threading.Lock()


def enabled() -> bool:
    return os.getenv("BMAM_DEFER_WRITE_LLM", "").strip().lower() in ("1", "true", "yes", "on")


def _scope() -> str:
    try:
        from src.api.tenant_scope import current_scope_id
        return current_scope_id() or "default"
    except Exception:
        return "default"


def _queue_path(scope: str) -> Path:
    root = Path(os.getenv("BMAM_DATA_ROOT", "data"))
    d = root / scope / "deferred"
    d.mkdir(parents=True, exist_ok=True)
    return d / "write_queue.jsonl"


def enqueue(kind: str, payload: Dict[str, Any], scope: str | None = None) -> None:
    scope = scope or _scope()
    rec = {"t": datetime.now(timezone.utc).isoformat(), "kind": kind, **payload}
    with _lock, _queue_path(scope).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def pending(scope: str) -> List[Dict[str, Any]]:
    p = _queue_path(scope)
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text("utf-8").splitlines() if x.strip()]


def _dead_path(scope: str) -> Path:
    return _queue_path(scope).with_name("dead.jsonl")


def dead_count(scope: str) -> int:
    p = _dead_path(scope)
    return sum(1 for x in p.read_text("utf-8").splitlines() if x.strip()) if p.exists() else 0


MAX_TRIES = 3          # an item that fails on this many runs goes to dead.jsonl instead of back to the queue
_running: set = set()  # scopes with a replay in progress (one at a time per scope)


def _ack(scope: str, n_taken: int, retry: List[Dict[str, Any]], dead: List[Dict[str, Any]]) -> None:
    """Drop the first ``n_taken`` queued items (the ones just replayed). Writers only ever append, so the
    taken items are still the head of the file; whatever was appended meanwhile is kept. Failed items go
    back at the tail (or to dead.jsonl). Atomic rewrite: a crash leaves either the old or the new file."""
    p = _queue_path(scope)
    with _lock:
        lines = [x for x in (p.read_text("utf-8").splitlines() if p.exists() else []) if x.strip()]
        rest = lines[n_taken:] + [json.dumps(it, ensure_ascii=False, default=str) for it in retry]
        tmp = p.with_suffix(".jsonl.tmp")
        tmp.write_text("".join(x + "\n" for x in rest), "utf-8")
        os.replace(tmp, p)
        if dead:
            with _dead_path(scope).open("a", encoding="utf-8") as f:
                for it in dead:
                    f.write(json.dumps(it, ensure_ascii=False, default=str) + "\n")


async def run_deferred(coordinator: Any, scope: str, limit: int = 500,
                       budget_s: float | None = None) -> Dict[str, Any]:
    """Replay queued LLM work for ``scope``, oldest first.

    Items leave the queue only after they were replayed (acknowledged every window of items), so a
    restart mid-run replays one window again instead of losing the rest of the night. ``budget_s`` stops
    starting new work after that many seconds; the caller loops until ``remaining`` is 0. Up to
    ``BMAM_DEFERRED_CONCURRENCY`` items (default 1) run at once, the same exposure as concurrent API
    writes. Failed items go back to the tail with a try count; after MAX_TRIES they go to dead.jsonl."""
    if scope in _running:
        return {"processed": 0, "failed": 0, "remaining": len(pending(scope)), "busy": True}
    _running.add(scope)
    try:
        with _lock:
            items = pending(scope)[:max(0, int(limit))]
        conc = max(1, int(os.getenv("BMAM_DEFERRED_CONCURRENCY", "1") or 1))
        window = max(conc, 10)
        t0 = time.monotonic()
        done = failed = to_dead = 0
        i = 0
        while i < len(items):
            if budget_s is not None and time.monotonic() - t0 > budget_s:
                break
            chunk = items[i:i + window]
            sem = asyncio.Semaphore(conc)

            async def one(it: Dict[str, Any]) -> Exception | None:
                async with sem:
                    try:
                        await _replay(coordinator, it)
                        return None
                    except Exception as e:  # noqa: BLE001 - one bad item must not stop the night
                        return e

            errs = await asyncio.gather(*(one(it) for it in chunk))
            retry, dead = [], []
            for it, e in zip(chunk, errs):
                if e is None:
                    done += 1
                    continue
                failed += 1
                logger.warning("deferred %s failed: %s", it.get("kind"), e)
                it = {**it, "tries": int(it.get("tries", 0)) + 1,
                      "last_error": f"{type(e).__name__}: {e}"[:300]}
                (dead if it["tries"] >= MAX_TRIES else retry).append(it)
            to_dead += len(dead)
            _ack(scope, len(chunk), retry, dead)
            i += len(chunk)
        out = {"processed": done, "failed": failed, "remaining": len(pending(scope)),
               "seconds": round(time.monotonic() - t0, 1)}
        if to_dead:
            out["dead"] = to_dead
        return out
    finally:
        _running.discard(scope)


async def _replay(coord: Any, it: Dict[str, Any]) -> None:
    kind = it.get("kind")
    if kind == "consolidate":
        hip = coord.hippocampus
        mem = getattr(hip, "memory_dict", {}).get(it["memory_id"])
        if mem is not None and getattr(hip, "temporal_lobe", None):
            if await hip._should_consolidate_memory(mem):
                await hip._consolidate_to_temporal_lobe(mem)
    elif kind == "compress":
        from src.memory.memory_compressor import MemoryCompressor
        facts = await MemoryCompressor(use_llm=True).compress_with_llm(
            it["content"], speaker=it.get("speaker"), context_date=it.get("date"))
        if facts and getattr(coord, "temporal_lobe", None):
            for fact in facts[:3]:
                await coord.temporal_lobe.store_memory(
                    content=fact["fact"], memory_subtype="semantic",
                    entities=[fact.get("entity", "")], relations=[], importance=0.7,
                    metadata={"source": "llm_compressor_deferred", "category": fact.get("category", "general"),
                              "context_date": it.get("date")})
        if facts and getattr(coord, "fact_store", None):
            for fact in facts:
                coord.fact_store.extract_and_accumulate(
                    fact["fact"], entities=[fact["entity"]] if fact.get("entity") else None)
    elif kind == "shaping":
        if getattr(coord, "adaptive_shaping", None):
            await coord.adaptive_shaping.on_new_memory_stored(it["memory_id"], it.get("memory_data", {}))
    else:
        raise ValueError(f"unknown deferred kind {kind!r}")
