"""Phase 4.2-c-3 — capability_decision composite capture into SchedulerPlan.

Per ``docs/bmam-2/04-replay-gate-first-run.md``, the first
real replay-gate run showed 30% drift on agent_dispatch /
agents_involved. That drift lives downstream of the routing
decision (which is 0% deterministic) — most likely in the
CapabilityOrchestrator answer-path. Without per-call capture
of which path actually ran and which capabilities were
selected, that 30% has no diagnosis path.

This phase surfaces a small composite dict onto
``result.insights['capability_decision']`` so the existing
``_emit_route_plan`` reader lands it on the SchedulerPlan
record. Per Phase 4.2 design refresh §5, the
CapabilityOrchestrator is treated as a single composite call
in 4.x — per-step instrumentation is bigger than 4.2-c.

Locked composite shape:

    {
        'available':      bool,         # orchestrator + analyzer present
        'path':           str,          # 'temporal' | 'reasoning_chain' |
                                        # 'orchestrator' | 'conversation'
        'source':         str,          # which branch actually ran:
                                        # 'temporal' | 'reasoning_chain'
                                        # | 'capability_orchestrator'
                                        # | 'conversation'
        'capabilities':   list[str],    # capability names from analyzer,
                                        # [] when no analysis ran
        'confidence':     float | None, # branch-local confidence
        'fallback_used':  bool,         # reasoning_chain → orchestrator
                                        # fallback or orchestrator-failed
                                        # → conversation fallback
    }

Pinned invariants:

  - ``capability_decision`` defaults ``{}`` (Phase 4.1 contract).
  - When the dispatch tree runs, the plan records a non-empty
    composite with at least ``path`` and ``source``.
  - JSONL round-trip preserves every key.
  - Explicit ``insights['capability_decision']`` override wins —
    same contract as the other 4.2-c surfaces.
"""

from __future__ import annotations

import json
import pytest


pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

async def _new_coord():
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )
    coord = BrainInspiredCoordinator()
    await coord.initialize()
    return coord


_LOCKED_KEYS = {
    'available', 'path', 'source', 'capabilities',
    'confidence', 'fallback_used',
}
_VALID_SOURCES = {
    'temporal', 'reasoning_chain',
    'capability_orchestrator', 'conversation',
    'greeting_fast_path',  # a bare greeting is answered without retrieval
}
_VALID_PATHS = {
    'temporal', 'reasoning_chain',
    'orchestrator', 'conversation',
}


# --------------------------------------------------------------------- #
# 1. Population                                                         #
# --------------------------------------------------------------------- #

class TestCapabilityDecisionPopulated:

    async def test_capability_decision_non_empty_after_normal_request(self):
        coord = await _new_coord()
        try:
            await coord.process_user_input('what color is the sky?')
            plan = coord.route_plan_log.read_all()[-1]
            assert isinstance(plan.capability_decision, dict)
            assert plan.capability_decision, (
                f'expected capability_decision to be non-empty after '
                f'a normal request, got {plan.capability_decision!r}'
            )
        finally:
            await coord.stop()

    async def test_capability_decision_contains_locked_keys(self):
        coord = await _new_coord()
        try:
            await coord.process_user_input('hello there')
            plan = coord.route_plan_log.read_all()[-1]
            cd = plan.capability_decision
            missing = _LOCKED_KEYS - set(cd.keys())
            assert not missing, (
                f'capability_decision missing locked keys '
                f'{missing!r} from {cd!r}'
            )
            assert isinstance(cd['available'], bool)
            assert cd['path'] in _VALID_PATHS, (
                f'path {cd["path"]!r} not in {_VALID_PATHS}'
            )
            assert cd['source'] in _VALID_SOURCES, (
                f'source {cd["source"]!r} not in {_VALID_SOURCES}'
            )
            assert isinstance(cd['capabilities'], list)
            assert cd['confidence'] is None or isinstance(
                cd['confidence'], (int, float)
            )
            assert isinstance(cd['fallback_used'], bool)
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 2. Explicit override wins                                             #
# --------------------------------------------------------------------- #

