"""Proposer channels over the key-value memory store. None of them calls an LLM.

* hippocampus - dense pattern completion: embed the query (local embedder,
  not an LLM) and score all memory vectors. The legacy distributed path never
  passed a query vector, so it silently fell back to whitespace keyword
  matching, which finds nothing for Chinese.
* lexical     - BM25 over the whole corpus; CJK is tokenised into character
  bigrams, Latin text into words.
* timeline    - resolve time words in the query to a range, then rank the
  memories inside it lexically.
* entity      - memories keyed by entities named in the query.
* working     - the caller's current-session items (prefrontal working memory).
"""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import numpy as np

from src.coordination.brain_loop.types import Proposal

Embed = Callable[[str], Awaitable[np.ndarray]]

_LATIN = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN = re.compile(r"[一-鿿]+")


# Function characters: frequent, carry little content; tokens made only of them are dropped.
_CJK_STOP = set("的了是我你他她它们吗呢吧啊呀么什这那个一在有和与就都也很还把被给对于说要会能想")


def tokenize(text: str) -> List[str]:
    """Latin words plus CJK content unigrams and bigrams (function-character-only tokens dropped)."""
    text = (text or "").lower()
    toks = _LATIN.findall(text)
    for run in _CJK_RUN.findall(text):
        toks.extend(ch for ch in run if ch not in _CJK_STOP)
        toks.extend(
            run[i:i + 2] for i in range(len(run) - 1)
            if not (run[i] in _CJK_STOP or run[i + 1] in _CJK_STOP)
        )
    return toks


def _proposal(row: Dict[str, Any], score: float) -> Proposal:
    details = row.get("details") or {}
    meta = dict(details) if isinstance(details, dict) else {}
    if "importance" in row:
        meta.setdefault("importance", row.get("importance"))
    ts = row.get("timestamp") or meta.get("timestamp")
    return Proposal(
        memory_id=str(row.get("memory_id") or row.get("id")),
        content=row.get("content", "") or "",
        score=float(score),
        timestamp=ts.isoformat() if isinstance(ts, datetime) else (str(ts) if ts else None),
        metadata=meta,
    )


class HippocampusChannel:
    name = "hippocampus"

    def __init__(self, store: Any, embed: Embed) -> None:
        self.store, self.embed = store, embed

    async def propose(self, query: str, k: int, context: Dict[str, Any]) -> List[Proposal]:
        image = (context or {}).get("query_image")
        vec = await (self.embed(query, image) if image else self.embed(query))
        rows = await asyncio.to_thread(
            self.store.retrieve, query_vector=np.asarray(vec, dtype=np.float32), top_k=k,
        )
        return [_proposal(r, r.get("score", 0.0)) for r in rows]


