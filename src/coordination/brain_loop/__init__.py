"""Brain-loop v3: retrieval as a circuit, not a chain of LLM calls.

One query is one cognitive cycle:

  thalamic gate -> parallel proposers -> basal-ganglia evidence race
  (deadline urgency) -> ACC conflict check -> at most one PFC escalation
  -> broadcast (memories + evidence trace).

Retrieval itself makes no LLM call. The only LLM call is the optional,
bounded escalation when proposals conflict and time allows.
"""

from src.coordination.brain_loop.types import (
    Candidate,
    LoopConfig,
    LoopResult,
    Proposal,
    Proposer,
)
from src.coordination.brain_loop.loop import BrainLoop

__all__ = ["BrainLoop", "Candidate", "LoopConfig", "LoopResult", "Proposal", "Proposer"]
