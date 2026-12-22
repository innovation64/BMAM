"""Product greeting fast-path.

Pure greetings should feel natural in the private-alpha UI and must not
fall through the evidence-gated CapabilityOrchestrator path that turns
no-evidence answers into ``Information not available.`` At the same
time, they remain low-salience episodic interaction records so future
recall questions have a trail to search.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


def test_greeting_classifier_does_not_swallow_recall_intent():
    from src.coordination.brain_coordinator_refactored import (
        _greeting_fast_path_response,
    )

    assert _greeting_fast_path_response('hi') is not None
    assert _greeting_fast_path_response(
        'hi, do you remember that morning?'
    ) is None


@pytest.mark.asyncio
async def test_pure_greeting_skips_retrieval_but_records_interaction(
    monkeypatch,
):
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )

    coord = BrainInspiredCoordinator()
    await coord.initialize()
    try:
        analyze = AsyncMock(
            side_effect=AssertionError('greeting must not enter retrieval')
        )
        store = AsyncMock(return_value=True)
        monkeypatch.setattr(coord, '_analyze_query_features', analyze)
        monkeypatch.setattr(
            coord.memory_coordinator,
            'store_memory_if_needed',
            store,
        )

        result = await coord.process_user_input('hi')

        assert result.success is True
        assert result.response != 'Information not available.'
        assert result.insights['fast_path'] == 'greeting'
        assert result.memories_retrieved == []
        assert result.memory_stored is True
        analyze.assert_not_awaited()
        store.assert_awaited_once()

        stored_user_input, stored_response, stored_context = (
            store.await_args.args
        )
        assert stored_user_input == 'hi'
        assert stored_response == result.response
        assert stored_context['importance'] == 0.2
        assert stored_context['memory_metadata']['type'] == 'interaction'
        assert (
            stored_context['memory_metadata']['interaction_type']
            == 'greeting'
        )
        assert (
            stored_context['memory_metadata']['storage_policy']
            == 'episodic_only'
        )

        trace = coord.trace_log.read_all()[-1]
        plan = coord.route_plan_log.read_all()[-1]
        assert plan.request_id == trace.request_id
        assert plan.route_decision['reasoning'] == 'greeting_fast_path'
        assert plan.capability_decision['source'] == 'greeting_fast_path'
        assert plan.agent_dispatch == ['conversation']
    finally:
        await coord.stop()


@pytest.mark.asyncio
async def test_memory_storage_preserves_interaction_metadata():
    from src.coordination.brain_coordinator_refactored import (
        BrainInspiredCoordinator,
    )

    coord = BrainInspiredCoordinator()
    await coord.initialize()
    try:
        log = coord.event_bus._log  # type: ignore[attr-defined]
        before = len(log.read_all())

        stored = await coord.memory_coordinator.store_memory_if_needed(
            user_input='hello',
            response='Hi, I am here.',
            context={
                'importance': 0.2,
                'memory_metadata': {
                    'type': 'interaction',
                    'interaction_type': 'greeting',
                    'storage_policy': 'episodic_only',
                },
            },
        )
        coord.event_bus.flush()

        assert stored is True
        event = log.read_all()[-1]
        assert len(log.read_all()) == before + 1
        assert event.content['metadata']['type'] == 'interaction'
        assert (
            event.content['metadata']['interaction_type']
            == 'greeting'
        )
        assert event.content['metadata']['importance'] == 0.2
    finally:
        await coord.stop()
