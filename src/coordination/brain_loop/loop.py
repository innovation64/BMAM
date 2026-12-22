"""The cognitive cycle: gate -> propose -> race -> conflict -> (escalate) -> broadcast.

Basal-ganglia selection is modelled as evidence accumulation to a bound
(Gold & Shadlen 2007): channels report asynchronously and each report adds
evidence to the candidates it supports: gain x (score / channel best) /
(rank + kappa), so a channel's own confidence counts without assuming that
channels share a score scale. Candidates backed by
several channels get a convergence bonus (coincidence of independent
evidence). An urgency signal lowers the commit bound as the deadline
approaches (Cisek et al. 2009; Thura & Cisek 2014), so the loop can commit
before slow channels answer. When the ACC reports high conflict, the
subthalamic "hold" blocks early commit (Frank 2006) and, if allowed, one
prefrontal adjudication call reorders the leaders. Retrieval never calls an
LLM; the adjudication is the only, bounded, exception.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Dict, List, Optional, Tuple

from src.coordination.brain_loop import conflict as acc
from src.coordination.brain_loop import gating
from src.coordination.brain_loop.types import (
    Adjudicator,
    Candidate,
    LoopConfig,
    LoopResult,
    Proposal,
    Proposer,
)

logger = logging.getLogger(__name__)


class BrainLoop:
    """One instance per memory scope; stateless across queries."""

    def __init__(
        self,
        proposers: List[Proposer],
        config: Optional[LoopConfig] = None,
        adjudicator: Optional[Adjudicator] = None,
    ) -> None:
        self.proposers: Dict[str, Proposer] = {p.name: p for p in proposers}
        self.config = config or LoopConfig()
        self.adjudicator = adjudicator

    # ------------------------------------------------------------ evidence --

    def _score(self, cand: Candidate, gains: Dict[str, float]) -> float:
        cfg = self.config
        base = sum(
            gains.get(ch, 0.0) * cand.strength.get(ch, 1.0) / (rank + cfg.rank_kappa)
            for ch, rank in cand.support.items()
        )
        # Coincidence detection needs strong inputs: weak agreement (e.g. a shared
        # function word) must not outvote one confident channel.
        n = sum(1 for ch in cand.support if cand.strength.get(ch, 1.0) >= cfg.convergence_min_strength)
        base *= 1.0 + cfg.convergence_bonus * max(0, n - 1)
        if not cfg.lesion_amygdala:
            importance = cand.metadata.get("importance")
            if isinstance(importance, (int, float)):
                base *= 1.0 + cfg.salience_gain * max(0.0, min(1.0, float(importance)))
        return base

    def _rank(self, pool: Dict[str, Candidate], gains: Dict[str, float]) -> List[Candidate]:
        for cand in pool.values():
            cand.evidence = self._score(cand, gains)
        return sorted(pool.values(), key=lambda c: (-c.evidence, c.memory_id))

    @staticmethod
    def _absorb(pool: Dict[str, Candidate], channel: str, proposals: List[Proposal]) -> None:
        seen = set()
        # Within-channel confidence: a score is only compared with the same
        # channel's best score, so channels need not share a scale.
        top_score = max((p.score for p in proposals if p.score > 0), default=0.0)
        for rank, p in enumerate(proposals):
            if not p.memory_id or p.memory_id in seen:
                continue
            seen.add(p.memory_id)
            cand = pool.get(p.memory_id)
            if cand is None:
                cand = pool[p.memory_id] = Candidate(
                    memory_id=p.memory_id, content=p.content,
                    timestamp=p.timestamp, metadata=dict(p.metadata),
                )
            cand.support[channel] = min(rank, cand.support.get(channel, rank))
            rel = p.score / top_score if top_score > 0 and p.score > 0 else 1.0
            cand.strength[channel] = max(rel, cand.strength.get(channel, 0.0))

    # ---------------------------------------------------------------- cycle --

    async def run(
        self,
        query: str,
        k: int = 10,
        deadline_ms: float = 400.0,
        allow_escalation: bool = True,
        context: Optional[Dict] = None,
    ) -> LoopResult:
        cfg = self.config
        ctx = dict(context or {})
        t0 = time.perf_counter()
        timings: Dict[str, float] = {}

        gains = (gating.open_all(self.proposers) if cfg.lesion_thalamus
                 else gating.gate(query, self.proposers))
        per_channel_k = max(k, 8)

        async def call(name: str) -> Tuple[str, List[Proposal]]:
            ts = time.perf_counter()
            try:
                out = await self.proposers[name].propose(query, per_channel_k, ctx)
            finally:
                timings[f"ch:{name}"] = (time.perf_counter() - ts) * 1000
            return name, out

        tasks = {asyncio.ensure_future(call(n)): n for n in gains}
        pending = set(tasks)
        pool: Dict[str, Candidate] = {}
        done_channels: List[str] = []
        deadline_s = deadline_ms / 1000.0

        while pending:
            remaining = deadline_s - (time.perf_counter() - t0)
            if remaining <= 0:
                break
            finished, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
            )
            for fut in finished:
                name = tasks[fut]
                try:
                    _, proposals = fut.result()
                except Exception as exc:  # a failing channel just contributes nothing
                    logger.warning("brain_loop channel %s failed: %s", name, exc)
                    continue
                self._absorb(pool, name, proposals)
                done_channels.append(name)

            if not pending or cfg.lesion_basal_ganglia_urgency:
                continue
            if len(done_channels) < cfg.min_channels_for_early_commit:
                continue
            if "hippocampus" in gains and "hippocampus" not in done_channels:
                continue  # never commit without the pattern-completion channel
            ranked = self._rank(pool, gains)
            if len(ranked) < 2:
                continue
            hold, _ = (0.0, []) if cfg.lesion_acc else acc.measure(ranked)
            if hold >= cfg.conflict_threshold:
                continue  # STN hold: conflict blocks early commit
            urgency = min(1.0, (time.perf_counter() - t0) / deadline_s)
            bound = cfg.commit_margin * (1.0 - urgency)
            margin = (ranked[0].evidence - ranked[1].evidence) / max(ranked[0].evidence, 1e-9)
            if margin >= bound:
                break  # committed before the slower channels answered

        cut = sorted(tasks[f] for f in pending)
        for fut in pending:
            fut.cancel()
        timings["race"] = (time.perf_counter() - t0) * 1000

        ranked = self._rank(pool, gains)
        level, reasons = (0.0, []) if cfg.lesion_acc else acc.measure(ranked)
        path, llm_calls = "fast", 0

        if (level >= cfg.conflict_threshold and allow_escalation and not cfg.lesion_pfc
                and self.adjudicator is not None and len(ranked) > 1):
            top = ranked[: cfg.escalation_top_n]
            ts = time.perf_counter()
            llm_calls = 1
            try:
                order = await asyncio.wait_for(
                    self.adjudicator(query, top), timeout=cfg.escalation_timeout_ms / 1000,
                )
                ranked = _apply_order(top, order) + ranked[len(top):]
                path = "slow"
            except Exception as exc:  # timeout or bad output: keep the race's order
                logger.info("brain_loop escalation skipped: %s", exc)
                reasons = reasons + ["escalation_failed"]
            timings["escalation"] = (time.perf_counter() - ts) * 1000

        timings["total"] = (time.perf_counter() - t0) * 1000
        return LoopResult(
            memories=ranked[:k], path=path, conflict=level, conflict_reasons=reasons,
            gains=gains, channels_used=sorted(done_channels), channels_cut=cut,
            timings_ms=timings, llm_calls=llm_calls,
        )


def _apply_order(top: List[Candidate], order: List[str]) -> List[Candidate]:
    """Reorder ``top`` by the adjudicator's ids; unknown ids ignored, missing keep race order."""
    by_id = {c.memory_id: c for c in top}
    picked = [by_id[i] for i in order if i in by_id]
    seen = {c.memory_id for c in picked}
    return picked + [c for c in top if c.memory_id not in seen]
