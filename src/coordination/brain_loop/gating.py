"""Thalamic gate: which channels open for this query, and with what gain.

Thalamic relay nuclei, under prefrontal control via the reticular nucleus,
select which inputs reach cortex. Here the gate reads cheap query features
(no LLM) and sets a gain per channel. A gain of 0 closes the channel, so it
is never queried.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable

# Time expressions (zh + en). Deliberately broad: a false positive only
# opens the timeline channel, it never removes evidence.
_TIME = re.compile(
    r"(\d{4}\s*年|\d{1,2}\s*月|\d{1,2}\s*[日号]|昨天|前天|今天|今晚|明天|后天|上周|下周|上个?月|下个?月|去年|今年|明年|"
    r"什么时候|几点|哪天|哪年|多久|之前|之后|最近|接下来|安排|日程|行程|待办|"
    r"\bwhen\b|\byesterday\b|\btoday\b|\btomorrow\b|\btonight\b|\b(last|next) (week|month|year)\b|\bupcoming\b|"
    r"\bschedule\b|\bagenda\b|\bago\b|\bbefore\b|\bafter\b|"
    r"\b(19|20)\d{2}\b|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b)",
    re.IGNORECASE,
)
# Named things: capitalised words not at sentence start, quoted spans, CJK names in 《》.
_ENTITY = re.compile(r"(?<![.!?]\s)(?<!^)\b[A-Z][a-z]+\b|\"[^\"]+\"|“[^”]+”|《[^》]+》")
_RECENT = re.compile(r"(刚才|刚刚|上一句|你刚|我刚|just now|earlier today|you just|i just)", re.IGNORECASE)

BASE_GAINS: Dict[str, float] = {
    "hippocampus": 1.0,   # dense pattern completion: always open
    "lexical": 0.8,       # exact-word evidence
    "timeline": 0.0,      # opened by time cues
    "entity": 0.0,        # opened by named things
    "working": 0.3,       # prefrontal working memory: current session
}


def gate(query: str, available: Iterable[str]) -> Dict[str, float]:
    """Return channel -> gain for the channels that exist. Deterministic."""
    gains = dict(BASE_GAINS)
    if _TIME.search(query):
        gains["timeline"] = 1.0
        gains["lexical"] = max(gains["lexical"], 0.9)
    if _ENTITY.search(query):
        gains["entity"] = 0.9
        gains["lexical"] = max(gains["lexical"], 1.0)
    if _RECENT.search(query):
        gains["working"] = 1.2
    avail = set(available)
    return {name: gains.get(name, 0.5) for name in sorted(avail) if gains.get(name, 0.5) > 0}


def open_all(available: Iterable[str]) -> Dict[str, float]:
    """Lesioned thalamus: every channel open at unit gain."""
    return {name: 1.0 for name in sorted(set(available))}
