"""Interaction-recall fast-path — pure module.

Implements the contract from
``docs/bmam-2/interaction-recall-design.md``:

  - ``is_recall_intent(user_input)``        — keyword classifier
  - ``query_event_log(events_root, ...)``   — pure-function reader
                                              over ``events.jsonl``
  - ``format_recall_response(query, hits)`` — deterministic templates
  - ``build_recall_result(...)``            — caller passes
                                              ``ProcessingResult``
                                              class (avoids circular
                                              import with the
                                              coordinator)
  - ``QueryHit``                            — frozen dataclass

The recall path **deliberately does NOT** read from
``hippocampus_state.json``, ``brain_memory.db`` or FAISS. The
``events.jsonl`` audit log is the only source of truth — drill #1
proved it round-trips byte-identical through backup/restore, while
the other stores have orthogonal recovery bugs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


# --------------------------------------------------------------------- #
# Locked constants                                                      #
# --------------------------------------------------------------------- #

INTERACTION_RECALL_TAG: str = 'interaction_recall'
INTERACTION_RECALL_REASON: str = 'interaction_recall_fast_path'

DEFAULT_MAX_RESULTS: int = 50

# Conservative max input length the classifier will consider.
# Anything longer is treated as compound prose and falls through.
_MAX_INPUT_LEN: int = 200


# --------------------------------------------------------------------- #
# Classifier vocabulary                                                 #
# --------------------------------------------------------------------- #

# Order matters for none of these; we substring-match. The set is
# small enough on purpose — v1 trades coverage for predictability.
_RECALL_POSITIVE_KEYWORDS = (
    # English
    'did i', 'did we', 'have i ever', 'have i', 'was i',
    'remember when', 'do you remember', 'still remember',
    'earlier today', 'this morning', 'yesterday', 'last week',
    # Chinese
    '我有没有', '我是不是', '我们之前', '你还记得', '还记得吗',
    '还记得', '那天', '昨天', '上次', '今天早上', '这周早上',
    '这周', '我跟你打过招呼', '我打过招呼',
)

# Negative override list. Any of these substrings in the input
# blocks the match — they signal the user is asking for a fact /
# count / explanation, not a recall yes/no.
_RECALL_NEGATIVE_OVERRIDE = (
    'what is', "what's", 'what are', 'tell me about',
    'summary', 'how many', 'how often', 'why ', 'why,',
    '为什么', '因为', '是什么', '是谁',
)

# Content-leading words. If the first token is one of these the
# user is asking for CONTENT, not a yes/no or count recall —
# falls through to the brain retrieval pipeline. The trigger is
# stronger than substring negative-override because a content
# question like "What do you remember about me?" otherwise gets
# misrouted by the keyword `do you remember` even though `what`
# clearly signals intent. Locked first-token check instead of
# substring so `did i tell you what i had?` (a real recall
# question) doesn't get blocked by the inner `what`.
_CONTENT_LEAD_WORDS_EN = frozenset({
    'what', 'who', 'where', 'when',
    'tell', 'show', 'list', 'give', 'explain', 'describe',
    'summarise', 'summarize',
})

# Chinese content-leading prefixes — checked via startswith
# because Chinese isn't whitespace-tokenised.
_CONTENT_LEAD_PREFIXES_ZH = (
    '什么', '哪', '谁', '告诉', '列', '说说', '说一下',
    '描述', '总结', '解释',
)


# --------------------------------------------------------------------- #
# is_recall_intent                                                      #
# --------------------------------------------------------------------- #

def is_recall_intent(user_input: Any) -> bool:
    """v1 classifier — keyword + structural, deterministic.

    Recall fast-path answers yes/no + count-of-occurrences
    questions about prior interactions. Content lookups
    ("what do you remember about X", "tell me about Y",
    "who did I meet yesterday") must fall through to the
    brain retrieval pipeline.

    Three filters, fail-closed (default False):

      1. **Content-leading word.** First token in EN (or
         first character group in ZH) is one of
         what/who/where/when/tell/show/list/给/告诉/...
         → CONTENT request, return False. Locked at the
         *first* token so "did i tell you what i had?"
         (a real yes/no recall) isn't blocked by an
         interior `what`.
      2. **Negative-override substring.** Phrases like
         "what is", "how many", "why" signal fact /
         count / explanation — return False.
      3. **Positive recall substring.** Phrases like
         "did i", "do you remember", "我有没有",
         "你还记得" → return True.

    Conservative on positive: false negative = normal
    pipeline runs (cheap); false positive = canned recall
    reply for a real fact-QA request (expensive). When in
    doubt, return False.
    """
    if not isinstance(user_input, str):
        return False
    text = user_input.strip().lower()
    if not text or len(text) > _MAX_INPUT_LEN:
        return False

    # 1. Content-leading word check (English first token).
    first_token = text.split(maxsplit=1)[0] if text.split() else ""
    if first_token in _CONTENT_LEAD_WORDS_EN:
        return False
    # 1b. Chinese content-prefix check.
    for prefix in _CONTENT_LEAD_PREFIXES_ZH:
        if text.startswith(prefix):
            return False

    # 2. Existing negative-override substring scan.
    for kw in _RECALL_NEGATIVE_OVERRIDE:
        if kw in text:
            return False

    # 3. Positive recall keyword scan.
    for kw in _RECALL_POSITIVE_KEYWORDS:
        if kw in text:
            return True
    return False


# --------------------------------------------------------------------- #
# QueryHit                                                              #
# --------------------------------------------------------------------- #

@dataclass(frozen=True)
class QueryHit:
    event_id:    str
    emitted_at:  datetime
    scope:       str
    type:        str
    metadata:    Dict[str, Any]
    text_excerpt: str


# --------------------------------------------------------------------- #
# query_event_log                                                       #
# --------------------------------------------------------------------- #

def _parse_ts(raw: Any) -> Optional[datetime]:
    """The MemoryEvent on-disk schema stores ``ts`` as epoch float
    (see ``memory_events.MemoryEvent.ts``). Older / hand-written
    fixtures may carry an ISO string — accept both.
    """
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OSError, ValueError):
            return None
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def query_event_log(
    events_root: Path,
    *,
    metadata_type: Optional[str] = 'interaction',
    interaction_type: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    text_substring: Optional[str] = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    include_deleted: bool = False,
) -> List[QueryHit]:
    """Pure-function reader over
    ``data/<scope>/events/events.jsonl``. Streams the file once,
    applies filters, returns hits **most-recent first** capped at
    ``max_results``.

    By default, events whose target id has been tombstoned (via a
    later ``DELETE_TOMBSTONE`` event in the same log) are
    excluded — recall consumers honour deletes automatically.
    Operator / audit paths can opt out with ``include_deleted=True``
    to see the full pre-delete history.

    Defensive: missing scope dir / missing file / malformed lines
    are silently skipped (mirrors ``MemoryEventLog._read_one``).
    """
    from .event_tombstones import (
        is_event_tombstoned,
        read_tombstones_from_events,
    )
    events_root = Path(events_root)
    f = events_root / 'events.jsonl'
    if not f.is_file():
        return []
    # Pre-load tombstones (one extra pass over the same file).
    # When include_deleted=True, skip the load — the filter is a
    # no-op anyway.
    tombstoned = (
        read_tombstones_from_events(events_root)
        if not include_deleted
        else None
    )
    sub = (text_substring or '').lower()
    raw_hits: List[QueryHit] = []
    with f.open('r', encoding='utf-8') as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            # Tombstone filter — apply BEFORE the metadata filter
            # so a tombstoned event never even gets considered.
            # ``DELETE_TOMBSTONE`` events themselves are never
            # suppressed by this filter (see event_tombstones).
            if (tombstoned is not None
                    and is_event_tombstoned(e, tombstoned)):
                continue
            content = e.get('content') or {}
            if not isinstance(content, dict):
                continue
            md = content.get('metadata') or {}
            if not isinstance(md, dict):
                continue
            if metadata_type is not None \
                    and md.get('type') != metadata_type:
                continue
            if interaction_type is not None \
                    and md.get('interaction_type') != interaction_type:
                continue
            emitted = _parse_ts(e.get('ts'))
            if emitted is None:
                continue
            if since is not None and emitted < since:
                continue
            if until is not None and emitted > until:
                continue
            txt = str(content.get('text') or '')
            if sub and sub not in txt.lower():
                continue
            raw_hits.append(QueryHit(
                event_id=str(e.get('event_id') or ''),
                emitted_at=emitted,
                scope=str(e.get('scope') or ''),
                type=str(e.get('type') or ''),
                metadata=dict(md),
                text_excerpt=txt[:120],
            ))
    raw_hits.sort(key=lambda h: h.emitted_at, reverse=True)
    return raw_hits[:max_results]


# --------------------------------------------------------------------- #
# Templates                                                             #
# --------------------------------------------------------------------- #

_REPLY_NONE_EN = "I don't have a record of that."
_REPLY_NONE_ZH = "我没有这件事的记录。"
# v1 templates intentionally DO NOT embed the joined hit excerpt.
# Embedding it would put the user's prior-turn text into the
# response field, which then propagates into the
# ExecutionTrace's final_answer — double-storing user content
# in the audit-trace JSONL with weaker access controls than
# the events log itself. UI consumers that want to render the
# excerpt have the full QueryHit list on
# ProcessingResult.memories_retrieved.
_REPLY_ONE_EN = "Yes — on {date} at {time}."
_REPLY_ONE_ZH = "是的——{date} {time}。"
_REPLY_MANY_EN = "Yes — {n} times. Most recently {date} {time}."
_REPLY_MANY_ZH = "是的——{n} 次。最近一次：{date} {time}。"


def _has_cjk(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    for c in text:
        if '一' <= c <= '鿿' or '぀' <= c <= 'ヿ':
            return True
    return False


def format_recall_response(
    user_input: str, hits: List[QueryHit],
) -> str:
    """Deterministic per-language template. CJK input → CJK reply,
    else English. NO LLM call.
    """
    use_zh = _has_cjk(user_input)
    if not hits:
        return _REPLY_NONE_ZH if use_zh else _REPLY_NONE_EN
    # Don't assume caller pre-sorted; pick most recent ourselves so
    # the template stays correct regardless of upstream ordering.
    most_recent = max(hits, key=lambda h: h.emitted_at)
    d = most_recent.emitted_at.strftime('%Y-%m-%d')
    t = most_recent.emitted_at.strftime('%H:%M')
    if len(hits) == 1:
        tpl = _REPLY_ONE_ZH if use_zh else _REPLY_ONE_EN
        return tpl.format(date=d, time=t)
    tpl = _REPLY_MANY_ZH if use_zh else _REPLY_MANY_EN
    return tpl.format(n=len(hits), date=d, time=t)


# --------------------------------------------------------------------- #
# build_recall_result                                                   #
# --------------------------------------------------------------------- #

def build_recall_result(
    *,
    ProcessingResult: type,
    user_input: str,
    hits: List[QueryHit],
    started_at: float,
    ended_at: float,
) -> Any:
    """Build the locked ``ProcessingResult`` for a recall fast-path
    response. ``ProcessingResult`` is passed in by the caller to
    keep this module circular-import-free.
    """
    response = format_recall_response(user_input, hits)
    route_decision = {
        'recommended_strategy': 'recall',
        'confidence': 1.0,
        'reasoning': INTERACTION_RECALL_REASON,
        'scores': {},
    }
    capability_decision = {
        'available': True,
        'path': 'recall',
        'source': INTERACTION_RECALL_REASON,
        'capabilities': [],
        'confidence': 1.0,
        'fallback_used': False,
        'hit_count': len(hits),
    }
    # memories_retrieved — for the UI / response consumer. Per the
    # design's wiring contract, this carries metadata + ids only;
    # the ExecutionTrace schema does not serialise this field, so
    # the trace stays free of joined hit text.
    memories_retrieved = [
        {
            'id': h.event_id,
            'emitted_at': h.emitted_at.isoformat(),
            'scope': h.scope,
            'type': h.type,
            'metadata': dict(h.metadata),
            'text_excerpt': h.text_excerpt,
        }
        for h in hits
    ]
    return ProcessingResult(
        response=response,
        routing_decision=route_decision,
        agents_involved=['recall'],
        memories_retrieved=memories_retrieved,
        memory_stored=False,
        processing_time=max(0.0, ended_at - started_at),
        agent_logs={},
        insights={
            'fast_path': INTERACTION_RECALL_TAG,
            'route_decision': route_decision,
            'capability_decision': capability_decision,
            'agent_dispatch': ['recall'],
        },
        success=True,
        error=None,
    )
