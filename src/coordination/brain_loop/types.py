"""Data types shared by the brain-loop components."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol


@dataclass(frozen=True)
class Proposal:
    """One memory put forward by one channel (a cortical/subcortical proposer)."""

    memory_id: str
    content: str
    score: float  # channel-native score; only rank and score relative to the channel's best are used
    timestamp: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class Proposer(Protocol):
    """A retrieval channel. Must be cheap: no LLM calls."""

    name: str

    async def propose(self, query: str, k: int, context: Dict[str, Any]) -> List[Proposal]:
        """Return up to ``k`` proposals, best first."""
        ...


@dataclass
class Candidate:
    """A memory competing in the basal-ganglia race."""

    memory_id: str
    content: str
    timestamp: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    evidence: float = 0.0
    support: Dict[str, int] = field(default_factory=dict)  # channel -> rank (0-based)
    strength: Dict[str, float] = field(default_factory=dict)  # channel -> score / channel's top score

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.memory_id,
            "content": self.content,
            "timestamp": self.timestamp,
            "metadata": self.metadata,
            "evidence": round(self.evidence, 6),
            "support": dict(self.support),
            "strength": {k: round(v, 4) for k, v in self.strength.items()},
        }


@dataclass
class LoopConfig:
    """Tunable constants and lesion switches.

    Lesions (``lesion_*``) switch a structure off so its contribution can be
    measured by a dissociation experiment; with every lesion on, the loop
    degrades to plain reciprocal-rank fusion of the proposers.
    """

    rank_kappa: float = 3.0            # evidence of rank r is 1 / (r + kappa)
    convergence_bonus: float = 0.25    # extra evidence per additional agreeing channel
    convergence_min_strength: float = 0.6  # only channels this confident count as agreeing
    commit_margin: float = 0.35        # relative top1-over-top2 margin needed to commit early
    min_channels_for_early_commit: int = 1
    conflict_threshold: float = 0.5    # ACC: escalate at or above this
    escalation_top_n: int = 6
    escalation_timeout_ms: int = 2500
    salience_gain: float = 0.15        # amygdala: max relative boost from stored importance
    lesion_thalamus: bool = False
    lesion_basal_ganglia_urgency: bool = False
    lesion_acc: bool = False
    lesion_pfc: bool = False
    lesion_amygdala: bool = False


# Escalation hook: (query, candidates) -> ordered memory ids. One LLM call.
Adjudicator = Callable[[str, List[Candidate]], Awaitable[List[str]]]


@dataclass
class LoopResult:
    """What the loop broadcasts: the chosen memories plus why."""

    memories: List[Candidate]
    path: str                      # "fast" (no LLM) or "slow" (escalated once)
    conflict: float
    conflict_reasons: List[str]
    gains: Dict[str, float]
    channels_used: List[str]
    channels_cut: List[str]        # opened but not waited for (early commit)
    timings_ms: Dict[str, float]
    llm_calls: int

    def trace(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "conflict": round(self.conflict, 4),
            "conflict_reasons": self.conflict_reasons,
            "gains": self.gains,
            "channels_used": self.channels_used,
            "channels_cut": self.channels_cut,
            "timings_ms": {k: round(v, 1) for k, v in self.timings_ms.items()},
            "llm_calls": self.llm_calls,
        }