class TestExplicitOverride:

    async def test_explicit_insights_capability_decision_wins(self):
        """If a future in-process A/B harness sets
        insights['capability_decision'] explicitly, the plan
        preserves it verbatim — same contract as 4.2-c-1
        (agent_dispatch) and 4.2-c-2 (route_decision)."""
        coord = await _new_coord()
        try:
            from src.coordination.brain_coordinator_refactored import (
                ProcessingResult,
            )
            override = {
                'available': True,
                'path': 'orchestrator',
                'source': 'capability_orchestrator',
                'capabilities': ['fact_recall', 'temporal_reasoning'],
                'confidence': 0.88,
                'fallback_used': False,
            }
            result = ProcessingResult(
                response='',
                routing_decision={},
                agents_involved=[],
                memories_retrieved=[],
                memory_stored=False,
                processing_time=0.0,
                agent_logs={},
                insights={'capability_decision': override},
                success=True,
            )
            before = len(coord.route_plan_log.read_all())
            coord._emit_route_plan(
                request_id='synthetic_cap_override_001',
                started_at=0.0,
                result=result,
            )
            after = coord.route_plan_log.read_all()
            assert len(after) == before + 1
            plan = after[-1]
            assert plan.capability_decision == override, (
                f'explicit insights[capability_decision] must win, '
                f'got {plan.capability_decision!r}'
            )
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 3. Missing decision defaults {}                                       #
# --------------------------------------------------------------------- #

class TestMissingDecision:

    async def test_no_insights_capability_decision_yields_empty_dict(self):
        coord = await _new_coord()
        try:
            from src.coordination.brain_coordinator_refactored import (
                ProcessingResult,
            )
            result = ProcessingResult(
                response='',
                routing_decision={},
                agents_involved=[],
                memories_retrieved=[],
                memory_stored=False,
                processing_time=0.0,
                agent_logs={},
                insights={},  # no capability_decision override
                success=True,
            )
            before = len(coord.route_plan_log.read_all())
            coord._emit_route_plan(
                request_id='synthetic_cap_empty_001',
                started_at=0.0,
                result=result,
            )
            after = coord.route_plan_log.read_all()
            assert len(after) == before + 1
            plan = after[-1]
            assert plan.capability_decision == {}
            assert isinstance(plan.capability_decision, dict)
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 4. JSONL round-trip                                                   #
# --------------------------------------------------------------------- #

class TestRoundTrip:

    async def test_capability_decision_jsonl_round_trip(self):
        """Real-coord write + flush + reread preserves the
        composite shape exactly. Pins the canonical-JSON path
        so a future addition doesn't introduce a non-serialisable
        value (enum, Path, dataclass, etc.)."""
        coord = await _new_coord()
        try:
            await coord.process_user_input('hi')
            written = coord.route_plan_log.read_all()[-1]
            assert written.capability_decision, (
                'precondition: real-coord run produced non-empty '
                'capability_decision'
            )
            coord.route_plan_log.flush()
            reread = coord.route_plan_log.read_all()[-1]
            assert reread.request_id == written.request_id
            assert reread.capability_decision == written.capability_decision
            payload = written.to_jsonl()
            decoded = json.loads(payload)
            assert decoded['capability_decision'] == written.capability_decision
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 5. Diagnosis path — capability_decision can group divergence cases   #
# --------------------------------------------------------------------- #

class TestDiagnosisGrouping:
    """The whole point of 4.2-c-3 is to give the replay gate's
    30% agent_dispatch drift a diagnosis path: if two replays
    of the same query took different ``source`` values
    (e.g. one went to capability_orchestrator, the other fell
    back to conversation), that explains the agent_dispatch
    mismatch. This test proves the field is structured enough
    to support that grouping."""

    async def test_source_field_is_categorically_groupable(self):
        coord = await _new_coord()
        try:
            await coord.process_user_input('q1')
            plan_a = coord.route_plan_log.read_all()[-1]
            await coord.process_user_input('q2')
            plan_b = coord.route_plan_log.read_all()[-1]

            # Each plan exposes a single ``source`` string suitable
            # for a Counter key — categorical, not opaque.
            sa = plan_a.capability_decision.get('source')
            sb = plan_b.capability_decision.get('source')
            assert isinstance(sa, str) and sa in _VALID_SOURCES
            assert isinstance(sb, str) and sb in _VALID_SOURCES

            # Same for path. Together (path, source) form the
            # diagnosis key for the gate's per-replay grouping.
            for plan in (plan_a, plan_b):
                pa = plan.capability_decision.get('path')
                assert isinstance(pa, str) and pa in _VALID_PATHS
        finally:
            await coord.stop()
