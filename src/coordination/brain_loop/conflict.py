"""ACC conflict monitor: do the leading candidates disagree?

Anterior cingulate cortex signals conflict between competing responses and
recruits more control when it is high. Here conflict is measured among the
strongest candidates, cheaply (no LLM):

  * near-tie: the runner-up's evidence is close to the leader's;
  * incompatibility: two strong candidates carry different values for the
    same slot (different dates / numbers) while sharing the topic;
  * split support: the leaders are each backed by different channels.

The 27/50 BMAM failures that naive RAG answers were selection errors between
such candidates, which is exactly what this signal is meant to catch.
"""

from __future__ import annotations

import re
from typing import List, Tuple

from src.coordination.brain_loop.types import Candidate

_NUM = re.compile(r"\b\d{1,4}(?:[./:-]\d{1,4})*\b|\d+(?=[年月日号])")
_WORD = re.compile(r"[a-z]{3,}|[一-鿿]")


def _values(text: str) -> set:
    return set(_NUM.findall(text))


def _topic(text: str) -> set:
    return set(_WORD.findall(text.lower()))


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def measure(candidates: List[Candidate], top_n: int = 4) -> Tuple[float, List[str]]:
    """Return (conflict in [0, 1], reasons). Candidates must be sorted best first."""
    lead = candidates[:top_n]
    if len(lead) < 2 or lead[0].evidence <= 0:
        return 0.0, []

    reasons: List[str] = []
    top = lead[0].evidence
    runner = lead[1].evidence
    near_tie = runner / top  # 1.0 = dead heat
    score = max(0.0, (near_tie - 0.6) / 0.4)  # 0 below 60%, 1 at a tie
    if near_tie >= 0.8:
        reasons.append(f"near_tie={near_tie:.2f}")

    for other in lead[1:]:
        if other.evidence < 0.6 * top:
            continue
        va, vb = _values(lead[0].content), _values(other.content)
        same_topic = _jaccard(_topic(lead[0].content), _topic(other.content)) >= 0.25
        if va and vb and va != vb and same_topic:
            score = max(score, 0.8)
            reasons.append(f"incompatible_values:{lead[0].memory_id}~{other.memory_id}")
            break

    ch_a, ch_b = set(lead[0].support), set(lead[1].support)
    if ch_a and ch_b and not (ch_a & ch_b) and near_tie >= 0.7:
        score = max(score, 0.6)
        reasons.append("split_support")

    return min(score, 1.0), reasons