class _BM25:
    def __init__(self, docs: Dict[str, str], k1: float = 1.2, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.tf = {mid: Counter(tokenize(t)) for mid, t in docs.items()}
        self.len = {mid: sum(c.values()) for mid, c in self.tf.items()}
        self.avg = (sum(self.len.values()) / len(self.len)) if self.len else 1.0
        df: Counter = Counter()
        for c in self.tf.values():
            df.update(c.keys())
        n = max(len(self.tf), 1)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def score(self, query: str, ids: Optional[List[str]] = None) -> List[Tuple[str, float]]:
        q = set(tokenize(query))
        out = []
        for mid in (ids if ids is not None else self.tf):
            tf = self.tf.get(mid)
            if not tf:
                continue
            norm = self.k1 * (1 - self.b + self.b * self.len[mid] / self.avg)
            s = sum(self.idf.get(t, 0.0) * tf[t] * (self.k1 + 1) / (tf[t] + norm) for t in q if t in tf)
            if s > 0:
                out.append((mid, s))
        out.sort(key=lambda x: (-x[1], x[0]))
        return out


class LexicalChannel:
    """BM25 over the corpus; the index is rebuilt when the memory count changes."""

    name = "lexical"

    def __init__(self, store: Any) -> None:
        self.store = store
        self._index: Optional[_BM25] = None
        self._rows: Dict[str, Dict[str, Any]] = {}
        self._size = -1

    def _refresh(self) -> None:
        if hasattr(self.store, "ensure_keys_loaded"):
            self.store.ensure_keys_loaded()
        ids = list(self.store.key_store.keys.keys())
        if len(ids) == self._size and self._index is not None:
            return
        rows = self.store.value_store.batch_retrieve(ids) if ids else {}
        self._rows = {mid: {**row, "memory_id": mid} for mid, row in rows.items()}
        self._index = _BM25({mid: row.get("content", "") for mid, row in self._rows.items()})
        self._size = len(ids)

    def rank(self, query: str, ids: Optional[List[str]] = None) -> List[Tuple[str, float]]:
        self._refresh()
        return self._index.score(query, ids) if self._index else []

    async def propose(self, query: str, k: int, context: Dict[str, Any]) -> List[Proposal]:
        ranked = await asyncio.to_thread(self.rank, query)
        return [_proposal(self._rows[mid], s) for mid, s in ranked[:k]]


# ---------------------------------------------------------------- timeline ---

def resolve_time_range(query: str, now: datetime) -> Optional[Tuple[datetime, datetime]]:
    """Map common zh/en time words to a [start, end) range. None if no cue."""
    q = query.lower()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rel = [
        (("大后天",), 3, 4),
        (("后天",), 2, 3),
        (("明天", "明早", "明晚", "tomorrow"), 1, 2),
        (("下下周",), -day.weekday() + 14, -day.weekday() + 21),
        (("下周", "下星期", "next week"), -day.weekday() + 7, -day.weekday() + 14),
        (("接下来", "之后几天", "这几天", "upcoming"), 0, 8),
        (("今天", "今晚", "today", "tonight"), 0, 1),
        (("昨天", "yesterday"), -1, 0),
        (("前天",), -2, -1),
        (("这周", "本周", "this week"), -day.weekday(), 1),
        (("上周", "last week"), -day.weekday() - 7, -day.weekday()),
        (("最近", "recently", "these days"), -14, 1),
    ]
    for words, a, b in rel:
        if any(w in q for w in words):
            return day + timedelta(days=a), day + timedelta(days=b)
    first = day.replace(day=1)
    if any(w in q for w in ("下个月", "下月", "next month")):
        nxt = (first + timedelta(days=32)).replace(day=1)
        return nxt, (nxt + timedelta(days=32)).replace(day=1)
    if any(w in q for w in ("明年", "next year")):
        return datetime(now.year + 1, 1, 1), datetime(now.year + 2, 1, 1)
    if any(w in q for w in ("上个月", "上月", "last month")):
        prev = (first - timedelta(days=1)).replace(day=1)
        return prev, first
    if any(w in q for w in ("这个月", "本月", "this month")):
        return first, day + timedelta(days=1)
    if any(w in q for w in ("去年", "last year")):
        return datetime(now.year - 1, 1, 1), datetime(now.year, 1, 1)
    if any(w in q for w in ("今年", "this year")):
        return datetime(now.year, 1, 1), day + timedelta(days=1)
    m = re.search(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月", query)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        start = datetime(y, mo, 1)
        return start, datetime(y + (mo == 12), mo % 12 + 1, 1)
    m = re.search(r"\b((?:19|20)\d{2})\b|((?:19|20)\d{2})\s*年", query)
    if m:
        y = int(m.group(1) or m.group(2))
        return datetime(y, 1, 1), datetime(y + 1, 1, 1)
    if any(w in q for w in ("安排", "日程", "行程", "待办", "schedule", "agenda")):
        return day, day + timedelta(days=8)          # "有什么安排" with no time word: the coming week
    return None


class TimelineChannel:
    name = "timeline"

    def __init__(self, store: Any, lexical: LexicalChannel) -> None:
        self.store, self.lexical = store, lexical

    async def propose(self, query: str, k: int, context: Dict[str, Any]) -> List[Proposal]:
        now = context.get("now") or datetime.now()
        rng = self._precise_range(query, now) or resolve_time_range(query, now)
        if rng is None:
            return []
        rows = await asyncio.to_thread(self.store.retrieve, time_range=rng, top_k=500)
        story = self._story_events(rng)
        if not rows and not story:
            return []
        by_id = {str(r.get("memory_id")): r for r in rows}
        ranked = await asyncio.to_thread(self.lexical.rank, query, list(by_id)) if by_id else []
        scored = {mid: s for mid, s in ranked}
        # Inside the range, lexical match first; unmatched memories keep a small floor score.
        order = sorted(by_id, key=lambda mid: (-scored.get(mid, 0.0), mid))
        out = [_proposal(by_id[mid], scored.get(mid, 0.01)) for mid in order[:k]]
        # StoryArc v2: things that HAPPEN in the range, whenever they were said ("明天有什么安排" finds the
        # plan made last week). They lead the channel: the question was about that time.
        return (story + out)[:k]

    @staticmethod
    def _precise_range(query: str, now: datetime) -> Optional[Tuple[datetime, datetime]]:
        """With StoryArc v2 the query's time words are resolved by the same parser the write path uses
        ("这周五", "后天下午", "10月9日"), so a question about a day finds what happens on that day."""
        from src import story
        from src.coordination import deferred_write
        try:
            if not story.enabled(deferred_write._scope()):
                return None
            from src.story import timex
            refs = [r for r in timex.find(query, now.replace(tzinfo=None)) if r.granularity != "year"]
        except Exception:
            return None
        if not refs:
            return None
        r = refs[0]
        day = r.start.replace(hour=0, minute=0, second=0, microsecond=0)
        return (day, day + timedelta(days=1)) if r.is_point or r.end is None else (r.start, r.end)

    @staticmethod
    def _story_events(rng: Tuple[datetime, datetime]) -> List[Proposal]:
        from src import story
        from src.coordination import deferred_write
        try:
            scope = deferred_write._scope()
            if not story.enabled(scope):
                return []
            events = story.StoryStore(scope).in_range(*rng)
        except Exception:
            return []
        label = {"planned": "计划", "happened": "已发生", "unknown": "", "cancelled": "已取消"}
        return [Proposal(f"story:{e.id}", f"[{e.start.replace('T', ' ')} {label.get(e.status, '')}] {e.what}".replace(" ]", "]"),
                         1.0 - 0.01 * i, e.start) for i, e in enumerate(events[:20])]


class EntityChannel:
    name = "entity"

    def __init__(self, store: Any, extract: Callable[[str], List[str]]) -> None:
        self.store, self.extract = store, extract

    async def propose(self, query: str, k: int, context: Dict[str, Any]) -> List[Proposal]:
        ents = self.extract(query) or []
        if not ents:
            return []
        rows = await asyncio.to_thread(self.store.retrieve, query_entities=ents, top_k=k)
        return [_proposal(r, r.get("score", 0.0)) for r in rows]


class WorkingChannel:
    """Current-session items passed by the caller in ``context['working_memory']``,
    newest first, as dicts with ``id``/``content`` (and optional ``timestamp``)."""

    name = "working"

    async def propose(self, query: str, k: int, context: Dict[str, Any]) -> List[Proposal]:
        items = context.get("working_memory") or []
        q = set(tokenize(query))
        out = []
        for i, it in enumerate(items[: 4 * k]):
            overlap = len(q & set(tokenize(it.get("content", "")))) / (len(q) or 1)
            recency = 1.0 / (1 + i)
            out.append(Proposal(str(it.get("id", f"wm{i}")), it.get("content", ""),
                                0.5 * recency + 0.5 * overlap, it.get("timestamp")))
        out.sort(key=lambda p: (-p.score, p.memory_id))
        return out[:k]
