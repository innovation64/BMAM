"""Phase 4.2-c-2 — route_decision capture into SchedulerPlan.

Per ``docs/bmam-2/04-replay-output-audit.md`` the plan's
``route_decision`` is 0% populated despite the underlying
``decide_retrieval_route`` call running on every request and
returning a structured dict shaped::

    {
        'recommended_strategy': str,
        'confidence': float,
        'reasoning': str,
        'scores': Dict[str, float],
        'alpha': float,
    }

This phase surfaces the FULL dict onto
``result.insights['route_decision']`` so ``_emit_route_plan``
(which already reads from there) lands the decision on the plan
record.

Pinned invariants:

  - When the routing call succeeds, ``plan.route_decision`` is
    a non-empty dict.
  - It contains the locked source-shape keys
    (``recommended_strategy``, ``confidence``, ``scores``).
    Values are passed through verbatim — no flattening.
  - An explicit ``insights['route_decision']`` override wins
    over the local computed dict, mirroring the agent_dispatch
    contract from 4.2-c-1.
  - A request where the decision call raises (or doesn't run)
    keeps ``plan.route_decision = {}`` — the locked default
    holds.
  - ``route_decision`` round-trips through ``RoutePlanLog``
    JSON serialisation cleanly (canonical-JSON, sort_keys).

No flattening / no field renaming. If a future ``decide_retrieval_route``
adds a non-JSON-serialisable type, the JSONL canoniser already
falls back to ``str`` — but for the current return shape every
value is a primitive or primitive-mapping.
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


# --------------------------------------------------------------------- #
# 1. Population                                                         #
# --------------------------------------------------------------------- #

class TestRouteDecisionPopulated:

    async def test_route_decision_non_empty_after_normal_request(self):
        coord = await _new_coord()
        try:
            await coord.process_user_input('what color is the sky?')
            plan = coord.route_plan_log.read_all()[-1]
            assert isinstance(plan.route_decision, dict)
            assert plan.route_decision, (
                f'expected route_decision to be non-empty after a '
                f'normal request, got {plan.route_decision!r}'
            )
        finally:
            await coord.stop()

    async def test_route_decision_contains_source_shape(self):
        """The dict carries the exact keys
        ``decide_retrieval_route`` returns. Values are primitives
        we can sanity-check."""
        coord = await _new_coord()
        try:
            await coord.process_user_input('hi there')
            plan = coord.route_plan_log.read_all()[-1]
            rd = plan.route_decision
            assert 'recommended_strategy' in rd, (
                f'missing recommended_strategy in {rd!r}'
            )
            assert 'confidence' in rd, (
                f'missing confidence in {rd!r}'
            )
            assert 'scores' in rd, f'missing scores in {rd!r}'
            assert isinstance(rd['recommended_strategy'], str)
            assert isinstance(rd['confidence'], (int, float))
            assert isinstance(rd['scores'], dict)
            # All score values are numbers — the source shape
            # produces float primitives.
            for k, v in rd['scores'].items():
                assert isinstance(v, (int, float)), (
                    f'score[{k}]={v!r} not numeric'
                )
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 2. Explicit insights override wins                                    #
# --------------------------------------------------------------------- #

class TestExplicitOverride:

    async def test_explicit_insights_route_decision_wins(self):
        """If an in-process A/B harness sets
        insights['route_decision'] explicitly, _emit_route_plan
        preserves it verbatim — the on-the-fly decision dict
        does not silently overwrite caller intent. Mirrors the
        4.2-c-1 contract for agent_dispatch."""
        coord = await _new_coord()
        try:
            from src.coordination.brain_coordinator_refactored import (
                ProcessingResult,
            )
            override = {
                'recommended_strategy': 'override_strategy',
                'confidence': 0.99,
                'reasoning': 'pinned by harness',
                'scores': {'override_strategy': 0.99},
                'alpha': 0.0,
            }
            result = ProcessingResult(
                response='',
                routing_decision={},
                agents_involved=[],
                memories_retrieved=[],
                memory_stored=False,
                processing_time=0.0,
                agent_logs={},
                insights={'route_decision': override},
                success=True,
            )
            before = len(coord.route_plan_log.read_all())
            coord._emit_route_plan(
                request_id='synthetic_route_override_001',
                started_at=0.0,
                result=result,
            )
            after = coord.route_plan_log.read_all()
            assert len(after) == before + 1
            plan = after[-1]
            assert plan.route_decision == override, (
                f'explicit insights[route_decision] must win, '
                f'got {plan.route_decision!r}'
            )
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 3. Missing decision still defaults {}                                 #
# --------------------------------------------------------------------- #

class TestMissingDecision:

    async def test_no_insights_route_decision_yields_empty_dict(self):
        """When neither insights['route_decision'] nor any in-flight
        decision was captured (e.g. early-abort path that emits a
        plan via _emit_route_plan with an empty insights dict),
        plan.route_decision stays {} — the locked default-empty
        contract from Phase 4.1."""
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
                insights={},
                success=True,
            )
            before = len(coord.route_plan_log.read_all())
            coord._emit_route_plan(
                request_id='synthetic_route_empty_001',
                started_at=0.0,
                result=result,
            )
            after = coord.route_plan_log.read_all()
            assert len(after) == before + 1
            plan = after[-1]
            assert plan.route_decision == {}
            assert isinstance(plan.route_decision, dict)
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 4. JSONL round-trip                                                   #
# --------------------------------------------------------------------- #

class TestRouteDecisionRoundTrip:

    async def test_route_decision_jsonl_round_trip(self):
        """Write a plan with route_decision, flush, re-read via
        RoutePlanLog.read_all(), assert deep-equal. This pins the
        canonical-JSON path so 4.x decision-site additions don't
        accidentally introduce a non-serialisable value."""
        coord = await _new_coord()
        try:
            await coord.process_user_input('hi')
            written = coord.route_plan_log.read_all()[-1]
            assert written.route_decision, 'precondition: non-empty'
            # Force a flush + reread.
            coord.route_plan_log.flush()
            reread = coord.route_plan_log.read_all()[-1]
            assert reread.request_id == written.request_id
            assert reread.route_decision == written.route_decision
            # Same shape after to_dict / canonical-json round-trip.
            payload = written.to_jsonl()
            decoded = json.loads(payload)
            assert decoded['route_decision'] == written.route_decision
        finally:
            await coord.stop()
