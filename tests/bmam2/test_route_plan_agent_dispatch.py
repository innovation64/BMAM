"""Phase 4.2-c-1 — agent_dispatch capture into SchedulerPlan.

Cheapest decision-site instrumentation: the agent dispatch list
already exists at emit time inside the
``_request_agent_trace`` ContextVar. The trace reads it via
``_collect_agents_involved()`` and persists it as
``ExecutionTrace.agents_involved``. The plan, however, sees an
empty list because nobody surfaces the same data onto
``result.insights['agent_dispatch']``.

This file pins the contract that closes that gap:

  - When agents are dispatched during ``process_user_input``,
    ``plan.agent_dispatch`` is non-empty.
  - For the SAME request, ``plan.agent_dispatch`` equals
    ``trace.agents_involved`` element-wise (same content,
    same order — first-seen, deduped).
  - When the request dispatches no agents (early abort, no
    ContextVar entries, no insights override), the plan's
    ``agent_dispatch`` is ``[]`` — not ``None``, not missing.

Implementation: the smallest possible change inside
``_emit_route_plan`` falls back to ``_collect_agents_involved()``
when ``insights['agent_dispatch']`` is missing. An explicit
``insights['agent_dispatch']`` override (future use) still wins.

Tests use the live ``BrainInspiredCoordinator`` lifecycle. They
are heavier than the pure-comparator b2 fakes but cheap enough:
each call is a single ``process_user_input``.

Source for the gap: ``docs/bmam-2/04-replay-output-audit.md``.
"""

from __future__ import annotations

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
# 1. Population — agent_dispatch is non-empty when agents ran           #
# --------------------------------------------------------------------- #

class TestAgentDispatchPopulated:

    async def test_agent_dispatch_non_empty_after_normal_request(self):
        coord = await _new_coord()
        try:
            await coord.process_user_input('what color is the sky?')
            plan = coord.route_plan_log.read_all()[-1]
            assert isinstance(plan.agent_dispatch, list)
            assert plan.agent_dispatch, (
                f'expected agent_dispatch to be non-empty after a '
                f'normal request that dispatched ≥1 agent, '
                f'got {plan.agent_dispatch!r}'
            )
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 2. Coherence — plan.agent_dispatch == trace.agents_involved           #
# --------------------------------------------------------------------- #

class TestAgentDispatchMatchesTrace:

    async def test_same_request_id_plan_and_trace_agree(self):
        """The plan's agent_dispatch and the trace's agents_involved
        are sourced from the same ContextVar at the same point in
        the request lifecycle, so they must agree element-wise."""
        coord = await _new_coord()
        try:
            await coord.process_user_input('hi')
            plan = coord.route_plan_log.read_all()[-1]
            trace = coord.trace_log.read_all()[-1]
            assert plan.request_id == trace.request_id, (
                'plan/trace pairing prerequisite — same emit cycle'
            )
            assert plan.agent_dispatch == list(trace.agents_involved), (
                f'plan.agent_dispatch={plan.agent_dispatch!r} must '
                f'equal trace.agents_involved={trace.agents_involved!r}'
            )

    # second call to confirm the equality is not a coincidence
    # of the first-call dispatch path
            await coord.process_user_input('what year was Alice born?')
            plan2 = coord.route_plan_log.read_all()[-1]
            trace2 = coord.trace_log.read_all()[-1]
            assert plan2.request_id == trace2.request_id
            assert plan2.agent_dispatch == list(trace2.agents_involved)
        finally:
            await coord.stop()

    async def test_order_matches_trace_order(self):
        """First-seen-deduped order from the ContextVar must be
        preserved on both the trace AND the plan side."""
        coord = await _new_coord()
        try:
            await coord.process_user_input('hello')
            plan = coord.route_plan_log.read_all()[-1]
            trace = coord.trace_log.read_all()[-1]
            # Order, not just set-equality.
            assert plan.agent_dispatch == list(trace.agents_involved)
            # Sanity: first-seen invariant — no agent appears twice.
            assert len(set(plan.agent_dispatch)) == len(plan.agent_dispatch)
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 3. Empty path — no agents dispatched still emits []                   #
# --------------------------------------------------------------------- #

class TestAgentDispatchEmptyPath:

    async def test_emit_with_no_contextvar_agents_yields_empty_list(self):
        """Direct invocation of ``_emit_route_plan`` with no agent
        ContextVar entries and no ``insights['agent_dispatch']``
        override must produce a plan whose ``agent_dispatch`` is
        ``[]`` (the locked default-empty contract from Phase 4.1).
        """
        coord = await _new_coord()
        try:
            from src.coordination.brain_coordinator_refactored import (
                _request_agent_trace, ProcessingResult,
            )
            # Make the ContextVar empty for this synthetic emit.
            _request_agent_trace.set([])
            before = len(coord.route_plan_log.read_all())
            # Build a result whose insights has no agent_dispatch.
            result = ProcessingResult(
                response='',
                routing_decision={},
                agents_involved=[],
                memories_retrieved=[],
                memory_stored=False,
                processing_time=0.0,
                agent_logs={},
                insights={},  # no agent_dispatch override
                success=True,
            )
            coord._emit_route_plan(
                request_id='synthetic_empty_path_001',
                started_at=0.0,
                result=result,
            )
            after = coord.route_plan_log.read_all()
            assert len(after) == before + 1
            plan = after[-1]
            assert plan.request_id == 'synthetic_empty_path_001'
            assert plan.agent_dispatch == []
            assert isinstance(plan.agent_dispatch, list)
        finally:
            await coord.stop()

    async def test_explicit_insights_override_wins_over_contextvar(self):
        """If a future caller sets ``insights['agent_dispatch']``
        explicitly, the explicit value is authoritative — the
        ContextVar fallback only fires when insights doesn't carry
        one. This protects an in-process A/B harness from the
        coordinator silently rewriting its dispatch list."""
        coord = await _new_coord()
        try:
            from src.coordination.brain_coordinator_refactored import (
                _request_agent_trace, ProcessingResult,
            )
            # ContextVar has different agents — explicit insights
            # value must still win.
            _request_agent_trace.set(['ctxvar_agent_a', 'ctxvar_agent_b'])
            result = ProcessingResult(
                response='',
                routing_decision={},
                agents_involved=[],
                memories_retrieved=[],
                memory_stored=False,
                processing_time=0.0,
                agent_logs={},
                insights={'agent_dispatch': ['explicit_agent_x']},
                success=True,
            )
            before = len(coord.route_plan_log.read_all())
            coord._emit_route_plan(
                request_id='synthetic_explicit_override_001',
                started_at=0.0,
                result=result,
            )
            after = coord.route_plan_log.read_all()
            assert len(after) == before + 1
            plan = after[-1]
            assert plan.agent_dispatch == ['explicit_agent_x'], (
                f'explicit insights[agent_dispatch] must win, '
                f'got {plan.agent_dispatch!r}'
            )
        finally:
            await coord.stop()
